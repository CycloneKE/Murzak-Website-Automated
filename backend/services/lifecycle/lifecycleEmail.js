// services/lifecycle/lifecycleEmail.js
//
// Two customer-lifecycle emails, and the opt-out and feedback they carry.
//
//   nudge    One reminder to a VERIFIED account that registered a few days ago
//            and has never ordered anything. Asks what they were hoping to do,
//            so we learn why people stop at the door.
//   checkin  One product check-in to the owner of a live app shop (Murzak POS),
//            about a week after it went live. A 1 to 5 tap and a reply address,
//            so we learn what works and what to improve.
//
// RULES THAT KEEP THIS SAFE
//   - Each person gets each email at most once. The ledger is the Frappe doctype
//     "Lifecycle Email" whose name is the key, so a second claim is refused by
//     the database (HTTP 409), not by hope.
//   - Nothing is sent unless it can be recorded. If the doctype is missing the
//     sweep returns an error and sends nothing.
//   - An address that opted out (any link in any of these emails) is never
//     emailed again. Opt-outs live in the same ledger.
//   - Every email carries an unsubscribe link and the List-Unsubscribe headers.
//   - Staff addresses (ADMIN_EMAILS) are never emailed.
//   - Both sweeps are OFF unless switched on in the environment, and have a dry
//     run that logs who would be emailed and sends nothing.
//
// Pure helpers are exported for tests; the sweeps take their collaborators
// (client, sendMail, clock) as arguments.

const crypto = require("crypto");
const { JOB_DOCTYPE } = require("../provisioning/constants");
const { getServiceMeta } = require("../provisioning/catalog");
const { APP_ADDRESS_SUFFIX } = require("../apps/appOrder");
const welcome = require("../apps/welcomeEmail");

const LIFECYCLE_DOCTYPE = "Lifecycle Email";
const WEB_ACCOUNT_DOCTYPE = "Web Account";
const ORDER_DOCTYPE = "Checkout Order";

const DAY_MS = 24 * 60 * 60 * 1000;
const MAX_ATTEMPTS = 3;
const SENDING_STALE_MS = 15 * 60 * 1000;
const MAX_PER_SWEEP = 10;
const MAX_COMMENT_CHARS = 1000;

const PRODUCT_NAMES = { pos: "Murzak POS" };

// ---------------------------------------------------------------- small utils

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );
}

function sqlTime(ms) {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return (
    `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ` +
    `${p(d.getUTCHours())}:${p(d.getUTCMinutes())}:${p(d.getUTCSeconds())}`
  );
}

function normEmail(s) {
  return String(s || "").trim().toLowerCase();
}

function oneLine(s) {
  return String(s ?? "").replace(/[\r\n]+/g, " ").trim();
}

// ------------------------------------------------------------- signed links

/**
 * Links in these emails are authorised by an HMAC, not by a login: the owner
 * clicks from their inbox, usually on a phone, and must not be asked to sign in
 * just to stop receiving mail. The key is derived, so it is never the raw
 * session secret. No secret means no links, which means no emails.
 */
function linkKey() {
  const secret = process.env.LIFECYCLE_LINK_SECRET || process.env.SESSION_SECRET;
  if (!secret) return null;
  return crypto.createHash("sha256").update(`lifecycle-links:${secret}`).digest();
}

function signToken(purpose, value, key = linkKey()) {
  if (!key) return "";
  return crypto.createHmac("sha256", key).update(`${purpose}:${value}`).digest("hex").slice(0, 40);
}

function verifyToken(purpose, value, token, key = linkKey()) {
  if (!key || typeof token !== "string" || token.length !== 40) return false;
  const want = Buffer.from(signToken(purpose, value, key));
  const got = Buffer.from(token);
  return want.length === got.length && crypto.timingSafeEqual(want, got);
}

const unsubscribeToken = (email) => signToken("unsub", normEmail(email));
const feedbackToken = (order) => signToken("fb", String(order || ""));

function unsubscribeUrl(base, email) {
  return `${base}/api/lifecycle/unsubscribe?e=${encodeURIComponent(normEmail(email))}&t=${unsubscribeToken(email)}`;
}

function feedbackUrl(base, order, rating) {
  return `${base}/api/lifecycle/feedback?o=${encodeURIComponent(order)}&r=${rating}&t=${feedbackToken(order)}`;
}

/** The List-Unsubscribe pair mail clients use for their own "unsubscribe" button. */
function unsubscribeHeaders(url, supportEmail) {
  const mailto = supportEmail ? `, <mailto:${supportEmail}?subject=unsubscribe>` : "";
  return {
    "List-Unsubscribe": `<${url}>${mailto}`,
    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
  };
}

// ------------------------------------------------------------------- ledger

/** Doc name for a (kind, subject) pair. Hashed so odd characters never reach Frappe. */
function keyFor(kind, subject) {
  const h = crypto.createHash("sha256").update(String(subject).trim().toLowerCase()).digest("hex").slice(0, 24);
  return `${kind}-${h}`;
}

function isDuplicate(e) {
  const text = `${e?.response?.data?.exception || ""} ${e?.response?.data?._error_message || ""} ${e?.message || ""}`;
  return e?.response?.status === 409 || /duplicate|already exists/i.test(text);
}

async function getRow(client, key) {
  try {
    const res = await client.get(`/api/resource/${encodeURIComponent(LIFECYCLE_DOCTYPE)}/${encodeURIComponent(key)}`);
    return res.data?.data || null;
  } catch (e) {
    if (e?.response?.status === 404) return null;
    throw e;
  }
}

/** Creates the row. Returns the row, or null when another writer already holds the key. */
async function createRow(client, row) {
  try {
    const res = await client.post(`/api/resource/${encodeURIComponent(LIFECYCLE_DOCTYPE)}`, row);
    return res.data?.data || row;
  } catch (e) {
    if (isDuplicate(e)) return null;
    throw e;
  }
}

async function updateRow(client, key, patch) {
  const res = await client.put(`/api/resource/${encodeURIComponent(LIFECYCLE_DOCTYPE)}/${encodeURIComponent(key)}`, patch);
  return res.data?.data || null;
}

/** All rows of one kind, as a Map keyed by doc name. Throws if the doctype is missing. */
async function loadLedger(client, kind) {
  const res = await client.get(`/api/resource/${encodeURIComponent(LIFECYCLE_DOCTYPE)}`, {
    params: {
      fields: JSON.stringify(["name", "key", "kind", "state", "attempts", "at", "email"]),
      filters: JSON.stringify([["kind", "=", kind]]),
      limit_page_length: 5000,
    },
  });
  const map = new Map();
  for (const r of res.data?.data || []) {
    if (r?.kind === kind) map.set(r.key || r.name, r);
  }
  return map;
}

/** Pure: should this ledger row (or no row) lead to an email now? */
function ledgerDecision(row, nowMs) {
  if (!row) return { send: true, attempts: 0 };
  if (row.state === "sent" || row.state === "optout") return { send: false, reason: "already handled" };
  const attempts = Number(row.attempts || 0);
  if (row.state === "sending") {
    const at = Date.parse(`${String(row.at || "").replace(" ", "T")}Z`);
    if (Number.isFinite(at) && nowMs - at < SENDING_STALE_MS) return { send: false, reason: "another sweep is sending" };
    return { send: true, attempts };
  }
  if (row.state === "failed" && attempts >= MAX_ATTEMPTS) return { send: false, reason: "gave up" };
  return { send: true, attempts };
}

async function recordOptOut(client, email, nowMs = Date.now()) {
  const e = normEmail(email);
  if (!e) return false;
  await createRow(client, {
    key: keyFor("optout", e),
    kind: "optout",
    state: "optout",
    email: e,
    at: sqlTime(nowMs),
  });
  return true; // an existing row means they were already opted out: same outcome
}

async function isOptedOut(client, email) {
  return !!(await getRow(client, keyFor("optout", normEmail(email))));
}

/**
 * Stores an owner's rating and comment on their check-in row. Only a row that
 * was actually sent can be answered, and the rating is clamped to 1 to 5.
 */
async function recordFeedback(client, order, rating, comment, nowMs = Date.now()) {
  const r = Math.round(Number(rating));
  if (!(r >= 1 && r <= 5)) return { ok: false, reason: "bad rating" };
  const key = keyFor("checkin", order);
  const row = await getRow(client, key);
  if (!row || row.state !== "sent") return { ok: false, reason: "no such check-in" };
  await updateRow(client, key, {
    rating: r,
    comment: String(comment || "").trim().slice(0, MAX_COMMENT_CHARS),
    responded_at: sqlTime(nowMs),
  });
  return { ok: true, rating: r };
}

/** Admin summary: how many sent and answered, the average, and the latest comments. */
async function feedbackSummary(client) {
  const res = await client.get(`/api/resource/${encodeURIComponent(LIFECYCLE_DOCTYPE)}`, {
    params: {
      fields: JSON.stringify(["name", "kind", "state", "email", "ref", "rating", "comment", "responded_at", "at"]),
      filters: JSON.stringify([["kind", "in", ["checkin", "nudge"]]]),
      order_by: "modified desc",
      limit_page_length: 1000,
    },
  });
  const rows = res.data?.data || [];
  const sent = (k) => rows.filter((r) => r.kind === k && r.state === "sent").length;
  const rated = rows.filter((r) => r.kind === "checkin" && Number(r.rating) >= 1);
  const avg = rated.length ? rated.reduce((s, r) => s + Number(r.rating), 0) / rated.length : null;
  const histogram = { 1: 0, 2: 0, 3: 0, 4: 0, 5: 0 };
  for (const r of rated) histogram[Number(r.rating)] = (histogram[Number(r.rating)] || 0) + 1;
  return {
    nudgesSent: sent("nudge"),
    checkinsSent: sent("checkin"),
    ratings: rated.length,
    averageRating: avg === null ? null : Math.round(avg * 10) / 10,
    histogram,
    recent: rated
      .slice()
      .sort((a, b) => String(b.responded_at || "").localeCompare(String(a.responded_at || "")))
      .slice(0, 25)
      .map((r) => ({ shop: r.ref, rating: Number(r.rating), comment: r.comment || "", at: r.responded_at || "" })),
  };
}

// ------------------------------------------------------------------- emails

function footer({ unsubUrl }) {
  return {
    text: `\n--\nYou are receiving this because you have a Murzak account. To stop emails like this, unsubscribe here: ${unsubUrl}`,
    html: `<p style="color:#8a94a3;font-size:12px;margin-top:24px">You are receiving this because you have a Murzak account. <a href="${escapeHtml(unsubUrl)}" style="color:#8a94a3">Unsubscribe from emails like this</a>.</p>`,
  };
}

const WRAP_OPEN = '<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.55;color:#1b2430;max-width:560px">';

/**
 * Pure. The one reminder to a verified account that has not ordered.
 * It asks a question on purpose: the answers tell us why people stop.
 */
function buildNudgeEmail(p) {
  const name = oneLine(p.holderName) || "there";
  const subject = "Need a hand getting started with Murzak?";
  const f = footer(p);

  const text = `Hello ${name},

Thanks for creating your Murzak account. We noticed you have not set anything up yet, so we wanted to check you are not stuck.

Murzak can run things like a point of sale for your shop (Murzak POS), business email for your own domain, and hosting for a website or app.

Two easy ways to start:
1. Open your portal and pick a service: ${p.portalUrl}
2. Reply to this email with one line on what you want to achieve, and we will suggest the right setup and walk you through it.

One more thing, if you have a moment: what were you hoping to find? Even a few words ("I wanted X but could not see it") help us fix what is confusing. A real person reads every reply.

This is the only reminder we will send about getting started.

Murzak Technologies${f.text}`;

  const html = `${WRAP_OPEN}
<p>Hello ${escapeHtml(name)},</p>
<p>Thanks for creating your Murzak account. We noticed you have not set anything up yet, so we wanted to check you are not stuck.</p>
<p>Murzak can run things like a point of sale for your shop (Murzak POS), business email for your own domain, and hosting for a website or app.</p>
<p><strong>Two easy ways to start</strong></p>
<ol style="padding-left:20px">
<li style="margin:0 0 6px"><a href="${escapeHtml(p.portalUrl)}">Open your portal</a> and pick a service.</li>
<li style="margin:0 0 6px">Reply to this email with one line on what you want to achieve, and we will suggest the right setup and walk you through it.</li>
</ol>
<p>One more thing, if you have a moment: <strong>what were you hoping to find?</strong> Even a few words ("I wanted X but could not see it") help us fix what is confusing. A real person reads every reply.</p>
<p>This is the only reminder we will send about getting started.</p>
<p style="color:#5b6676">Murzak Technologies</p>
${f.html}
</div>`;

  return { subject, text, html, headers: unsubscribeHeaders(p.unsubUrl, p.supportEmail), replyTo: p.supportEmail || undefined };
}

const RATING_LABELS = { 1: "Frustrating", 2: "Poor", 3: "Okay", 4: "Good", 5: "Great" };

/** Pure. The product check-in: a one-tap rating and three questions to reply to. */
function buildCheckinEmail(p) {
  const name = oneLine(p.holderName) || "there";
  const shop = oneLine(p.shopName) || "your shop";
  const product = oneLine(p.productName) || "Murzak";
  const subject = `How is ${product} working for you?`;
  const f = footer(p);
  const stars = [1, 2, 3, 4, 5];

  const text = `Hello ${name},

Your ${product} shop "${shop}" has been live for a little while now, and we would like to know how it is going.

How would you rate it so far? One tap, from 1 (frustrating) to 5 (great):
${stars.map((n) => `  ${n} - ${RATING_LABELS[n]}: ${p.ratingUrls[n]}`).join("\n")}

Then, if you have a minute, reply to this email and tell us:
1. What do you use most?
2. What slows you down or confuses you?
3. What is missing that you wish it had?

We read every reply, and your answers decide what we fix and build next. If something is broken and you need help right now, say so in your reply, or message us from your portal: ${p.supportUrl}

Murzak Technologies${f.text}`;

  const buttons = stars
    .map(
      (n) =>
        `<a href="${escapeHtml(p.ratingUrls[n])}" title="${RATING_LABELS[n]}" style="display:inline-block;margin:0 6px 6px 0;padding:10px 16px;border:1px solid #0a66c2;border-radius:6px;color:#0a66c2;text-decoration:none;font-weight:bold">${n}</a>`
    )
    .join("");

  const html = `${WRAP_OPEN}
<p>Hello ${escapeHtml(name)},</p>
<p>Your ${escapeHtml(product)} shop <strong>${escapeHtml(shop)}</strong> has been live for a little while now, and we would like to know how it is going.</p>
<p><strong>How would you rate it so far?</strong> One tap, from 1 (frustrating) to 5 (great):</p>
<p>${buttons}</p>
<p>Then, if you have a minute, reply to this email and tell us:</p>
<ol style="padding-left:20px">
<li style="margin:0 0 6px">What do you use most?</li>
<li style="margin:0 0 6px">What slows you down or confuses you?</li>
<li style="margin:0 0 6px">What is missing that you wish it had?</li>
</ol>
<p>We read every reply, and your answers decide what we fix and build next. If something is broken and you need help right now, say so in your reply, or <a href="${escapeHtml(p.supportUrl)}">message us from your portal</a>.</p>
<p style="color:#5b6676">Murzak Technologies</p>
${f.html}
</div>`;

  return { subject, text, html, headers: unsubscribeHeaders(p.unsubUrl, p.supportEmail), replyTo: p.supportEmail || undefined };
}

// ------------------------------------------------------------------- sweeps

function isSmtpNotConfigured(err) {
  return /SMTP env vars missing/i.test(String(err?.message || ""));
}

function smtpConfigured() {
  return !!(process.env.SMTP_HOST && process.env.SMTP_USER && process.env.SMTP_PASS);
}

function adminEmailSet(opts) {
  const raw = opts.adminEmails ?? process.env.ADMIN_EMAILS ?? "";
  const list = Array.isArray(raw) ? raw : String(raw).split(",");
  return new Set(list.map(normEmail).filter(Boolean));
}

/**
 * Common start-up checks. Returns {error} when the sweep must not run at all,
 * otherwise the resolved settings.
 */
function resolveSettings(opts) {
  const appBaseUrl = String(opts.appBaseUrl ?? process.env.APP_BASE_URL ?? "").replace(/\/+$/, "");
  const supportEmail = opts.supportEmail || process.env.SUPPORT_EMAIL || process.env.SMTP_FROM_EMAIL || "";
  if (!appBaseUrl) return { error: "APP_BASE_URL is not set; links in these emails would point to the wrong place" };
  if (!linkKey()) return { error: "SESSION_SECRET (or LIFECYCLE_LINK_SECRET) is not set; unsubscribe links cannot be signed" };
  const dryRun = !!opts.dryRun;
  if (!dryRun && !(opts.smtpConfigured ?? smtpConfigured)()) return { error: "SMTP is not configured; no lifecycle emails can be sent" };
  return {
    appBaseUrl,
    supportEmail,
    dryRun,
    nowMs: opts.nowMs ?? Date.now(),
    maxPerSweep: opts.maxPerSweep ?? MAX_PER_SWEEP,
    admins: adminEmailSet(opts),
  };
}

/**
 * Claim, send, record. Returns "sent" | "failed" | "skipped".
 * The claim is a create (or, on a retry, a flip back to "sending"). Two sweeps
 * racing on a NEW email cannot both win: the second create is refused.
 */
async function deliver(client, { kind, subject, to, webAccount, mail, existing, decision, nowMs, sendMail }) {
  const key = keyFor(kind, subject);
  const attempts = decision.attempts || 0;
  if (!existing) {
    const created = await createRow(client, {
      key, kind, state: "sending", email: to, web_account: webAccount || "", ref: subject, attempts: 0, at: sqlTime(nowMs),
    });
    if (!created) return "skipped"; // someone else claimed it first
  } else {
    await updateRow(client, key, { state: "sending", at: sqlTime(nowMs) });
  }
  try {
    await sendMail({ to, ...mail });
    await updateRow(client, key, { state: "sent", at: sqlTime(nowMs), error: "" });
    return "sent";
  } catch (sendErr) {
    if (isSmtpNotConfigured(sendErr)) {
      // A platform setting, not this person's fault: do not spend their attempts.
      await updateRow(client, key, { state: "failed", attempts, error: "SMTP not configured" }).catch(() => {});
      const err = new Error("SMTP not configured");
      err.smtp = true;
      throw err;
    }
    await updateRow(client, key, {
      state: "failed",
      attempts: attempts + 1,
      at: sqlTime(nowMs),
      error: String(sendErr.message || sendErr).slice(0, 200),
    });
    return "failed";
  }
}

async function anyRow(client, doctype, filters, field) {
  const res = await client.get(`/api/resource/${encodeURIComponent(doctype)}`, {
    params: { fields: JSON.stringify(["name", field]), filters: JSON.stringify(filters), limit_page_length: 5 },
  });
  const want = filters.find((f) => f[1] === "=" && f[0] === field)?.[2];
  // Re-filter in JS: never trust a server-side filter to be exact.
  return (res.data?.data || []).some((r) => r && r[field] === want);
}

/**
 * Has this account done anything at all? Any order, trial or provisioning job
 * means it is not the "registered and never ordered" person, so it is left
 * alone. A query that errors throws: unknown activity must never become an email.
 */
async function accountHasActivity(client, acct) {
  const email = normEmail(acct.work_email);
  if (await anyRow(client, ORDER_DOCTYPE, [["web_account", "=", acct.name]], "web_account")) return true;
  if (await anyRow(client, JOB_DOCTYPE, [["web_account", "=", acct.name]], "web_account")) return true;
  if (await anyRow(client, "Test Plan Invoice", [["web_account_email", "=", email]], "web_account_email")) return true;
  if (await anyRow(client, "Test Plan Invoice", [["web_account", "=", acct.name]], "web_account")) return true;
  return false;
}

/**
 * One pass of the "registered, never ordered" reminder. Never throws.
 *
 * Who qualifies: email verified, registered between `minAgeMs` and `maxAgeMs`
 * ago, no order, trial or job, not opted out, not staff, not already emailed.
 * The upper age limit keeps a first run from emailing everyone who ever signed up.
 *
 * @returns {Promise<{checked:number, sent:number, failed:number, skipped:number, would:string[], error?:string}>}
 */
async function sweepNudges(client, opts = {}) {
  const out = { checked: 0, sent: 0, failed: 0, skipped: 0, would: [] };
  const s = resolveSettings(opts);
  if (s.error) return { ...out, error: s.error };
  const minAgeMs = opts.minAgeMs ?? 3 * DAY_MS;
  const maxAgeMs = opts.maxAgeMs ?? 14 * DAY_MS;

  let accounts, ledger, optouts;
  try {
    const res = await client.get(`/api/resource/${encodeURIComponent(WEB_ACCOUNT_DOCTYPE)}`, {
      params: {
        fields: JSON.stringify(["name", "work_email", "account_holder_name", "creation", "email_verified"]),
        filters: JSON.stringify([
          ["email_verified", "=", 1],
          ["creation", "<=", sqlTime(s.nowMs - minAgeMs)],
          ["creation", ">=", sqlTime(s.nowMs - maxAgeMs)],
        ]),
        order_by: "creation asc",
        limit_page_length: 200,
      },
    });
    accounts = res.data?.data || [];
    ledger = await loadLedger(client, "nudge");
    optouts = await loadLedger(client, "optout");
  } catch (e) {
    return { ...out, error: e.message };
  }

  for (const acct of accounts) {
    if (out.sent + out.failed + out.would.length >= s.maxPerSweep) break;
    const to = normEmail(acct.work_email);
    // Re-check every condition in JS as well as in the query.
    if (!welcome.looksLikeEmail(to) || Number(acct.email_verified) !== 1) continue;
    out.checked++;
    if (s.admins.has(to) || optouts.has(keyFor("optout", to))) { out.skipped++; continue; }

    const existing = ledger.get(keyFor("nudge", acct.name)) || null;
    const decision = ledgerDecision(existing, s.nowMs);
    if (!decision.send) { out.skipped++; continue; }

    try {
      if (await accountHasActivity(client, acct)) { out.skipped++; continue; }
      const unsubUrl = unsubscribeUrl(s.appBaseUrl, to);
      const mail = buildNudgeEmail({
        holderName: acct.account_holder_name,
        portalUrl: `${s.appBaseUrl}/portal`,
        supportEmail: s.supportEmail,
        unsubUrl,
      });
      if (s.dryRun) { out.would.push(`nudge ${acct.name}`); continue; }
      const r = await deliver(client, {
        kind: "nudge", subject: acct.name, to, webAccount: acct.name, mail, existing, decision, nowMs: s.nowMs, sendMail: opts.sendMail,
      });
      out[r]++;
    } catch (e) {
      if (e.smtp) { out.error = "SMTP is not configured; no lifecycle emails can be sent"; break; }
      out.failed++;
      console.warn(`[lifecycle-nudge] ${acct.name}: ${e.message}`);
    }
  }
  return out;
}

/**
 * One pass of the product check-in. Never throws.
 *
 * Who qualifies: an active app-tier job (Murzak POS) created between `minAgeMs`
 * and `maxAgeMs` ago, with a paid order from the app checkout, an owner address,
 * not opted out, not staff, not already asked.
 */
async function sweepCheckins(client, opts = {}) {
  const out = { checked: 0, sent: 0, failed: 0, skipped: 0, would: [] };
  const s = resolveSettings(opts);
  if (s.error) return { ...out, error: s.error };
  const minAgeMs = opts.minAgeMs ?? 7 * DAY_MS;
  const maxAgeMs = opts.maxAgeMs ?? 30 * DAY_MS;

  let jobs, ledger, optouts;
  try {
    const res = await client.get(`/api/resource/${encodeURIComponent(JOB_DOCTYPE)}`, {
      params: {
        fields: JSON.stringify(["name", "web_account", "invoice", "service_id", "status", "access", "creation"]),
        filters: JSON.stringify([
          ["status", "=", "active"],
          ["creation", "<=", sqlTime(s.nowMs - minAgeMs)],
          ["creation", ">=", sqlTime(s.nowMs - maxAgeMs)],
        ]),
        order_by: "creation asc",
        limit_page_length: 200,
      },
    });
    jobs = res.data?.data || [];
    ledger = await loadLedger(client, "checkin");
    optouts = await loadLedger(client, "optout");
  } catch (e) {
    return { ...out, error: e.message };
  }

  for (const job of jobs) {
    if (out.sent + out.failed + out.would.length >= s.maxPerSweep) break;
    const meta = getServiceMeta(String(job.service_id || ""));
    if (!meta?.app) continue;
    out.checked++;
    try {
      const found = await welcome.findAppOrder(client, job.invoice);
      if (!found) { out.skipped++; continue; }
      const { order, config } = found;

      const existing = ledger.get(keyFor("checkin", order.name)) || null;
      const decision = ledgerDecision(existing, s.nowMs);
      if (!decision.send) { out.skipped++; continue; }

      const access = welcome.parseJson(job.access, {});
      const shopUrl = welcome.safeShopUrl(access.url, APP_ADDRESS_SUFFIX[meta.app]);
      if (!shopUrl) { out.skipped++; continue; } // not a shop that actually finished

      const account = await welcome.accountRecipient(client, job.web_account);
      const to = [access.posUser, account.email].map(normEmail).find(welcome.looksLikeEmail);
      if (!to) { out.skipped++; continue; }
      if (s.admins.has(to) || optouts.has(keyFor("optout", to))) { out.skipped++; continue; }

      const ratingUrls = {};
      for (const n of [1, 2, 3, 4, 5]) ratingUrls[n] = feedbackUrl(s.appBaseUrl, order.name, n);
      const mail = buildCheckinEmail({
        holderName: account.name,
        productName: PRODUCT_NAMES[meta.app] || meta.name || "Murzak",
        shopName: config.shopName,
        supportUrl: `${s.appBaseUrl}/portal/support`,
        supportEmail: s.supportEmail,
        unsubUrl: unsubscribeUrl(s.appBaseUrl, to),
        ratingUrls,
      });
      if (s.dryRun) { out.would.push(`checkin ${order.name}`); continue; }
      const r = await deliver(client, {
        kind: "checkin", subject: order.name, to, webAccount: job.web_account, mail, existing, decision, nowMs: s.nowMs, sendMail: opts.sendMail,
      });
      out[r]++;
    } catch (e) {
      if (e.smtp) { out.error = "SMTP is not configured; no lifecycle emails can be sent"; break; }
      out.failed++;
      console.warn(`[lifecycle-checkin] ${job.name}: ${e.message}`);
    }
  }
  return out;
}

module.exports = {
  LIFECYCLE_DOCTYPE,
  MAX_ATTEMPTS,
  MAX_COMMENT_CHARS,
  SENDING_STALE_MS,
  keyFor,
  signToken,
  verifyToken,
  unsubscribeToken,
  feedbackToken,
  unsubscribeUrl,
  feedbackUrl,
  unsubscribeHeaders,
  ledgerDecision,
  buildNudgeEmail,
  buildCheckinEmail,
  recordOptOut,
  isOptedOut,
  recordFeedback,
  feedbackSummary,
  sweepNudges,
  sweepCheckins,
};
