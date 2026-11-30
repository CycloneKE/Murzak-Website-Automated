// services/checkout/orderStore.js
//
// Checkout Order store — a draft purchase intent that reserves RAM on the
// shared box for RESERVATION_TTL_MS so two simultaneous buyers can't both be
// sold capacity that only exists once.
//
// Lifecycle: configure -> createOrder (reserves RAM) -> checkout page renews
// the reservation via a heartbeat GET (getOrder renew:true) -> pay within the
// window and the order flips to "Paid" (reservation stops counting, no
// cleanup job needed) -> or don't pay and the reservation silently expires.
//
// Reservation semantics:
//  - Reserved = sum of ram_mb over orders with status = "Draft" AND
//    reservation_expires_at > now. Expiry needs no sweeper — expired drafts
//    simply stop counting once "now" passes their reservation_expires_at.
//  - createOrder refuses (409 CAPACITY) when
//    fleetReservedRamMb + reservedDraftRamMb(now) + newRamMb > thresholdMb().
//    The read-then-write is serialized through a module-level promise-chain
//    mutex so two concurrent createOrder calls in this process can't both
//    read a stale "reserved" figure and double-book the last slot — the same
//    single-process assumption the provisioning capacity gate makes.
//  - getOrder(renew: true) on an unexpired, unpaid Draft bumps
//    reservation_expires_at to now + RESERVATION_TTL_MS — this is the
//    checkout page's heartbeat, keeping the reservation alive while the buyer
//    is present. If the order has an invoice_doc_name, the linked invoice is
//    always checked (regardless of renew): once it's Paid, the order flips to
//    "Paid" and its RAM stops counting toward the reservation total for good.

const { getServiceMeta, sumSelectedServicesMonthlyKes } = require("../provisioning/catalog");
const { thresholdMb, effectiveFootprint } = require("../provisioning/capacity");
const { assertOrderWithinCapacity } = require("../orderCapacity");
const { assertDiskHasRoom } = require("../diskSpace");
const { validateCompanions, computeBundle, footprintOf, BUNDLE_WINDOW_MS, withOrderLock, bundlesEnabled } = require("./bundles");

const ORDER_DOCTYPE = "Checkout Order";
const RESERVATION_TTL_MS = 30 * 60 * 1000;
// Two rapid "Launch now" clicks on the same product shouldn't reserve RAM
// twice against the shared capacity gate for what's really one purchase
// intent — createOrder returns the existing Draft instead of minting a
// second one when it sees a same-account/service/config Draft created
// within this window.
const DEDUP_WINDOW_MS = 10 * 1000;

const INVOICE_DOCTYPE = "Portal Invoice";
// Mirrors server.js's PORTAL_INVOICE_SERVICES_FIELD — kept local (not
// required from server.js) for the same require-cycle reason as
// DOMAIN_PRODUCT_TLDS below.
const INVOICE_SERVICES_FIELD = "selected_services";

// Frappe's MySQL DATETIME column rejects a raw `Date#toISOString()` value
// ("2026-08-11T08:01:35.546Z" — 'T' separator, milliseconds, 'Z' suffix) with
// a 1292 "Incorrect datetime value" error, failing every createOrder() call
// with a generic 500 — caught live 2026-08-11. Format as the naive
// "YYYY-MM-DD HH:MM:SS" (UTC) MySQL expects instead, same convention
// services/provisioning/runner.js's sqlTime()/parseSqlTime() already use for
// this exact class of field.
function mysqlDatetime(ms) {
  return new Date(ms).toISOString().slice(0, 19).replace("T", " ");
}
// Parses a naive "YYYY-MM-DD HH:MM:SS" string as UTC — without the explicit
// "Z", Date.parse() would interpret it in the Node process's local timezone,
// silently corrupting the comparison against Date.now() on any server not
// running in UTC.
function parseMysqlDatetime(s) {
  const t = Date.parse(String(s).replace(" ", "T") + "Z");
  return Number.isNaN(t) ? 0 : t;
}

// --- module-level promise-chain mutex --------------------------------------
// Single Node process — same assumption services/provisioning/capacity.js's
// gate makes. Serializes createOrder's read-reserved-then-write so two
// concurrent requests can't both pass the capacity check for the last slot.
let createChain = Promise.resolve();
function serialize(fn) {
  const p = createChain.then(fn, fn);
  createChain = p.catch(() => {});
  return p;
}

function badRequest(message) {
  const err = new Error(message);
  err.statusCode = 400;
  return err;
}
function notFound(message) {
  const err = new Error(message);
  err.statusCode = 404;
  return err;
}
function forbidden(message) {
  const err = new Error(message);
  err.statusCode = 403;
  return err;
}
function checkoutNotConfigured() {
  const err = new Error("Checkout is not configured.");
  err.statusCode = 503;
  return err;
}

// Mirrors frontend/src/config/serviceCatalog.ts's domainCatalogIdForTld() and
// backend/server.js's DOMAIN_TLD_PRICES — all three must stay in sync (see
// that file's DOMAIN_CATALOG comment). Kept local (not required from
// server.js) to avoid a require cycle between orderStore -> server.js.
const DOMAIN_PRODUCT_TLDS = {
  "domain-coke": ".co.ke",
  "domain-com": ".com",
  "domain-ke": ".ke",
  "domain-org": ".org",
  "domain-net": ".net",
  "domain-africa": ".africa",
  "domain-io": ".io",
};

// A reasonably strict domain-label shape: one or more dot-separated labels,
// each alphanumeric with internal hyphens only (no leading/trailing hyphen).
const DOMAIN_SHAPE_RE = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$/;

/**
 * Important 5 (final-review-fix-report.md): without this, a crafted request
 * like { serviceId: "domain-coke", config: { domain: "acme.io" } } would be
 * charged the domain-coke price (KES 1,200) for what is actually a KES 4,500
 * .io domain — the price and the TLD were never cross-checked. For a "Domain
 * Registration" catalog product, require config.domain to be present,
 * well-formed, and to end with the exact TLD the charged serviceId prices.
 */
function assertDomainConfigMatchesService(serviceId, meta, config) {
  if (meta?.category !== "Domain Registration") return;

  const expectedTld = DOMAIN_PRODUCT_TLDS[serviceId];
  const domain = String(config?.domain || "").trim().toLowerCase();

  if (!expectedTld || !domain || !DOMAIN_SHAPE_RE.test(domain) || !domain.endsWith(expectedTld)) {
    throw badRequest(
      expectedTld
        ? `config.domain must be a valid domain ending in ${expectedTld} for ${serviceId}.`
        : `Unknown domain product: ${serviceId}.`
    );
  }
}

/**
 * List Draft order rows (fresh read, no caching). A 404 here means the
 * "Checkout Order" doctype itself hasn't been created in this environment
 * yet — mirrors the doctypeMissing tolerance used by
 * services/provisioning/provisioningService.js, surfaced as a 503 so callers
 * can show "checkout isn't set up here" instead of a raw Frappe error.
 */
async function listDraftRows(client) {
  try {
    const res = await client.get(`/api/resource/${ORDER_DOCTYPE}`, {
      params: {
        fields: JSON.stringify([
          "name", "web_account", "status", "ram_mb", "reservation_expires_at", "invoice_doc_name",
          "service_id", "config_json",
        ]),
        filters: JSON.stringify([["status", "=", "Draft"]]),
        limit_page_length: 0,
      },
    });
    return res.data?.data || [];
  } catch (e) {
    if (e.__doctypeMissing || e.response?.status === 404 || e.response?.status === 417) {
      throw checkoutNotConfigured();
    }
    throw e;
  }
}

/** Sum ram_mb over live (unexpired, unpaid) Draft rows already fetched. */
function sumReservedFromRows(rows, nowMs) {
  return rows
    // Re-filter in JS: the mock (and a misconfigured server-side filter)
    // may return more than just Draft rows, so behavior must not depend on
    // the backend actually honoring the filters param.
    .filter((r) => r.status === "Draft" && parseMysqlDatetime(r.reservation_expires_at) > nowMs)
    .reduce((sum, r) => sum + (Number(r.ram_mb) || 0), 0);
}

/** Sum ram_mb over live (unexpired, unpaid) Draft orders. */
async function reservedDraftRamMb(client, nowMs) {
  const rows = await listDraftRows(client);
  return sumReservedFromRows(rows, nowMs);
}

/**
 * A same-account/service/config Draft created within DEDUP_WINDOW_MS of now,
 * if any — two rapid "Launch now" clicks producing two Draft rows for what's
 * really one purchase intent. Creation time isn't a fetched field; it's
 * derived from reservation_expires_at - RESERVATION_TTL_MS, which holds
 * exactly at creation and is the only case this dedup check needs to catch
 * (a heartbeat-renewed order is already past the short rapid-click window).
 */
// A mail order's mailSetup is written onto config_json AFTER creation
// (services/email/mailSetupStore.js), so a stored Draft carries a key the
// incoming request does not. Compare without it, or a double-click after the
// first save would miss the dedup and reserve RAM twice.
function configWithoutMailSetup(json) {
  try {
    const c = JSON.parse(json || "{}");
    if (c && typeof c === "object" && !Array.isArray(c) && "mailSetup" in c) {
      delete c.mailSetup;
      return JSON.stringify(c);
    }
  } catch {
    // Not JSON: compare as stored.
  }
  return json;
}

function findRecentDuplicateDraft(rows, { webAccountName, serviceId, configJson, nowMs }) {
  return rows.find((r) => {
    if (r.status !== "Draft" || r.web_account !== webAccountName) return false;
    if (r.service_id !== serviceId || configWithoutMailSetup(r.config_json) !== configJson) return false;
    const expiresAt = parseMysqlDatetime(r.reservation_expires_at);
    if (expiresAt <= nowMs) return false;
    const createdAt = expiresAt - RESERVATION_TTL_MS;
    return nowMs - createdAt < DEDUP_WINDOW_MS;
  });
}

async function fetchOrderDoc(client, orderId) {
  try {
    const res = await client.get(`/api/resource/${ORDER_DOCTYPE}/${encodeURIComponent(orderId)}`);
    const doc = res.data?.data;
    if (!doc) throw notFound("Checkout order not found.");
    return doc;
  } catch (e) {
    if (e.statusCode) throw e;
    if (e.response?.status === 404) throw notFound("Checkout order not found.");
    throw e;
  }
}

async function fetchInvoice(client, invoiceDocName) {
  try {
    const res = await client.get(`/api/resource/${INVOICE_DOCTYPE}/${encodeURIComponent(invoiceDocName)}`);
    return res.data?.data || null;
  } catch (e) {
    if (e.response?.status === 404) return null;
    throw e;
  }
}

/**
 * Validate a companion list and build the reserved config.bundle value, or
 * null when there are none (so an order without companions is byte-identical
 * to what it was before bundles existed — validateCompanions also 422s when
 * bundles are disabled, which must only ever apply to a non-empty list).
 */
function buildBundle(primaryId, companions) {
  if (!Array.isArray(companions) || companions.length === 0) return null;
  const validated = validateCompanions({ primaryId, companions });
  for (const c of validated) assertDomainConfigMatchesService(c.serviceId, c.meta, c.config);
  const list = validated.map((c) => ({ serviceId: c.serviceId, config: c.config }));
  const { savingKes } = computeBundle({ primaryId, companions: list });
  return { companions: list, savingKes };
}

function capacityError() {
  const err = new Error(
    "Not enough shared capacity right now — please try again shortly or contact us for a dedicated quote."
  );
  err.statusCode = 409;
  err.code = "CAPACITY";
  return err;
}

function parseConfig(json) {
  try {
    const v = json ? JSON.parse(json) : {};
    return v && typeof v === "object" ? v : {};
  } catch {
    return {};
  }
}

/**
 * Create a Draft Checkout Order, reserving its RAM footprint for
 * RESERVATION_TTL_MS. Throws 400 for an unknown/unpriced/quote-only service,
 * 409 (code "CAPACITY") when the shared box has no room right now.
 */
async function createOrder({
  client,
  webAccountName,
  serviceId,
  config,
  planKey,
  source,
  fleetReservedRamMb,
  nowMs,
  companions,
}) {
  const meta = getServiceMeta(serviceId);
  if (!meta || !(Number(meta.monthlyKes) > 0) || meta.capacityClass === "dedicated") {
    throw badRequest(`Checkout is not available for service: ${serviceId}`);
  }
  assertDomainConfigMatchesService(serviceId, meta, config);

  // `bundle` is RESERVED (companions + saving + window): never trust a client copy.
  const { bundle: _clientBundle, ...cleanConfig } = config && typeof config === "object" ? config : {};
  const bundle = buildBundle(serviceId, companions);
  const configJson = JSON.stringify(bundle ? { ...cleanConfig, bundle } : cleanConfig);

  return serialize(async () => {
    const rows = await listDraftRows(client);

    const dup = findRecentDuplicateDraft(rows, { webAccountName, serviceId, configJson, nowMs });
    if (dup) {
      // Non-enumerable, so it never reaches the JSON response. Lets a caller
      // tell it was handed an existing Draft, which it must not cancel.
      const reused = toApiOrder(dup);
      Object.defineProperty(reused, "reusedExisting", { value: true, enumerable: false });
      return reused;
    }

    // What this order actually costs the shared box, not what the catalogue
    // advertises as the product spec. getReservedRamMb (provisioningService.js)
    // sums Provisioning Job rows using this SAME effectiveFootprint, so a
    // premium tenant is charged its real ~480MB there; charging it the raw
    // 1,536-4,096MB catalogue figure here would (a) reject the order outright
    // against a threshold sized for the effective figures, and (b) once
    // accepted, mean the same tenant is booked at two different sizes
    // depending on whether its Draft or its Job row is doing the counting.
    // See provisioningService.js buildJobPayload's identical comment: the
    // read and write sides must agree.
    const footprint = bundle ? footprintOf(serviceId, bundle.companions) : effectiveFootprint(meta);
    const ramMb = footprint.ramMb;
    const reserved = sumReservedFromRows(rows, nowMs);
    // An order that takes no RAM (a domain) is never refused for capacity:
    // on a box already over the threshold, "reserved + 0 > threshold" is
    // still true, which showed "at capacity" to someone buying a domain name.
    // Same exemption as assertFleetHasHeadroom in services/orderCapacity.js.
    if (ramMb > 0 && (Number(fleetReservedRamMb) || 0) + reserved + ramMb > thresholdMb()) throw capacityError();
    await assertDiskHasRoom(footprint.diskGb);

    const payload = {
      web_account: webAccountName,
      status: "Draft",
      service_id: serviceId,
      service_name: meta.name || serviceId,
      tier: meta.tier || "",
      category: meta.category || "",
      monthly_kes: Number(meta.monthlyKes) || 0,
      setup_kes: Number(meta.setupKes) || 0,
      ram_mb: ramMb,
      disk_gb: footprint.diskGb,
      plan_key: planKey || "",
      config_json: configJson,
      reservation_expires_at: mysqlDatetime(nowMs + RESERVATION_TTL_MS),
      invoice_doc_name: "",
      source: source || "",
    };

    const created = await client.post(`/api/resource/${ORDER_DOCTYPE}`, payload);
    return toApiOrder(created.data?.data || payload);
  });
}

/**
 * Fetch an order by id, scoped to its owner. `renew: true` is the checkout
 * page's heartbeat — extends the reservation while the buyer is present. If
 * the order carries a linked invoice, its paid status is always checked
 * (independent of renew) so an order that was paid while unattended still
 * flips to "Paid" the next time anyone looks at it.
 */
async function getOrder({ client, webAccountName, orderId, nowMs, renew }) {
  let doc = await fetchOrderDoc(client, orderId);
  if (doc.web_account !== webAccountName) throw forbidden("This checkout order belongs to another account.");

  if (renew && doc.status === "Draft" && parseMysqlDatetime(doc.reservation_expires_at) > nowMs) {
    const updated = await client.put(`/api/resource/${ORDER_DOCTYPE}/${encodeURIComponent(orderId)}`, {
      reservation_expires_at: mysqlDatetime(nowMs + RESERVATION_TTL_MS),
    });
    doc = updated.data?.data || doc;
  }

  if (doc.invoice_doc_name && doc.status !== "Paid") {
    const invoice = await fetchInvoice(client, doc.invoice_doc_name);
    if (invoice && String(invoice.status || "").toLowerCase() === "paid") {
      doc = await markOrderPaid({ client, orderId, nowMs });
    }
  }

  return toApiOrder(doc);
}

/**
 * Cancel a Draft order, scoped to its owner. Releases the reservation.
 *
 * Also cleans up the order's linked invoice, if any — without this, a
 * cancelled order's invoice was left "Unpaid" with its service line still
 * "Awaiting Payment", and ordersRoutes.js's prepare-payment step reuses ANY
 * open Unpaid invoice for the account (by design, so retries don't pile up
 * duplicate invoices). The next, UNRELATED purchase would silently merge
 * onto that orphaned invoice — the customer sees "Due now: <new item's
 * price>" on the checkout page while the invoice (and what they're actually
 * charged) totals the new item PLUS the one they thought they'd cancelled.
 * Reproduced live 2026-08-11: a cancelled PostgreSQL order (KES 2,000) left
 * its invoice open; the next Website Hosting order (KES 1,200) reused it,
 * charging KES 3,200 while the UI showed KES 1,200.
 */
async function cancelOrder({ client, webAccountName, orderId }) {
  const doc = await fetchOrderDoc(client, orderId);
  if (doc.web_account !== webAccountName) throw forbidden("This checkout order belongs to another account.");

  await client.put(`/api/resource/${ORDER_DOCTYPE}/${encodeURIComponent(orderId)}`, { status: "Cancelled" });

  if (doc.invoice_doc_name) {
    try {
      const invoice = await fetchInvoice(client, doc.invoice_doc_name);
      if (invoice && String(invoice.status || "").toLowerCase() === "unpaid") {
        const rows = Array.isArray(invoice[INVOICE_SERVICES_FIELD]) ? invoice[INVOICE_SERVICES_FIELD] : [];
        const remaining = rows.filter((r) => String(r?.service_id || "").trim() !== doc.service_id);
        if (remaining.length === rows.length) {
          // This order's service_id wasn't on the invoice at all (shouldn't
          // happen, but don't touch an invoice we can't account for).
        } else if (remaining.length === 0) {
          await client.put(`/api/resource/${INVOICE_DOCTYPE}/${encodeURIComponent(doc.invoice_doc_name)}`, {
            status: "Deleted",
          });
        } else {
          // "amount" is a stored field, not derived live from the child
          // table — trimming the line items alone leaves it stale (still
          // billing for the item that was just removed). Recompute from the
          // catalog, the same way the invoice's amount is computed at
          // creation time.
          await client.put(`/api/resource/${INVOICE_DOCTYPE}/${encodeURIComponent(doc.invoice_doc_name)}`, {
            [INVOICE_SERVICES_FIELD]: remaining,
            amount: sumSelectedServicesMonthlyKes(remaining),
          });
        }
      }
    } catch (e) {
      // Best-effort — the order is already cancelled either way; don't fail
      // the customer-facing cancel action over invoice cleanup.
    }
  }

  return { ok: true };
}

/**
 * Best-effort reconciliation sweep over Draft orders — the admin-visible
 * companion to getOrder's lazy per-order check. Two things a lazy,
 * request-triggered check alone won't catch:
 *  1. An order whose invoice was paid through a channel that never revisits
 *     the checkout page (an M-Pesa/PayPal webhook activates the invoice
 *     directly) — the order sits "Draft" forever until someone happens to
 *     GET it again.
 *  2. An order that never got an invoice at all, whose reservation expired
 *     long ago. Its RAM already stopped counting toward capacity the moment
 *     it expired (reservedDraftRamMb's own filter already handles that) —
 *     this is purely record hygiene, so an abandoned, dead-end order
 *     doesn't sit around forever still looking like an in-progress purchase
 *     (see CHK-00019 — exactly this: a stranded Draft order after the
 *     eligibility gate 400'd prepare-payment with no recovery path).
 * Never throws — best-effort, meant to be called from a periodic sweep.
 */
async function reconcileDraftOrders({ client, nowMs, staleGraceMs = 24 * 60 * 60 * 1000 }) {
  const summary = { checked: 0, flippedPaid: 0, expired: 0, errors: 0 };
  let rows;
  try {
    rows = await listDraftRows(client);
  } catch (e) {
    summary.errors++;
    return summary;
  }

  for (const row of rows) {
    if (row.status !== "Draft") continue; // filter drift guard, same as reservedDraftRamMb
    summary.checked++;
    try {
      if (row.invoice_doc_name) {
        const invoice = await fetchInvoice(client, row.invoice_doc_name);
        if (invoice && String(invoice.status || "").toLowerCase() === "paid") {
          await markOrderPaid({ client, orderId: row.name, nowMs });
          summary.flippedPaid++;
          continue;
        }
      }
      const expiresAt = parseMysqlDatetime(row.reservation_expires_at);
      if (expiresAt && nowMs - expiresAt > staleGraceMs) {
        await client.put(`/api/resource/${ORDER_DOCTYPE}/${encodeURIComponent(row.name)}`, { status: "Cancelled" });
        summary.expired++;
      }
    } catch (e) {
      summary.errors++;
    }
  }
  return summary;
}

/**
 * Flip an order to Paid and (BUNDLES_ENABLED only) stamp the bundle add-on window
 * (config.bundle.windowEndsAtMs = nowMs + BUNDLE_WINDOW_MS), creating
 * config.bundle when the order had none. Idempotent: an already-stamped
 * window is kept, never extended. Always re-reads the order immediately
 * before writing (any caller-held doc is ignored) so a concurrent writer of
 * other config keys is not reverted.
 */
async function markOrderPaid({ client, orderId, nowMs }) {
  // Bundles off: exactly the pre-bundles write, { status: "Paid" } and nothing
  // else, so a flag-off paid order's record is byte-identical to before.
  if (!bundlesEnabled()) {
    const updated = await client.put(`/api/resource/${ORDER_DOCTYPE}/${encodeURIComponent(orderId)}`, { status: "Paid" });
    return updated.data?.data || { ...(await fetchOrderDoc(client, orderId)), status: "Paid" };
  }
  // Same per-order lock as the bundle ledger's claims (bundles.js), so this
  // read-modify-write of config_json can never drop a concurrently recorded
  // config.bundle.applied entry (which would let that saving be taken again).
  return withOrderLock(orderId, async () => {
    const current = await fetchOrderDoc(client, orderId);
    const config = parseConfig(current.config_json);
    const bundle = config.bundle && typeof config.bundle === "object" ? { ...config.bundle } : {};
    if (!Number.isFinite(bundle.windowEndsAtMs)) bundle.windowEndsAtMs = nowMs + BUNDLE_WINDOW_MS;
    const configJson = JSON.stringify({ ...config, bundle });
    const updated = await client.put(`/api/resource/${ORDER_DOCTYPE}/${encodeURIComponent(orderId)}`, {
      status: "Paid",
      config_json: configJson,
    });
    return updated.data?.data || { ...current, status: "Paid", config_json: configJson };
  });
}

/**
 * Replace the companion list on a Draft order that has no invoice yet.
 * Revalidates, recomputes the saving and the summed footprint, and re-checks
 * capacity (this order's own reservation excluded from the sum).
 */
async function setCompanions({ client, webAccountName, orderId, companions, nowMs, fleetReservedRamMb }) {
  return serialize(async () => {
    const doc = await fetchOrderDoc(client, orderId);
    if (doc.web_account !== webAccountName) throw forbidden("This checkout order belongs to another account.");
    if (doc.invoice_doc_name) {
      const err = new Error("This order already has an invoice, so its companions can no longer change.");
      err.statusCode = 409;
      err.code = "ORDER_HAS_INVOICE";
      throw err;
    }
    if (doc.status !== "Draft") {
      const err = new Error("Only a draft order can change its companions.");
      err.statusCode = 409;
      err.code = "ORDER_NOT_DRAFT";
      throw err;
    }

    if (!getServiceMeta(doc.service_id)) throw badRequest(`Unknown service on this order: ${doc.service_id}`);
    const bundle = buildBundle(doc.service_id, companions);
    // Per-order cap on the primary plus the new companion list (422), before
    // any read of fleet state or any write.
    assertOrderWithinCapacity([{ serviceId: doc.service_id }, ...(bundle ? bundle.companions : [])]);
    const footprint = bundle
      ? footprintOf(doc.service_id, bundle.companions)
      : effectiveFootprint(getServiceMeta(doc.service_id));

    const rows = (await listDraftRows(client)).filter((r) => r.name !== doc.name);
    const reserved = sumReservedFromRows(rows, nowMs);
    // Only gate a change that makes this order take MORE RAM than it already
    // holds. A zero-RAM order, or a list that shrinks or keeps its footprint,
    // cannot push the box any further over, so it is never refused.
    const growsBy = footprint.ramMb - (Number(doc.ram_mb) || 0);
    if (growsBy > 0 && (Number(fleetReservedRamMb) || 0) + reserved + footprint.ramMb > thresholdMb()) throw capacityError();
    // Disk likewise: only a change that makes this order take more of it.
    if (footprint.diskGb > (Number(doc.disk_gb) || 0)) await assertDiskHasRoom(footprint.diskGb);

    const { bundle: _old, ...rest } = parseConfig(doc.config_json);
    const configJson = JSON.stringify(bundle ? { ...rest, bundle } : rest);
    const patch = { config_json: configJson, ram_mb: footprint.ramMb, disk_gb: footprint.diskGb };
    const updated = await client.put(`/api/resource/${ORDER_DOCTYPE}/${encodeURIComponent(orderId)}`, patch);
    return toApiOrder(updated.data?.data || { ...doc, ...patch });
  });
}

/** Link a Portal Invoice doc name to a Draft order (Task 3 calls this once the invoice is created). */
async function linkInvoice({ client, orderId, invoiceDocName }) {
  await client.put(`/api/resource/${ORDER_DOCTYPE}/${encodeURIComponent(orderId)}`, {
    invoice_doc_name: invoiceDocName,
  });
}

/** frappe snake_case doc -> camelCase API shape. */
// The browser sees only these mailSetup keys. Never codeChallenge, codeIssuedAt,
// stalwartDomainId, dnsRecords, handover/ticket markers or anything else the server keeps.
function publicMailSetup(m) {
  if (!m || typeof m !== "object") return undefined;
  const out = {};
  for (const k of ["state", "progress", "domain", "planId", "domainMode", "businessName"]) {
    if (m[k] !== undefined) out[k] = m[k];
  }
  if (Array.isArray(m.mailboxes)) {
    out.mailboxes = m.mailboxes.map((b) => ({ localPart: b && b.localPart, passwordSet: !!(b && b.passwordSet) }));
  }
  return out;
}

function toApiOrder(doc) {
  const monthlyKes = Number(doc.monthly_kes) || 0;
  const setupKes = Number(doc.setup_kes) || 0;
  let config = {};
  try {
    config = doc.config_json ? JSON.parse(doc.config_json) : {};
  } catch {
    config = {};
  }
  if (config && typeof config === "object" && "mailSetup" in config) {
    const pub = publicMailSetup(config.mailSetup);
    if (pub) config.mailSetup = pub; else delete config.mailSetup;
  }
  const bundle = config.bundle && typeof config.bundle === "object" ? config.bundle : {};
  const companions = (Array.isArray(bundle.companions) ? bundle.companions : []).map((c) => {
    const m = getServiceMeta(c.serviceId) || {};
    return {
      serviceId: c.serviceId,
      serviceName: m.name || c.serviceId,
      // Lets the checkout page mirror the annual rule (a domain's price is
      // already yearly) without guessing from the id.
      category: m.category || "",
      monthlyKes: Number(m.monthlyKes) || 0,
      setupKes: Number(m.setupKes) || 0,
    };
  });
  const bundleSavingKes = Number(bundle.savingKes) || 0;
  const companionsTotal = companions.reduce((sum, c) => sum + c.monthlyKes + c.setupKes, 0);
  return {
    id: doc.name,
    status: doc.status,
    serviceId: doc.service_id,
    serviceName: doc.service_name,
    tier: doc.tier,
    category: doc.category,
    monthlyKes,
    setupKes,
    totalDueKes: monthlyKes + setupKes + companionsTotal - bundleSavingKes,
    companions,
    bundleSavingKes,
    bundleWindowEndsAtMs: Number.isFinite(bundle.windowEndsAtMs) ? bundle.windowEndsAtMs : null,
    // Re-emit as an unambiguous ISO 8601 UTC string — the DB stores the
    // naive MySQL DATETIME format (no timezone marker), which every API
    // consumer (frontend, tests) would otherwise have to know to parse as
    // UTC specifically to avoid a local-timezone-dependent Date.parse().
    reservationExpiresAt: doc.reservation_expires_at
      ? new Date(parseMysqlDatetime(doc.reservation_expires_at)).toISOString()
      : doc.reservation_expires_at,
    invoiceDocName: doc.invoice_doc_name || null,
    config,
  };
}

module.exports = {
  DOMAIN_PRODUCT_TLDS,
  ORDER_DOCTYPE,
  RESERVATION_TTL_MS,
  createOrder,
  getOrder,
  cancelOrder,
  linkInvoice,
  markOrderPaid,
  setCompanions,
  reservedDraftRamMb,
  reconcileDraftOrders,
  toApiOrder,
  mysqlDatetime,
  parseMysqlDatetime,
};
