/**
 * Checkout Order store tests — runs without Redis or Frappe.
 *   node test/orderStore.test.js   (or: npm test)
 *
 * Covers RAM-reservation pricing/footprint from the catalog snapshot, the
 * 30-minute draft reservation window (and its expiry with no sweeper needed),
 * the capacity gate, and getOrder's ownership/renewal/paid-derivation
 * behavior for services/checkout/orderStore.js.
 */

let passed = 0;
let failed = 0;
const fails = [];
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok:", msg); }
  else { failed++; fails.push(msg); console.error("  FAIL:", msg); }
}
function section(name) { console.log(`\n# ${name}`); }
async function throws(fn, code, msg) {
  try { await fn(); ok(false, `${msg} (expected throw ${code})`); }
  catch (e) { ok(e.statusCode === code, `${msg} -> ${code} (${e.statusCode})`); }
}

const {
  createOrder, getOrder, cancelOrder, linkInvoice, reservedDraftRamMb, reconcileDraftOrders, RESERVATION_TTL_MS,
} = require("../services/checkout/orderStore");
const { sumSelectedServicesMonthlyKes, getServiceMeta } = require("../services/provisioning/catalog");
const { markOrderPaid, setCompanions } = require("../services/checkout/orderStore");
const { BUNDLE_WINDOW_MS } = require("../services/checkout/bundles");
const { effectiveFootprint, thresholdMb } = require("../services/provisioning/capacity");

function makeClient({ invoices = {} } = {}) {
  const docs = {}; let seq = 0;
  return {
    docs,
    invoices,
    get: async (url, opts) => {
      if (url.includes("/Portal Invoice/")) {
        const name = decodeURIComponent(url.split("/").pop());
        return { data: { data: invoices[name] || null } };
      }
      if (url.endsWith("/Checkout Order") || url.endsWith("/Checkout%20Order"))
        return { data: { data: Object.values(docs) } };   // list endpoint
      const name = decodeURIComponent(url.split("/").pop());
      if (!docs[name]) { const e = new Error("404"); e.response = { status: 404 }; throw e; }
      return { data: { data: docs[name] } };
    },
    post: async (url, body) => { const name = `CHK-${++seq}`; docs[name] = { name, ...body }; return { data: { data: docs[name] } }; },
    put: async (url, body) => {
      const name = decodeURIComponent(url.split("/").pop());
      if (url.includes("/Portal Invoice/")) {
        if (!invoices[name]) invoices[name] = { name };
        Object.assign(invoices[name], body);
        return { data: { data: invoices[name] } };
      }
      Object.assign(docs[name], body);
      return { data: { data: docs[name] } };
    },
  };
}

const T0 = 1_800_000_000_000; // fixed epoch for deterministic tests

(async () => {
  section("createOrder: prices + footprint from snapshot, reservation set");
  {
    const client = makeClient();
    const order = await createOrder({
      client, webAccountName: "acct-1", serviceId: "starter-web-hosting",
      config: { domainChoice: "Use Murzak Subdomain" }, planKey: "Starter",
      source: "CloudLaunch", fleetReservedRamMb: 0, nowMs: T0,
    });
    ok(order.monthlyKes === 1200 && order.setupKes === 500, "prices from snapshot");
    ok(order.totalDueKes === 1700, "totalDue = monthly + setup");
    ok(order.status === "Draft", "starts as Draft");
    ok(Date.parse(order.reservationExpiresAt) === T0 + RESERVATION_TTL_MS, "30-min reservation");
  }

  section("createOrder: unknown service -> 400");
  await throws(
    () => createOrder({ client: makeClient(), webAccountName: "a", serviceId: "nope", config: {}, fleetReservedRamMb: 0, nowMs: T0 }),
    400, "unknown service refused"
  );

  section("capacity: draft reservations count until they expire");
  {
    const client = makeClient();
    await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    ok((await reservedDraftRamMb(client, T0)) === 768, "live draft counts (starter-web-hosting = 768MB)");
    ok((await reservedDraftRamMb(client, T0 + RESERVATION_TTL_MS + 1)) === 0, "expired draft stops counting");
  }

  section("capacity: create refuses when fleet+drafts+new exceeds threshold");
  await throws(
    () => createOrder({
      client: makeClient(), webAccountName: "a", serviceId: "starter-web-hosting",
      config: {}, fleetReservedRamMb: 999999, nowMs: T0,
    }),
    409, "over-threshold create is a 409 CAPACITY"
  );

  section("capacity: premium (bench-lane) products are charged their EFFECTIVE footprint, not the declared spec");
  {
    // biz-erp-configured declares 4096MB — bigger than the whole 3000MB
    // sellable pool, so charging the raw catalogue figure here rejects it on
    // a completely EMPTY box with 409 CAPACITY. This is the exact bug: the
    // fleet gate elsewhere (getReservedRamMb / assertFleetHasHeadroom) already
    // charges a bench tenant its real ~480MB marginal cost, so createOrder
    // must agree or the flagship product is unbuyable regardless of how empty
    // the box is.
    const client = makeClient();
    const order = await createOrder({
      client, webAccountName: "acct-erp", serviceId: "biz-erp-configured",
      config: {}, fleetReservedRamMb: 0, nowMs: T0,
    });
    ok(order.status === "Draft", "an empty box accepts biz-erp-configured (4096MB declared, 480MB effective)");

    // The Draft row itself must persist the EFFECTIVE figure too, or a second
    // premium order sums the wrong number back out of reservedDraftRamMb —
    // the read (fleet Job rows, already lane-aware) and write (this Draft
    // row) sides have to agree.
    const reserved = await reservedDraftRamMb(client, T0);
    ok(reserved === 480, `the draft reserves the effective 480MB, not the declared 4096MB (got ${reserved})`);
  }

  section("capacity: a non-Frappe 'premium' product keeps its REAL declared footprint");
  {
    // biz-db-medium is capacityClass "premium" (so laneFor() routes it to the
    // bench lane) but is NOT a Frappe site — it has no benchApps, and
    // deploy/vps/bin/murzak-bench-provision refuses to build it. It is
    // fulfilled as a real dedicated resource, so it must NOT get the cheap
    // bench-tenant discount: undercharging it at 480MB let FOUR fit on this
    // box (1,920MB of a 2,550MB threshold), where its real 4,096MB footprint
    // allows exactly zero — the same situation biz-erp-configured is in, and
    // for the same reason (both are bigger than the whole sellable pool).
    //
    // This restores the pre-lane-aware-capacity behavior verified at
    // 146ec6e, before "premium" was ever conflated with "cheap bench
    // tenant": a single biz-db-medium order was rejected there too.
    await throws(
      () => createOrder({
        client: makeClient(), webAccountName: "acct-db", serviceId: "biz-db-medium",
        config: {}, fleetReservedRamMb: 0, nowMs: T0,
      }),
      409, "a single biz-db-medium order is refused even on an EMPTY box — its real 4096MB cannot fit the 2550MB threshold"
    );
  }

  section("capacity: a lone premium order still refuses once it would tip the (effective) threshold");
  {
    // Confirms the fix does not just always pass premium orders through — the
    // gate still bites, just at the EFFECTIVE size (480MB), not the declared
    // one. thresholdMb() is 85% of sellableRamMb (3000MB) = 2550MB.
    await throws(
      () => createOrder({
        client: makeClient(), webAccountName: "a", serviceId: "biz-erp-configured",
        config: {}, fleetReservedRamMb: 2400, nowMs: T0, // 2400 + 480 = 2880 > 2550
      }),
      409, "a premium order can still be refused once effective usage exceeds threshold"
    );
  }

  section("capacity: an order that adds no RAM is never refused for capacity");
  {
    // A domain registration uses no box RAM. On a box that is ALREADY over the
    // threshold (other paths can put it there, and the threshold itself drops
    // when MAIL_STACK_RAM_MB is set), "reserved + 0 > threshold" was still
    // true, so buying a domain showed "We are at capacity". The fleet gate in
    // orderCapacity.js already skips zero-footprint purchases; this one did not.
    const full = thresholdMb() + 500;
    const o = await createOrder({
      client: makeClient(), webAccountName: "a", serviceId: "domain-com",
      config: { domain: "acme.com" }, fleetReservedRamMb: full, nowMs: T0,
    });
    ok(o && o.serviceId === "domain-com" && o.status === "Draft", "a domain order is created on an over-threshold box");

    // The gate still bites for anything that does take RAM on that same box.
    await throws(
      () => createOrder({
        client: makeClient(), webAccountName: "a", serviceId: "starter-web-hosting",
        config: {}, fleetReservedRamMb: full, nowMs: T0,
      }),
      409, "a RAM-holding order is still refused on the same over-threshold box"
    );

    // Same rule when companions are edited: replacing the list on a domain
    // order (still zero RAM) must not be refused either.
    process.env.BUNDLES_ENABLED = "true";
    const client = makeClient();
    const d = await createOrder({
      client, webAccountName: "a", serviceId: "domain-com",
      config: { domain: "acme.com" }, fleetReservedRamMb: 0, nowMs: T0,
    });
    const after = await setCompanions({
      client, orderId: d.id, webAccountName: "a", companions: [], fleetReservedRamMb: full, nowMs: T0 + 1000,
    });
    ok(after && after.id === d.id, "companions can be saved on a zero-RAM order when the box is over threshold");
  }

  section("getOrder: ownership, renewal heartbeat, paid derivation");
  {
    const invoices = { "PINV-1": { name: "PINV-1", status: "Paid" } };
    const client = makeClient({ invoices });
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await throws(() => getOrder({ client, webAccountName: "intruder", orderId: o.id, nowMs: T0 }), 403, "not-owner is 403");
    const renewed = await getOrder({ client, webAccountName: "a", orderId: o.id, nowMs: T0 + 60_000, renew: true });
    ok(Date.parse(renewed.reservationExpiresAt) === T0 + 60_000 + RESERVATION_TTL_MS, "heartbeat renews reservation");
    await linkInvoice({ client, orderId: o.id, invoiceDocName: "PINV-1" });
    const paid = await getOrder({ client, webAccountName: "a", orderId: o.id, nowMs: T0 + 120_000 });
    ok(paid.status === "Paid", "linked Paid invoice flips order to Paid");
    ok((await reservedDraftRamMb(client, T0 + 120_000)) === 0, "paid order no longer reserves");
  }

  section("Important 5: domain purchases must have config.domain matching the charged serviceId's TLD");
  {
    // Crafted request: charged for the cheap .co.ke product (KES 1,200) but
    // supplying a .io domain (real price KES 4,500) — must be rejected, not
    // silently priced at the cheaper product.
    await throws(
      () => createOrder({
        client: makeClient(), webAccountName: "a", serviceId: "domain-coke",
        config: { domain: "acme.io" }, fleetReservedRamMb: 0, nowMs: T0,
      }),
      400, "TLD mismatch (domain-coke charged, .io domain supplied) is refused"
    );
    await throws(
      () => createOrder({
        client: makeClient(), webAccountName: "a", serviceId: "domain-com",
        config: {}, fleetReservedRamMb: 0, nowMs: T0,
      }),
      400, "missing config.domain on a domain product is refused"
    );
    await throws(
      () => createOrder({
        client: makeClient(), webAccountName: "a", serviceId: "domain-com",
        config: { domain: "not a domain!!" }, fleetReservedRamMb: 0, nowMs: T0,
      }),
      400, "malformed domain string is refused"
    );
    // Matching TLD succeeds and the domain flows into config for later reads
    // (Critical 2 / Important 6 depend on this round-tripping).
    const client = makeClient();
    const order = await createOrder({
      client, webAccountName: "a", serviceId: "domain-com",
      // priceKes here is just opaque display config, not cross-checked
      // against the catalog — order.monthlyKes below is what's actually
      // derived from getServiceMeta("domain-com"), which is the real price.
      config: { domain: "acme.com", priceKes: 4200 }, fleetReservedRamMb: 0, nowMs: T0,
    });
    ok(order.config?.domain === "acme.com", "matching TLD is accepted and the domain round-trips through config");
    // 4200 as of 2026-08-17's wholesale-cost pricing correction — see
    // DOMAIN_TLD_PRICES in backend/server.js.
    ok(order.monthlyKes === 4200 && order.category === "Domain Registration", "domain-com prices at KES 4200 and carries its category");
    // A subdomain of the right TLD is still that TLD (co.ke has a longer,
    // more specific TLD than .com, so this also guards against a prefix
    // false-positive like "acmeXcom" or "acme.company").
    const client2 = makeClient();
    await createOrder({
      client: client2, webAccountName: "a", serviceId: "domain-coke",
      config: { domain: "my-shop.co.ke" }, fleetReservedRamMb: 0, nowMs: T0,
    });
    await throws(
      () => createOrder({
        client: makeClient(), webAccountName: "a", serviceId: "domain-com",
        config: { domain: "acme.company" }, fleetReservedRamMb: 0, nowMs: T0,
      }),
      400, "a TLD that merely starts with .com (e.g. .company) is refused, not treated as a match"
    );
  }

  section("createOrder: dedups a rapid repeat click for the same account+service+config");
  {
    const client = makeClient();
    const o1 = await createOrder({
      client, webAccountName: "a", serviceId: "starter-web-hosting",
      config: { domainChoice: "Use Murzak Subdomain" }, fleetReservedRamMb: 0, nowMs: T0,
    });
    const o2 = await createOrder({
      client, webAccountName: "a", serviceId: "starter-web-hosting",
      config: { domainChoice: "Use Murzak Subdomain" }, fleetReservedRamMb: 0, nowMs: T0 + 500,
    });
    ok(o2.id === o1.id, "second rapid click returns the same Draft order instead of creating a duplicate");
    ok(Object.keys(client.docs).length === 1, "only one order doc was actually created");
  }

  section("createOrder: does NOT dedup a different service, a different config, a different account, or a click outside the dedup window");
  {
    const client = makeClient();
    const o1 = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    const o2 = await createOrder({ client, webAccountName: "a", serviceId: "starter-storage", config: {}, fleetReservedRamMb: 0, nowMs: T0 + 500 });
    ok(o2.id !== o1.id, "different service is not deduped");

    const client2 = makeClient();
    const o3 = await createOrder({ client: client2, webAccountName: "a", serviceId: "domain-com", config: { domain: "acme.com" }, fleetReservedRamMb: 0, nowMs: T0 });
    const o4 = await createOrder({ client: client2, webAccountName: "a", serviceId: "domain-com", config: { domain: "other.com" }, fleetReservedRamMb: 0, nowMs: T0 + 500 });
    ok(o4.id !== o3.id, "different config is not deduped");

    const client3 = makeClient();
    const o5 = await createOrder({ client: client3, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    const o6 = await createOrder({ client: client3, webAccountName: "b", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 + 500 });
    ok(o6.id !== o5.id, "different account is not deduped");

    const client4 = makeClient();
    const o7 = await createOrder({ client: client4, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    const o8 = await createOrder({ client: client4, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 + 60_000 });
    ok(o8.id !== o7.id, "a repeat click well outside the dedup window creates a new order");
  }

  section("cancelOrder releases the reservation");
  {
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await cancelOrder({ client, webAccountName: "a", orderId: o.id });
    ok((await reservedDraftRamMb(client, T0)) === 0, "cancelled order stops counting");
  }

  section("cancelOrder cleans up its linked invoice (regression: live 2026-08-11 bug — cancelling left an Unpaid invoice that the NEXT unrelated order silently reused/merged into, charging for both)");
  {
    // Sole line item on its invoice -> the whole invoice should be voided,
    // not left "Unpaid" for the next purchase to pick up.
    const client = makeClient({
      invoices: { "INV-1": { name: "INV-1", status: "Unpaid", selected_services: [{ service_id: "starter-web-hosting" }] } },
    });
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client, orderId: o.id, invoiceDocName: "INV-1" });
    await cancelOrder({ client, webAccountName: "a", orderId: o.id });
    ok(client.invoices["INV-1"].status === "Deleted", "sole-line-item invoice is voided on cancel");

    // Shared invoice with another (still-live) service -> only THIS order's
    // line is removed; the invoice stays Unpaid for the other item.
    const client2 = makeClient({
      invoices: {
        "INV-2": {
          name: "INV-2", status: "Unpaid",
          selected_services: [{ service_id: "starter-web-hosting" }, { service_id: "starter-storage" }],
        },
      },
    });
    const o2 = await createOrder({ client: client2, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client: client2, orderId: o2.id, invoiceDocName: "INV-2" });
    await cancelOrder({ client: client2, webAccountName: "a", orderId: o2.id });
    ok(client2.invoices["INV-2"].status === "Unpaid", "shared invoice stays Unpaid when another line item remains");
    ok(
      client2.invoices["INV-2"].selected_services.length === 1 &&
      client2.invoices["INV-2"].selected_services[0].service_id === "starter-storage",
      "only the cancelled order's own line item is removed"
    );
    ok(
      client2.invoices["INV-2"].amount === sumSelectedServicesMonthlyKes([{ service_id: "starter-storage" }]) &&
      client2.invoices["INV-2"].amount !== sumSelectedServicesMonthlyKes(
        [{ service_id: "starter-web-hosting" }, { service_id: "starter-storage" }]
      ),
      "invoice amount is recomputed for the remaining line items, not left stale (the other half of the same bug)"
    );

    // Invoice already Paid -> never touched by a cancel (nothing to clean up,
    // and voiding a paid invoice would be a real billing bug).
    const client3 = makeClient({
      invoices: { "INV-3": { name: "INV-3", status: "Paid", selected_services: [{ service_id: "starter-web-hosting" }] } },
    });
    const o3 = await createOrder({ client: client3, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client: client3, orderId: o3.id, invoiceDocName: "INV-3" });
    await cancelOrder({ client: client3, webAccountName: "a", orderId: o3.id });
    ok(
      client3.invoices["INV-3"].status === "Paid" && client3.invoices["INV-3"].selected_services.length === 1,
      "a Paid invoice is never modified by cancelling its (already-fulfilled) order"
    );
  }

  // ------------------------------------------------------------------
  // reconcileDraftOrders — the admin-visible sweep companion to getOrder's
  // lazy per-request check. Catches orders whose invoice was paid via a
  // channel that never revisits checkout (webhook), and expires long-dead
  // Draft orders that never got an invoice at all.
  // ------------------------------------------------------------------
  section("reconcileDraftOrders: flips to Paid when the linked invoice paid via webhook");
  {
    const client = makeClient({ invoices: { "INV-R1": { name: "INV-R1", status: "Paid" } } });
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client, orderId: o.id, invoiceDocName: "INV-R1" });
    const summary = await reconcileDraftOrders({ client, nowMs: T0 + 5 * 60 * 1000 });
    ok(summary.checked === 1, "one Draft order checked");
    ok(summary.flippedPaid === 1, "flipped to Paid");
    ok(client.docs[o.id].status === "Paid", "order doc actually updated in the store");
  }

  section("reconcileDraftOrders: leaves an order alone while its invoice is still Unpaid and fresh");
  {
    const client = makeClient({ invoices: { "INV-R2": { name: "INV-R2", status: "Unpaid" } } });
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client, orderId: o.id, invoiceDocName: "INV-R2" });
    const summary = await reconcileDraftOrders({ client, nowMs: T0 + 5 * 60 * 1000 });
    ok(summary.flippedPaid === 0 && summary.expired === 0, "not touched — invoice unpaid, reservation still fresh");
    ok(client.docs[o.id].status === "Draft", "order doc unchanged");
  }

  section("reconcileDraftOrders: expires a no-invoice order once its reservation is stale past the grace period");
  {
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    // Reservation expires at T0+30min; well past a 1h grace period by T0+3h.
    const summary = await reconcileDraftOrders({ client, nowMs: T0 + 3 * 60 * 60 * 1000, staleGraceMs: 60 * 60 * 1000 });
    ok(summary.expired === 1, "expired");
    ok(client.docs[o.id].status === "Cancelled", "order doc flipped to Cancelled, not silently left Draft forever");
  }

  section("reconcileDraftOrders: does NOT expire a no-invoice order still inside the grace period");
  {
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    // Reservation expired at T0+30min, but only 40min past that — inside a 24h grace.
    const summary = await reconcileDraftOrders({ client, nowMs: T0 + RESERVATION_TTL_MS + 40 * 60 * 1000, staleGraceMs: 24 * 60 * 60 * 1000 });
    ok(summary.expired === 0, "not yet expired — still within the grace window (default 24h)");
    ok(client.docs[o.id].status === "Draft", "order doc unchanged");
  }

  section("reconcileDraftOrders: mixed batch — correct per-order outcome, no cross-contamination");
  {
    const client = makeClient({ invoices: { "INV-R3": { name: "INV-R3", status: "Paid" } } });
    const oPaid = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client, orderId: oPaid.id, invoiceDocName: "INV-R3" });
    const oStale = await createOrder({ client, webAccountName: "a", serviceId: "starter-storage", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    const oFresh = await createOrder({ client, webAccountName: "a", serviceId: "starter-hrpay", config: {}, fleetReservedRamMb: 0, nowMs: T0 + 3 * 60 * 60 * 1000 });
    const summary = await reconcileDraftOrders({ client, nowMs: T0 + 3 * 60 * 60 * 1000, staleGraceMs: 60 * 60 * 1000 });
    ok(summary.checked === 3, "all three checked");
    ok(summary.flippedPaid === 1 && summary.expired === 1, "exactly one of each outcome");
    ok(client.docs[oPaid.id].status === "Paid", "paid one flipped");
    ok(client.docs[oStale.id].status === "Cancelled", "stale one expired");
    ok(client.docs[oFresh.id].status === "Draft", "fresh one (created at sweep time) untouched");
  }

  section("reconcileDraftOrders: doctype missing degrades to an error count, never throws");
  {
    const brokenClient = {
      get: async () => { const e = new Error("417"); e.response = { status: 417 }; throw e; },
    };
    const summary = await reconcileDraftOrders({ client: brokenClient, nowMs: T0 });
    ok(summary.errors === 1 && summary.checked === 0, "degrades cleanly instead of throwing into the sweep loop");
  }


  // ------------------------------------------------------------------
  // Bundles: companions, saving, 14-day window
  // ------------------------------------------------------------------
  section("bundles: createOrder with companions stores summed footprint, saving and totalDue");
  {
    process.env.BUNDLES_ENABLED = "true";
    const client = makeClient();
    const pos = getServiceMeta("biz-pos-inventory");
    const email = getServiceMeta("starter-email");
    const o = await createOrder({
      client, webAccountName: "a", serviceId: "biz-pos-inventory", config: { bundle: { savingKes: 999999, companions: [] } },
      companions: [{ serviceId: "starter-email", config: {} }], fleetReservedRamMb: 0, nowMs: T0,
    });
    const raw = client.docs[o.id];
    const expRam = effectiveFootprint(pos).ramMb + effectiveFootprint(email).ramMb;
    ok(raw.ram_mb === expRam, `ram_mb is the summed effective footprint (${raw.ram_mb} vs ${expRam})`);
    ok(o.totalDueKes === pos.monthlyKes + pos.setupKes + email.monthlyKes + email.setupKes - email.monthlyKes, "totalDue = primary + setup + companion - saving (first month free)");
    ok(o.bundleSavingKes === email.monthlyKes, "bundleSavingKes reported");
    ok(o.companions.length === 1 && o.companions[0].serviceId === "starter-email" && o.companions[0].monthlyKes === email.monthlyKes && !!o.companions[0].serviceName, "companions in API shape");
    ok(o.bundleWindowEndsAtMs === null, "never-paid order has null window");
    const stored = JSON.parse(raw.config_json);
    ok(stored.bundle.savingKes === email.monthlyKes && stored.bundle.companions.length === 1, "client-sent config.bundle is ignored, server bundle stored");
  }

  section("bundles: no companions behaves as before (even with BUNDLES_ENABLED off)");
  {
    delete process.env.BUNDLES_ENABLED;
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: { bundle: { x: 1 } }, fleetReservedRamMb: 0, nowMs: T0 });
    ok(o.companions.length === 0 && o.bundleSavingKes === 0 && o.totalDueKes === 1700, "plain order unchanged");
    ok(!("bundle" in JSON.parse(client.docs[o.id].config_json)), "client bundle key dropped even without companions");
    await throws(
      () => createOrder({ client, webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, companions: [{ serviceId: "starter-email" }], fleetReservedRamMb: 0, nowMs: T0 }),
      422, "companions with bundles disabled -> 422"
    );
    process.env.BUNDLES_ENABLED = "true";
  }

  section("bundles: capacity is checked against the summed footprint, no Draft row on failure");
  {
    const posRam = effectiveFootprint(getServiceMeta("biz-pos-inventory")).ramMb;
    const crmRam = effectiveFootprint(getServiceMeta("biz-crm-helpdesk")).ramMb;
    const fleet = thresholdMb() - posRam - Math.floor(crmRam / 2);
    const client = makeClient();
    const solo = await createOrder({ client: makeClient(), webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, fleetReservedRamMb: fleet, nowMs: T0 });
    ok(solo.status === "Draft", "primary alone fits");
    await throws(
      () => createOrder({ client, webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, companions: [{ serviceId: "biz-crm-helpdesk" }], fleetReservedRamMb: fleet, nowMs: T0 }),
      409, "primary + companion over threshold -> 409"
    );
    ok(Object.keys(client.docs).length === 0, "no Draft row written");
  }

  section("bundles: drafts with different companions are not de-duplicated");
  {
    const client = makeClient();
    const a = await createOrder({ client, webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    const b = await createOrder({ client, webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, companions: [{ serviceId: "starter-email" }], fleetReservedRamMb: 0, nowMs: T0 + 100 });
    const c = await createOrder({ client, webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, companions: [{ serviceId: "starter-email" }], fleetReservedRamMb: 0, nowMs: T0 + 200 });
    ok(a.id !== b.id, "with vs without companion are distinct");
    ok(b.id === c.id, "identical companions still dedup");
  }

  section("bundles: markOrderPaid stamps the 14-day window");
  {
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, companions: [{ serviceId: "starter-email" }], fleetReservedRamMb: 0, nowMs: T0 });
    await markOrderPaid({ client, orderId: o.id, nowMs: T0 + 5000 });
    ok(client.docs[o.id].status === "Paid", "status Paid");
    ok(JSON.parse(client.docs[o.id].config_json).bundle.windowEndsAtMs === T0 + 5000 + BUNDLE_WINDOW_MS, "windowEndsAtMs = nowMs + 14 days");
    ok(JSON.parse(client.docs[o.id].config_json).bundle.companions.length === 1, "companions preserved");
    const api = await getOrder({ client, webAccountName: "a", orderId: o.id, nowMs: T0 + 6000 });
    ok(api.bundleWindowEndsAtMs === T0 + 5000 + BUNDLE_WINDOW_MS, "API exposes window");

    const plain = await createOrder({ client, webAccountName: "a", serviceId: "starter-storage", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await markOrderPaid({ client, orderId: plain.id, nowMs: T0 });
    ok(JSON.parse(client.docs[plain.id].config_json).bundle.windowEndsAtMs === T0 + BUNDLE_WINDOW_MS, "creates config.bundle when absent");
  }

  section("bundles: getOrder and reconcileDraftOrders paid flips stamp the window");
  {
    const client = makeClient({ invoices: { "INV-B1": { name: "INV-B1", status: "Paid" }, "INV-B2": { name: "INV-B2", status: "Paid" } } });
    const o1 = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client, orderId: o1.id, invoiceDocName: "INV-B1" });
    const g = await getOrder({ client, webAccountName: "a", orderId: o1.id, nowMs: T0 + 1000 });
    ok(g.status === "Paid" && g.bundleWindowEndsAtMs === T0 + 1000 + BUNDLE_WINDOW_MS, "getOrder flip stamps window");
    const o2 = await createOrder({ client, webAccountName: "a", serviceId: "starter-storage", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client, orderId: o2.id, invoiceDocName: "INV-B2" });
    await reconcileDraftOrders({ client, nowMs: T0 + 2000 });
    ok(JSON.parse(client.docs[o2.id].config_json).bundle.windowEndsAtMs === T0 + 2000 + BUNDLE_WINDOW_MS, "sweep flip stamps window");
  }

  section("bundles: setCompanions");
  {
    const client = makeClient();
    const pos = getServiceMeta("biz-pos-inventory");
    const o = await createOrder({ client, webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, companions: [{ serviceId: "starter-email" }, { serviceId: "domain-com", config: { domain: "x.com" } }], fleetReservedRamMb: 0, nowMs: T0 });
    const before = client.docs[o.id].ram_mb;
    const upd = await setCompanions({ client, webAccountName: "a", orderId: o.id, companions: [{ serviceId: "domain-com", config: { domain: "x.com" } }], nowMs: T0, fleetReservedRamMb: 0 });
    ok(upd.companions.length === 1 && upd.companions[0].serviceId === "domain-com", "email removed");
    ok(client.docs[o.id].ram_mb === effectiveFootprint(pos).ramMb && client.docs[o.id].ram_mb <= before, "ram_mb recomputed");
    const dom = getServiceMeta("domain-com");
    ok(upd.bundleSavingKes === 1575 && upd.totalDueKes === pos.monthlyKes + pos.setupKes + dom.monthlyKes + dom.setupKes - 1575, "saving + totalDue recomputed");
    await throws(() => setCompanions({ client, webAccountName: "intruder", orderId: o.id, companions: [], nowMs: T0, fleetReservedRamMb: 0 }), 403, "non-owner 403");
    await linkInvoice({ client, orderId: o.id, invoiceDocName: "INV-X" });
    try { await setCompanions({ client, webAccountName: "a", orderId: o.id, companions: [], nowMs: T0, fleetReservedRamMb: 0 }); ok(false, "invoice refuses"); }
    catch (e) { ok(e.statusCode === 409 && e.code === "ORDER_HAS_INVOICE", "refuses with 409 ORDER_HAS_INVOICE once invoiced"); }
  }

  section("bundles: setCompanions capacity");
  {
    const posRam = effectiveFootprint(getServiceMeta("biz-pos-inventory")).ramMb;
    const crmRam = effectiveFootprint(getServiceMeta("biz-crm-helpdesk")).ramMb;
    const fleet = thresholdMb() - posRam - Math.floor(crmRam / 2);
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "biz-pos-inventory", config: {}, fleetReservedRamMb: fleet, nowMs: T0 });
    await throws(() => setCompanions({ client, webAccountName: "a", orderId: o.id, companions: [{ serviceId: "biz-crm-helpdesk" }], nowMs: T0, fleetReservedRamMb: fleet }), 409, "own reservation excluded, summed footprint still breaks threshold");
    ok(client.docs[o.id].ram_mb === posRam, "row untouched on failure");
  }


  section("I2: setCompanions enforces the per-order cap on primary + companions (422, no write)");
  {
    // The cap is pinned here so the case does not depend on the configured limit.
    process.env.SELF_SERVE_ORDER_RAM_CAP_MB = "2048";
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "biz-scalable-webapp", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    const before = JSON.stringify(client.docs[o.id]);
    const writes = [];
    const realPut = client.put;
    client.put = async (url, body) => { writes.push(url); return realPut(url, body); };
    await throws(() => setCompanions({ client, webAccountName: "a", orderId: o.id, companions: [{ serviceId: "biz-crm-helpdesk" }], nowMs: T0, fleetReservedRamMb: 0 }),
      422, "2,048 + 480 = 2,528 over the 2,048 cap");
    ok(writes.length === 0 && JSON.stringify(client.docs[o.id]) === before, "nothing written");
    delete process.env.SELF_SERVE_ORDER_RAM_CAP_MB;
  }

  section("bundles: markOrderPaid idempotency + preserves concurrent config writes");
  {
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await markOrderPaid({ client, orderId: o.id, nowMs: T0 });
    await markOrderPaid({ client, orderId: o.id, nowMs: T0 + 99_000 });
    ok(JSON.parse(client.docs[o.id].config_json).bundle.windowEndsAtMs === T0 + BUNDLE_WINDOW_MS, "second call does not extend the window");

    const c2 = makeClient({ invoices: { "INV-C": { name: "INV-C", status: "Paid" } } });
    const o2 = await createOrder({ client: c2, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client: c2, orderId: o2.id, invoiceDocName: "INV-C" });
    const staleDoc = { ...c2.docs[o2.id] };
    c2.docs[o2.id].config_json = JSON.stringify({ ...JSON.parse(c2.docs[o2.id].config_json), reconcile: { state: "done" }, slug: "shop" });
    await markOrderPaid({ client: c2, orderId: o2.id, nowMs: T0, doc: staleDoc });
    const cfg = JSON.parse(c2.docs[o2.id].config_json);
    ok(cfg.reconcile?.state === "done" && cfg.slug === "shop" && cfg.bundle.windowEndsAtMs === T0 + BUNDLE_WINDOW_MS, "config written after the caller's read survives the Paid transition");
  }

  section("minor: with BUNDLES_ENABLED off, markOrderPaid writes exactly { status: 'Paid' } (no window stamp)");
  {
    const client = makeClient({ invoices: { "INV-OFF": { name: "INV-OFF", status: "Paid" } } });
    delete process.env.BUNDLES_ENABLED;
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: { domainChoice: "x" }, fleetReservedRamMb: 0, nowMs: T0 });
    await linkInvoice({ client, orderId: o.id, invoiceDocName: "INV-OFF" });
    const cfgBefore = client.docs[o.id].config_json;
    const bodies = [];
    const realPut = client.put;
    client.put = async (url, body) => { bodies.push(body); return realPut(url, body); };
    const g = await getOrder({ client, webAccountName: "a", orderId: o.id, nowMs: T0 + 10 });
    process.env.BUNDLES_ENABLED = "true";
    ok(g.status === "Paid", "flipped to Paid");
    ok(JSON.stringify(bodies) === JSON.stringify([{ status: "Paid" }]), `only { status: "Paid" } written: ${JSON.stringify(bodies)}`);
    ok(client.docs[o.id].config_json === cfgBefore && g.bundleWindowEndsAtMs === null, "config_json byte-identical, no window");
  }

  section("bundles: setCompanions with an empty list works while bundles are disabled");
  {
    const client = makeClient();
    const o = await createOrder({ client, webAccountName: "a", serviceId: "starter-web-hosting", config: {}, fleetReservedRamMb: 0, nowMs: T0 });
    delete process.env.BUNDLES_ENABLED;
    const upd = await setCompanions({ client, webAccountName: "a", orderId: o.id, companions: [], nowMs: T0, fleetReservedRamMb: 0 });
    ok(upd.companions.length === 0 && upd.bundleSavingKes === 0, "empty list accepted with BUNDLES_ENABLED off");
    client.docs[o.id].service_id = "ghost";
    await throws(() => setCompanions({ client, webAccountName: "a", orderId: o.id, companions: [], nowMs: T0, fleetReservedRamMb: 0 }), 400, "unknown order service_id -> 400");
    process.env.BUNDLES_ENABLED = "true";
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) { fails.forEach((f) => console.error(" -", f)); process.exit(1); }
})();
