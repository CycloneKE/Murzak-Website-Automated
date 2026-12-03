/**
 * Customer lifecycle emails (nudge, product check-in, opt-out, feedback)
 *   node test/lifecycleEmail.test.js   (or: npm test)
 *
 * These emails go to real people, so the tests pin the promises: each person is
 * emailed at most once, nobody is emailed without a way to record it, opt-outs
 * and staff are respected, a dry run sends nothing, and the unsubscribe and
 * feedback links cannot be forged or triggered by a link scanner.
 */
let passed = 0, failed = 0; const fails = [];
function ok(c, m) { if (c) { passed++; console.log("  ok:", m); } else { failed++; fails.push(m); console.error("  FAIL:", m); } }
function section(n) { console.log(`\n# ${n}`); }

process.env.SESSION_SECRET = "test-session-secret-0123456789";
delete process.env.LIFECYCLE_LINK_SECRET;

const lc = require("../services/lifecycle/lifecycleEmail");

const NOW = Date.parse("2026-12-10T10:00:00Z");
const DAY = 86400000;
const BASE = "https://app.example.test";
const SUPPORT = "support@example.test";
const POS_SUFFIX = "pos.murzaktech.tech";
const sql = (ms) => new Date(ms).toISOString().slice(0, 19).replace("T", " ");

// ---------------------------------------------------------------- Frappe double
// Rows by doctype. Honours = >= <= on list filters, name-keyed docs for the
// ledger (409 on a duplicate name, like Frappe), and 404 on a missing doc.
function makeClient(seed = {}, { missingLedger = false } = {}) {
  const db = {
    "Web Account": [], "Provisioning Job": [], "Checkout Order": [], "Test Plan Invoice": [], "Lifecycle Email": [],
    ...seed,
  };
  const calls = { post: 0, put: 0 };
  const parse = (url) => {
    const rest = decodeURIComponent(url.split("/api/resource/")[1] || "");
    const i = rest.indexOf("/");
    return i === -1 ? { dt: rest, name: null } : { dt: rest.slice(0, i), name: rest.slice(i + 1) };
  };
  const err = (status) => { const e = new Error(String(status)); e.response = { status, data: {} }; return e; };
  const match = (row, [f, op, v]) => {
    const x = row[f];
    if (op === "=") return x === v || (typeof v === "number" && Number(x) === v);
    if (op === ">=") return String(x) >= String(v);
    if (op === "<=") return String(x) <= String(v);
    if (op === "in") return v.includes(x);
    return true;
  };
  return {
    db, calls,
    get: async (url, opts) => {
      const { dt, name } = parse(url);
      if (!db[dt]) throw err(404);
      if (dt === "Lifecycle Email" && missingLedger) throw err(404);
      if (name) {
        const row = db[dt].find((r) => r.name === name);
        if (!row) throw err(404);
        return { data: { data: row } };
      }
      const filters = JSON.parse(opts?.params?.filters || "[]");
      return { data: { data: db[dt].filter((r) => filters.every((f) => match(r, f))) } };
    },
    post: async (url, body) => {
      const { dt } = parse(url);
      calls.post++;
      if (dt === "Lifecycle Email" && missingLedger) throw err(404);
      const name = dt === "Lifecycle Email" ? body.key : `${dt}-${db[dt].length + 1}`;
      if (db[dt].some((r) => r.name === name)) throw err(409);
      const row = { ...body, name };
      db[dt].push(row);
      return { data: { data: row } };
    },
    put: async (url, body) => {
      const { dt, name } = parse(url);
      calls.put++;
      const row = db[dt].find((r) => r.name === name);
      if (!row) throw err(404);
      Object.assign(row, body);
      return { data: { data: row } };
    },
  };
}

const acct = (o = {}) => ({ name: "WA-1", work_email: "newbie@example.com", account_holder_name: "Wanjiku Kamau", email_verified: 1, creation: sql(NOW - 5 * DAY), ...o });
const recorder = () => { const sent = []; return { sent, sendMail: async (m) => { sent.push(m); } }; };
const nudgeOpts = (r, o = {}) => ({ sendMail: r.sendMail, nowMs: NOW, appBaseUrl: BASE, supportEmail: SUPPORT, smtpConfigured: () => true, adminEmails: "boss@example.com", ...o });

// Check-in fixtures (a live Murzak POS shop built 10 days ago)
const posAccess = (o = {}) => JSON.stringify({ url: `https://duka.${POS_SUFFIX}`, product: "pos", posUser: "owner@example.com", ...o });
const posJob = (o = {}) => ({ name: "PRV-1", web_account: "WA-9", invoice: "INV-1", service_id: "biz-pos-duka", status: "active", access: posAccess(), creation: sql(NOW - 10 * DAY), ...o });
const paidOrder = (o = {}) => ({ name: "CHK-1", status: "Paid", invoice_doc_name: "INV-1", service_id: "biz-pos-duka", web_account: "WA-9", config_json: JSON.stringify({ app: "pos", slug: "duka", shopName: "Mama Mueni Duka" }), ...o });
const owner = { name: "WA-9", work_email: "holder@example.com", account_holder_name: "Mueni Kioko" };

(async () => {
  // ------------------------------------------------------------------ links
  section("signed links");
  {
    const t = lc.unsubscribeToken("A@Example.com");
    ok(t.length === 40 && t === lc.unsubscribeToken("a@example.com"), "token is 40 chars and ignores email case");
    ok(lc.verifyToken("unsub", "a@example.com", t), "a valid token verifies");
    ok(!lc.verifyToken("unsub", "b@example.com", t), "a token for one address does not verify for another");
    ok(!lc.verifyToken("fb", "a@example.com", t), "an unsubscribe token cannot be used as a feedback token");
    ok(!lc.verifyToken("unsub", "a@example.com", t.slice(0, 39) + (t.endsWith("0") ? "1" : "0")), "a tampered token fails");
    ok(!lc.verifyToken("unsub", "a@example.com", ""), "an empty token fails");
    const saved = process.env.SESSION_SECRET;
    delete process.env.SESSION_SECRET;
    ok(lc.unsubscribeToken("a@example.com") === "", "no secret means no token");
    ok(!lc.verifyToken("unsub", "a@example.com", t), "no secret means nothing verifies");
    process.env.SESSION_SECRET = saved;
    ok(lc.keyFor("nudge", "WA-1") === lc.keyFor("nudge", "wa-1"), "ledger key ignores case");
    ok(lc.keyFor("nudge", "WA-1") !== lc.keyFor("checkin", "WA-1"), "kinds never share a key");
    const h = lc.unsubscribeHeaders("https://x/u", "s@x.com");
    ok(/^<https:\/\/x\/u>, <mailto:s@x\.com/.test(h["List-Unsubscribe"]) && h["List-Unsubscribe-Post"] === "List-Unsubscribe=One-Click", "List-Unsubscribe headers are one-click");
  }

  // --------------------------------------------------------------- templates
  section("email content");
  {
    const m = lc.buildNudgeEmail({ holderName: "Wanjiku <b>", portalUrl: `${BASE}/portal`, supportEmail: SUPPORT, unsubUrl: `${BASE}/u?x=1&y=2` });
    ok(m.subject === "Need a hand getting started with Murzak?", "nudge subject");
    ok(m.text.includes("Hello Wanjiku <b>,") && m.html.includes("Hello Wanjiku &lt;b&gt;,"), "name is escaped in HTML, plain in text");
    ok(m.text.includes(`${BASE}/portal`) && m.html.includes(`${BASE}/portal`), "portal link present");
    ok(m.text.includes(`${BASE}/u?x=1&y=2`) && m.html.includes("x=1&amp;y=2"), "unsubscribe link in both parts");
    ok(m.replyTo === SUPPORT && m.headers["List-Unsubscribe"], "replies go to support, unsubscribe headers set");
    ok(/what were you hoping to find/i.test(m.html), "the nudge asks the learning question");
    ok(!/free|discount|% off|guarantee/i.test(m.text), "no pricing or promise claims in the nudge");

    const ratingUrls = Object.fromEntries([1, 2, 3, 4, 5].map((n) => [n, `${BASE}/r?o=CHK-1&r=${n}`]));
    const c = lc.buildCheckinEmail({ holderName: "Mueni", productName: "Murzak POS", shopName: 'Duka "Mama"\r\nBcc: x@y.com', supportUrl: `${BASE}/portal/support`, supportEmail: SUPPORT, unsubUrl: `${BASE}/u`, ratingUrls });
    ok(c.subject === "How is Murzak POS working for you?" && !/[\r\n]/.test(c.subject), "check-in subject is one clean line");
    ok([1, 2, 3, 4, 5].every((n) => c.text.includes(ratingUrls[n]) && c.html.includes(ratingUrls[n].replace(/&/g, "&amp;"))), "all five rating links in both parts (HTML escapes the &)");
    ok(/What is missing/i.test(c.text) && /slows you down/i.test(c.text), "check-in asks what works, what slows them, what is missing");
    ok(!c.html.includes('"Mama"\r\n'), "shop name cannot break out of the page");
  }

  // ---------------------------------------------------------------- decisions
  section("ledgerDecision");
  {
    ok(lc.ledgerDecision(null, NOW).send === true, "no row: send");
    ok(lc.ledgerDecision({ state: "sent" }, NOW).send === false, "sent: never again");
    ok(lc.ledgerDecision({ state: "optout" }, NOW).send === false, "optout: never");
    ok(lc.ledgerDecision({ state: "sending", at: sql(NOW - 60000) }, NOW).send === false, "fresh claim: another sweep is on it");
    ok(lc.ledgerDecision({ state: "sending", at: sql(NOW - 20 * 60000) }, NOW).send === true, "stale claim: retry");
    ok(lc.ledgerDecision({ state: "failed", attempts: 1 }, NOW).send === true, "failed once: retry");
    ok(lc.ledgerDecision({ state: "failed", attempts: lc.MAX_ATTEMPTS }, NOW).send === false, "failed too often: give up");
  }

  // ------------------------------------------------------------------- nudge
  section("sweepNudges: who is emailed");
  {
    const c = makeClient({ "Web Account": [acct()] });
    const r = recorder();
    const out = await lc.sweepNudges(c, nudgeOpts(r));
    ok(out.sent === 1 && r.sent.length === 1, "an eligible account gets one email");
    ok(r.sent[0].to === "newbie@example.com", "sent to the account's address");
    ok(r.sent[0].headers["List-Unsubscribe"].includes("/api/lifecycle/unsubscribe?e=newbie%40example.com&t="), "carries a signed unsubscribe link");
    const row = c.db["Lifecycle Email"][0];
    ok(row.state === "sent" && row.kind === "nudge" && row.web_account === "WA-1", "ledger records it as sent");

    const out2 = await lc.sweepNudges(c, nudgeOpts(r));
    ok(out2.sent === 0 && r.sent.length === 1, "a second sweep sends nothing: once only");
  }
  {
    const r = recorder();
    const cases = [
      ["not verified", { "Web Account": [acct({ email_verified: 0 })] }],
      ["registered too recently", { "Web Account": [acct({ creation: sql(NOW - 1 * DAY) })] }],
      ["registered too long ago", { "Web Account": [acct({ creation: sql(NOW - 60 * DAY) })] }],
      ["has a checkout order", { "Web Account": [acct()], "Checkout Order": [{ name: "CHK-5", web_account: "WA-1" }] }],
      ["has a provisioning job", { "Web Account": [acct()], "Provisioning Job": [{ name: "PRV-5", web_account: "WA-1" }] }],
      ["started a trial (by email)", { "Web Account": [acct()], "Test Plan Invoice": [{ name: "T-1", web_account_email: "newbie@example.com" }] }],
      ["started a trial (by account)", { "Web Account": [acct()], "Test Plan Invoice": [{ name: "T-2", web_account: "WA-1" }] }],
      ["opted out", { "Web Account": [acct()], "Lifecycle Email": [{ name: lc.keyFor("optout", "newbie@example.com"), key: lc.keyFor("optout", "newbie@example.com"), kind: "optout", state: "optout" }] }],
      ["is staff", { "Web Account": [acct({ work_email: "boss@example.com" })] }],
      ["bad address", { "Web Account": [acct({ work_email: "not-an-email" })] }],
    ];
    for (const [label, seed] of cases) {
      const before = r.sent.length;
      const out = await lc.sweepNudges(makeClient(seed), nudgeOpts(r));
      ok(r.sent.length === before && out.sent === 0, `not emailed: ${label}`);
    }
  }
  {
    const r = recorder();
    const c = makeClient({ "Web Account": [acct()] });
    const out = await lc.sweepNudges(c, nudgeOpts(r, { dryRun: true, smtpConfigured: () => false }));
    ok(out.would.length === 1 && out.would[0] === "nudge WA-1", "dry run reports who would be emailed");
    ok(r.sent.length === 0 && c.db["Lifecycle Email"].length === 0 && c.calls.post === 0, "dry run sends nothing and records nothing");
  }

  section("sweepNudges: refuses to run unsafely");
  {
    const r = recorder();
    const c = makeClient({ "Web Account": [acct()] });
    let out = await lc.sweepNudges(c, nudgeOpts(r, { appBaseUrl: "" }));
    ok(out.error && /APP_BASE_URL/.test(out.error) && r.sent.length === 0, "no APP_BASE_URL: nothing sent");
    out = await lc.sweepNudges(c, nudgeOpts(r, { smtpConfigured: () => false }));
    ok(out.error && /SMTP/.test(out.error) && r.sent.length === 0, "no SMTP: nothing sent");
    const saved = process.env.SESSION_SECRET; delete process.env.SESSION_SECRET;
    out = await lc.sweepNudges(c, nudgeOpts(r));
    process.env.SESSION_SECRET = saved;
    ok(out.error && /SESSION_SECRET/.test(out.error) && r.sent.length === 0, "no link secret: nothing sent (no unsubscribe link possible)");
    const missing = makeClient({ "Web Account": [acct()] }, { missingLedger: true });
    out = await lc.sweepNudges(missing, nudgeOpts(r));
    ok(out.error && r.sent.length === 0, "ledger doctype missing: nothing sent");
    const down = { get: async () => { throw new Error("frappe down"); } };
    out = await lc.sweepNudges(down, nudgeOpts(r));
    ok(out.error === "frappe down" && r.sent.length === 0, "Frappe down: reported, not thrown");
    const actFail = makeClient({ "Web Account": [acct()] });
    const origGet = actFail.get;
    actFail.get = async (u, o) => { if (decodeURIComponent(u).includes("/Test Plan Invoice")) throw new Error("boom"); return origGet(u, o); };
    out = await lc.sweepNudges(actFail, nudgeOpts(r));
    ok(out.sent === 0 && out.failed === 1 && r.sent.length === 0, "cannot tell if the account is active: not emailed");
  }

  section("sweepNudges: failures and races");
  {
    const c = makeClient({ "Web Account": [acct()] });
    let calls = 0;
    const flaky = async () => { calls++; throw new Error("mailbox full"); };
    for (let i = 0; i < 5; i++) await lc.sweepNudges(c, nudgeOpts({ sendMail: flaky }));
    const row = c.db["Lifecycle Email"][0];
    ok(calls === lc.MAX_ATTEMPTS && row.state === "failed" && row.attempts === lc.MAX_ATTEMPTS, `gives up after ${lc.MAX_ATTEMPTS} failed attempts`);
    ok(/mailbox full/.test(row.error), "the error is recorded");
  }
  {
    const c = makeClient({ "Web Account": [acct()] });
    const smtp = async () => { throw new Error("SMTP env vars missing: SMTP_HOST/SMTP_USER/SMTP_PASS"); };
    const out = await lc.sweepNudges(c, nudgeOpts({ sendMail: smtp }));
    ok(out.error && /SMTP/.test(out.error) && out.failed === 0, "SMTP gone mid-run is a platform problem, reported once");
    ok(Number(c.db["Lifecycle Email"][0].attempts || 0) === 0, "and it does not use up the person's attempts");
  }
  {
    // Two sweeps start together: both see no row, only one create wins.
    const c = makeClient({ "Web Account": [acct()] });
    const r1 = recorder(), r2 = recorder();
    await Promise.all([lc.sweepNudges(c, nudgeOpts(r1)), lc.sweepNudges(c, nudgeOpts(r2))]);
    ok(r1.sent.length + r2.sent.length === 1, "two overlapping sweeps send exactly one email");
  }
  {
    const accounts = Array.from({ length: 25 }, (_, i) => acct({ name: `WA-${i + 1}`, work_email: `p${i}@example.com` }));
    const r = recorder();
    const out = await lc.sweepNudges(makeClient({ "Web Account": accounts }), nudgeOpts(r));
    ok(out.sent === 10 && r.sent.length === 10, "a sweep sends at most 10, so a first run cannot flood");
  }

  // ----------------------------------------------------------------- check-in
  section("sweepCheckins");
  {
    const seed = () => ({ "Provisioning Job": [posJob()], "Checkout Order": [paidOrder()], "Web Account": [owner] });
    const c = makeClient(seed());
    const r = recorder();
    const out = await lc.sweepCheckins(c, nudgeOpts(r));
    ok(out.sent === 1 && r.sent.length === 1, "a live shop 10 days old gets one check-in");
    ok(r.sent[0].to === "owner@example.com", "sent to the shop owner's sign-in address");
    ok(r.sent[0].subject === "How is Murzak POS working for you?", "product name in the subject");
    ok(r.sent[0].text.includes("Mama Mueni Duka") && r.sent[0].text.includes("/api/lifecycle/feedback?o=CHK-1&r=5&t="), "shop name and a signed rating link");
    ok(!/password/i.test(r.sent[0].text), "no password talk in the check-in");
    ok((await lc.sweepCheckins(c, nudgeOpts(r))).sent === 0 && r.sent.length === 1, "never asked twice");

    const cases = [
      ["too new (3 days)", { ...seed(), "Provisioning Job": [posJob({ creation: sql(NOW - 3 * DAY) })] }],
      ["too old (90 days)", { ...seed(), "Provisioning Job": [posJob({ creation: sql(NOW - 90 * DAY) })] }],
      ["job not active", { ...seed(), "Provisioning Job": [posJob({ status: "failed" })] }],
      ["not an app tier", { ...seed(), "Provisioning Job": [posJob({ service_id: "no-such-service" })] }],
      ["order not paid", { ...seed(), "Checkout Order": [paidOrder({ status: "Draft" })] }],
      ["no finished shop address", { ...seed(), "Provisioning Job": [posJob({ access: "{}" })] }],
      ["owner opted out", { ...seed(), "Lifecycle Email": [{ name: lc.keyFor("optout", "owner@example.com"), key: lc.keyFor("optout", "owner@example.com"), kind: "optout", state: "optout" }] }],
      ["owner is staff", { ...seed(), "Provisioning Job": [posJob({ access: posAccess({ posUser: "boss@example.com" }) })], "Web Account": [{ ...owner, work_email: "boss@example.com" }] }],
    ];
    for (const [label, s] of cases) {
      const rr = recorder();
      const o = await lc.sweepCheckins(makeClient(s), nudgeOpts(rr));
      ok(rr.sent.length === 0 && o.sent === 0, `not asked: ${label}`);
    }
    const rr = recorder();
    const dry = await lc.sweepCheckins(makeClient(seed()), nudgeOpts(rr, { dryRun: true }));
    ok(dry.would[0] === "checkin CHK-1" && rr.sent.length === 0, "dry run sends nothing");
  }

  // ------------------------------------------------- opt-out and feedback data
  section("opt-out and feedback storage");
  {
    const c = makeClient();
    ok(await lc.recordOptOut(c, " Person@Example.com "), "opt-out is recorded");
    ok(await lc.isOptedOut(c, "person@example.com"), "and found, whatever the case");
    ok(await lc.recordOptOut(c, "person@example.com"), "opting out twice is fine");
    ok(c.db["Lifecycle Email"].length === 1, "still one row");
    ok(!(await lc.isOptedOut(c, "other@example.com")), "other addresses are unaffected");

    const sentRow = { name: lc.keyFor("checkin", "CHK-1"), key: lc.keyFor("checkin", "CHK-1"), kind: "checkin", state: "sent", ref: "CHK-1" };
    const c2 = makeClient({ "Lifecycle Email": [sentRow] });
    ok((await lc.recordFeedback(c2, "CHK-1", 4, "  Works well  ", NOW)).ok, "a rating on a sent check-in is saved");
    ok(sentRow.rating === 4 && sentRow.comment === "Works well" && sentRow.responded_at, "rating, trimmed comment and time stored");
    ok(!(await lc.recordFeedback(c2, "CHK-1", 9, "")).ok && !(await lc.recordFeedback(c2, "CHK-1", 0, "")).ok, "ratings outside 1 to 5 are refused");
    ok(!(await lc.recordFeedback(c2, "CHK-404", 5, "")).ok, "no answer is stored for a check-in we never sent");
    await lc.recordFeedback(c2, "CHK-1", 5, "x".repeat(5000));
    ok(sentRow.comment.length === lc.MAX_COMMENT_CHARS, "long comments are capped");

    const sum = await lc.feedbackSummary(c2);
    ok(sum.checkinsSent === 1 && sum.ratings === 1 && sum.averageRating === 5 && sum.histogram[5] === 1, "summary counts and averages");
  }

  // -------------------------------------------------------------------- routes
  section("routes over HTTP");
  {
    const express = require("express");
    const makeRouter = require("../routes/lifecycleRoutes");
    const c = makeClient({ "Lifecycle Email": [{ name: lc.keyFor("checkin", "CHK-1"), key: lc.keyFor("checkin", "CHK-1"), kind: "checkin", state: "sent", ref: "CHK-1" }] });
    let adminOk = true;
    const app = express();
    app.use(express.urlencoded({ extended: true }));
    app.use(makeRouter({
      frappeClient: () => c,
      requireAuth: (req, res, next) => next(),
      requireAdmin: (req, res, next) => (adminOk ? next() : res.status(403).json({ error: "no" })),
    }));
    const server = await new Promise((resolve) => { const s = app.listen(0, () => resolve(s)); });
    const url = (p) => `http://127.0.0.1:${server.address().port}${p}`;
    const form = (o) => ({ method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: new URLSearchParams(o).toString() });
    try {
      const e = "reader@example.com", t = lc.unsubscribeToken(e);

      let res = await fetch(url(`/api/lifecycle/unsubscribe?e=${encodeURIComponent(e)}&t=${t}`));
      let body = await res.text();
      ok(res.status === 200 && body.includes("Yes, unsubscribe me"), "GET shows a confirm button");
      ok(!(await lc.isOptedOut(c, e)), "GET alone does not unsubscribe (link scanners are harmless)");

      res = await fetch(url(`/api/lifecycle/unsubscribe?e=${encodeURIComponent(e)}&t=${"0".repeat(40)}`));
      ok(res.status === 400, "a forged token is refused");
      res = await fetch(url(`/api/lifecycle/unsubscribe?e=other%40example.com&t=${t}`));
      ok(res.status === 400, "a token cannot be reused for another address");

      res = await fetch(url("/api/lifecycle/unsubscribe"), form({ e, t }));
      body = await res.text();
      ok(res.status === 200 && /unsubscribed/i.test(body) && await lc.isOptedOut(c, e), "POST unsubscribes");

      const e2 = "oneclick@example.com";
      res = await fetch(url(`/api/lifecycle/unsubscribe?e=${encodeURIComponent(e2)}&t=${lc.unsubscribeToken(e2)}`), form({ "List-Unsubscribe": "One-Click" }));
      ok(res.status === 200 && await lc.isOptedOut(c, e2), "the mail client's one-click POST (token in the URL) unsubscribes");

      const evil = `"><script>alert(1)</script>@x.com`;
      res = await fetch(url(`/api/lifecycle/unsubscribe?e=${encodeURIComponent(evil)}&t=${lc.unsubscribeToken(evil)}`));
      body = await res.text();
      ok(!body.includes("<script>alert(1)"), "values echoed into the page are escaped");

      const ft = lc.feedbackToken("CHK-1");
      res = await fetch(url(`/api/lifecycle/feedback?o=CHK-1&r=4&t=${ft}`));
      body = await res.text();
      ok(res.status === 200 && body.includes("4 out of 5") && body.includes("<textarea"), "GET shows the chosen rating and a comment box");
      ok(c.db["Lifecycle Email"].find((r) => r.name === lc.keyFor("checkin", "CHK-1")).rating === undefined, "GET alone stores no rating");
      res = await fetch(url("/api/lifecycle/feedback"), form({ o: "CHK-1", r: "4", t: ft, comment: "Good, but reports are slow" }));
      const row = c.db["Lifecycle Email"].find((r) => r.name === lc.keyFor("checkin", "CHK-1"));
      ok(res.status === 200 && row.rating === 4 && row.comment === "Good, but reports are slow", "POST stores rating and comment");
      res = await fetch(url("/api/lifecycle/feedback"), form({ o: "CHK-1", r: "4", t: "f".repeat(40), comment: "x" }));
      ok(res.status === 400, "forged feedback token refused");
      res = await fetch(url("/api/lifecycle/feedback"), form({ o: "CHK-2", r: "4", t: lc.feedbackToken("CHK-2") }));
      ok(res.status === 400, "feedback for a check-in we never sent is refused");
      res = await fetch(url(`/api/lifecycle/feedback?o=CHK-1&r=7&t=${ft}`));
      ok(res.status === 400, "out of range rating in the link is refused");

      res = await fetch(url("/api/admin/lifecycle/feedback"));
      let json = await res.json();
      ok(res.status === 200 && json.data.ratings === 1 && json.data.averageRating === 4, "admin summary returns the ratings");
      adminOk = false;
      res = await fetch(url("/api/admin/lifecycle/feedback"));
      ok(res.status === 403, "admin summary is staff only");
    } finally {
      server.close();
    }
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) { console.error(fails.join("\n")); process.exit(1); }
})().catch((e) => { console.error(e); process.exit(1); });
