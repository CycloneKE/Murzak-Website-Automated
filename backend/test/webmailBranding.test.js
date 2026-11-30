/**
 * Webmail (Bulwark) branding queue: buildBranding, loadActiveClients and the
 * locked, merged single-restart enqueueDomain. Everything external is injected.
 *   node test/webmailBranding.test.js   (or: npm test)
 */
let passed = 0;
let failed = 0;
const fails = [];
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok:", msg); }
  else { failed++; fails.push(msg); console.error("  FAIL:", msg); }
}
function section(name) { console.log(`\n# ${name}`); }

// Deterministic: the queue must not depend on a real BULWARK_* config.
delete process.env.BULWARK_SERVICE_UUID;
delete process.env.BULWARK_APP_UUID;
delete process.env.BULWARK_MERGE_MS;
delete process.env.BULWARK_KEEP_ADDRESSES;
delete process.env.WEBMAIL_TARGET;

const { isDeepStrictEqual: same } = require("util");
const mod = require("../services/email/webmailBranding");
const { buildBranding, loadActiveClients, enqueueDomain, mergeWindowMs } = mod;
const { ORDER_DOCTYPE } = require("../services/checkout/orderStore");

const SERVICE = "svc-bulwark-uuid";
const BRANDING_KEY = "DOMAIN_BRANDING";

/** Fake clock + sleep: sleeping advances the clock, so no real waiting. */
function fakeTime() {
  let now = 1_000_000;
  const sleeps = [];
  return {
    clock: () => now,
    sleep: async (ms) => { sleeps.push(ms); now += ms; },
    sleeps,
  };
}

/** Fake Coolify: an in-memory env list plus call recorders. */
function fakeCoolify(initialEnvs = [], { restartFailures = 0 } = {}) {
  const state = {
    envs: initialEnvs.map((e, i) => ({ uuid: `env-${i}`, ...e })),
    payloads: [],
    created: [],
    updated: [],
    restarts: 0,
    restartAttempts: 0,
    restartFailures,
    addressWrites: [],
  };
  return {
    state,
    coolify: {
      async listEnvs(uuid) {
        if (uuid !== SERVICE) throw new Error("wrong uuid");
        return state.envs.map((e) => ({ ...e }));
      },
      async createEnv(uuid, { key, value }) {
        state.created.push(key);
        state.envs.push({ uuid: `env-${state.envs.length}`, key, value });
      },
      async updateEnv(uuid, payload) {
        const { key, value } = payload;
        state.payloads.push(payload);
        state.updated.push(key);
        const row = state.envs.find((e) => e.key === key);
        row.value = value;
      },
      async restart(uuid) {
        state.restartAttempts++;
        if (state.restartFailures > 0) {
          state.restartFailures--;
          throw new Error("restart boom");
        }
        state.restarts++;
        return { ok: true };
      },
    },
    setBulwarkAddresses: async (uuid, addresses) => { state.addressWrites.push(addresses); },
  };
}

/** Fake fetch: first `failures` calls throw (cert not ready), then 200. */
function fakeFetch({ failures = 0, always = false } = {}) {
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    if (always || calls.length <= failures) throw new Error("TLS handshake failed");
    return { status: 200 };
  };
  return { fetch, calls };
}

/** Fake Frappe client for the Checkout Order doctype. */
function fakeFrappe(rows) {
  const calls = [];
  return {
    calls,
    async get(path, opts) {
      calls.push({ path, opts });
      if (path !== `/api/resource/${ORDER_DOCTYPE}`) throw new Error("unexpected path " + path);
      return { data: { data: rows } };
    },
  };
}

function order(name, mailSetup, extra = {}) {
  return { name, status: "Paid", config_json: JSON.stringify({ mailSetup, ...extra }) };
}

/** Builds deps for enqueueDomain; `activeClients` is what loadActiveClients returns. */
function makeDeps({ envs = [], activeClients = [], fetchOpts, extra = {}, restartFailures = 0 } = {}) {
  const t = fakeTime();
  const cool = fakeCoolify(envs, { restartFailures });
  const f = fakeFetch(fetchOpts);
  const deps = {
    coolify: cool.coolify,
    setBulwarkAddresses: cool.setBulwarkAddresses,
    loadActiveClients: async () => activeClients.map((c) => ({ ...c })),
    fetch: f.fetch,
    clock: t.clock,
    sleep: t.sleep,
    serviceUuid: SERVICE,
    mergeMs: 20000,
    pollIntervalMs: 15000,
    ...extra,
  };
  return { deps, cool, fetchCalls: f.calls, sleeps: t.sleeps };
}

/** A DOMAIN_BRANDING entry in the shape Bulwark reads (lib/admin/domain-branding.ts). */
const entryFor = (c) => ({ host: `webmail.${c.domain}`, appName: c.title, loginCompanyName: c.title, loginWebsiteUrl: `https://${c.domain}` });
const storedBranding = (clients) => JSON.stringify(clients.map(entryFor));
const brandingOf = (cool) => JSON.parse(cool.state.envs.find((e) => e.key === BRANDING_KEY).value);
const hostsOf = (cool) => brandingOf(cool).map((e) => e.host);
const addressesOf = (cool) => (cool.state.addressWrites[0] || "").split(",");
// The entry found on the live server on 2026-11-30: added by hand, not a customer order.
const HAND = { host: "test.cloud.murzaktech.tech", appName: "Test Client Mail", loginCompanyName: "Test Client Ltd", loginWebsiteUrl: "https://murzaktech.tech" };
const run = async (rec, deps) => { try { return { res: await enqueueDomain(null, rec, deps) }; } catch (err) { return { err }; } };

(async () => {
  section("buildBranding: addresses and branding for two clients");
  {
    const b = buildBranding([
      { domain: "beta.co.ke", title: "Beta Ltd", logoUrl: "https://beta.co.ke/logo.png" },
      { domain: "alpha.co.ke", title: "Alpha Ltd" },
    ]);
    ok(b.addresses === "webmail.alpha.co.ke,webmail.beta.co.ke", "addresses are webmail.<domain>, sorted by domain");
    const parsed = JSON.parse(b.brandingJson);
    ok(Array.isArray(parsed) && parsed.length === 2, "brandingJson holds both clients");
    const logo = "https://beta.co.ke/logo.png";
    ok(same(parsed.find((c) => c.host === "webmail.beta.co.ke"), {
      ...entryFor({ domain: "beta.co.ke", title: "Beta Ltd" }),
      appLogoLightUrl: logo, appLogoDarkUrl: logo, loginLogoLightUrl: logo, loginLogoDarkUrl: logo,
    }), "an entry carries the keys Bulwark reads: host, names, website and the four logos");
    ok(same(parsed.find((c) => c.host === "webmail.alpha.co.ke"), entryFor({ domain: "alpha.co.ke", title: "Alpha Ltd" })), "no logo: no logo keys at all");
  }

  section("buildBranding: stable regardless of input order, deduped");
  {
    const a = buildBranding([{ domain: "a.co.ke", title: "A" }, { domain: "b.co.ke", title: "B" }]);
    const r = buildBranding([{ domain: "b.co.ke", title: "B" }, { domain: "a.co.ke", title: "A" }]);
    ok(a.addresses === r.addresses && a.brandingJson === r.brandingJson, "reversed input gives identical output");
    const d = buildBranding([{ domain: "a.co.ke", title: "A" }, { domain: "A.co.ke", title: "A again" }]);
    ok(d.addresses === "webmail.a.co.ke", "same domain (case-insensitive) appears once");
    ok(JSON.parse(d.brandingJson).length === 1, "branding has one entry per domain");
  }

  section("buildBranding: empty list");
  {
    const e = buildBranding([]);
    ok(e.addresses === "" && e.brandingJson === "[]", "no clients gives empty addresses and []");
  }

  section("mergeWindowMs defaults to 20 seconds");
  ok(mergeWindowMs() === 20000, "BULWARK_MERGE_MS unset gives 20000");

  section("loadActiveClients: only provisioned, live and active mail setups");
  {
    const frappe = fakeFrappe([
      order("O-1", { state: "provisioned", domain: "one.co.ke", businessName: "One" }),
      order("O-2", { state: "live", domain: "two.co.ke", businessName: "Two", logoUrl: "https://two.co.ke/l.png" }),
      order("O-3", { state: "active", domain: "three.co.ke", businessName: "Three" }),
      order("O-4", { state: "paid", domain: "four.co.ke", businessName: "Four" }),
      order("O-5", { state: "awaiting_payment", domain: "five.co.ke", businessName: "Five" }),
      { name: "O-6", status: "Paid", config_json: "{not json" },
      { name: "O-7", status: "Paid", config_json: JSON.stringify({ noMailSetup: true }) },
    ]);
    const active = await loadActiveClients(frappe);
    const domains = active.map((c) => c.domain).sort();
    ok(JSON.stringify(domains) === JSON.stringify(["one.co.ke", "three.co.ke", "two.co.ke"]), "returns provisioned, live and active only");
    const two = active.find((c) => c.domain === "two.co.ke");
    ok(two && two.title === "Two" && two.logoUrl === "https://two.co.ke/l.png", "carries title and logoUrl");
    const one = active.find((c) => c.domain === "one.co.ke");
    ok(one && one.logoUrl === undefined, "no logoUrl stays absent");
    ok(frappe.calls[0]?.path === `/api/resource/${ORDER_DOCTYPE}`, "reads the Checkout Order doctype");
  }

  section("enqueueDomain: concurrent A and B make exactly one restart");
  {
    const pre = { domain: "pre.co.ke", title: "Pre" };
    const { deps, cool } = makeDeps({
      envs: [{ key: BRANDING_KEY, value: storedBranding([pre]) }],
      activeClients: [pre],
    });
    const [ra, rb] = await Promise.all([
      enqueueDomain(null, { domain: "a.co.ke", title: "A" }, deps),
      enqueueDomain(null, { domain: "b.co.ke", title: "B" }, deps),
    ]);
    ok(cool.state.restarts === 1, "one restart for two concurrent orders");
    ok(ra.restarted === true && rb.restarted === true, "both callers report restarted");
    const written = cool.state.envs.find((e) => e.key === BRANDING_KEY).value;
    ok(written.includes("a.co.ke") && written.includes("b.co.ke") && written.includes("pre.co.ke"), "written branding has A, B and the pre-existing client");
    const addr = cool.state.addressWrites;
    ok(addr.length === 1 && addr[0].includes("webmail.a.co.ke") && addr[0].includes("webmail.b.co.ke") && addr[0].includes("webmail.pre.co.ke"), "address list written once, complete");
  }

  section("enqueueDomain: the shared webmail address is never dropped from the list");
  {
    // The list sent to Coolify REPLACES the service's addresses. Every customer's
    // webmail.<domain> CNAME points at the shared address, so losing it breaks all of them.
    const { deps, cool } = makeDeps({ envs: [], activeClients: [] });
    await enqueueDomain(null, { domain: "first.co.ke", title: "First" }, deps);
    const list = (cool.state.addressWrites[0] || "").split(",");
    ok(list.includes("webmail.cloud.murzaktech.tech"), "default WEBMAIL_TARGET is kept on the first order");
    ok(list.includes("webmail.first.co.ke"), "the customer's address is added");
  }

  section("enqueueDomain: WEBMAIL_TARGET and BULWARK_KEEP_ADDRESSES are kept, invalid entries ignored");
  {
    process.env.WEBMAIL_TARGET = "Webmail.Example.net";
    process.env.BULWARK_KEEP_ADDRESSES = " test.cloud.murzaktech.tech , https://bad/,webmail.example.net,";
    try {
      const { deps, cool } = makeDeps({ envs: [], activeClients: [] });
      await enqueueDomain(null, { domain: "second.co.ke", title: "Second" }, deps);
      const list = (cool.state.addressWrites[0] || "").split(",");
      ok(list.includes("webmail.example.net"), "custom WEBMAIL_TARGET is kept (lowercased)");
      ok(list.includes("test.cloud.murzaktech.tech"), "extra kept address is kept");
      ok(list.filter((a) => a === "webmail.example.net").length === 1, "no duplicates");
      ok(!list.some((a) => a.includes("/") || a === ""), "invalid and empty entries are dropped");
      ok(!list.includes("webmail.cloud.murzaktech.tech"), "default is replaced, not added, when WEBMAIL_TARGET is set");
    } finally {
      delete process.env.WEBMAIL_TARGET;
      delete process.env.BULWARK_KEEP_ADDRESSES;
    }
  }

  section("enqueueDomain: an entry added by hand is kept exactly, with its address");
  {
    const { deps, cool } = makeDeps({ envs: [{ key: BRANDING_KEY, value: JSON.stringify([HAND]) }], activeClients: [] });
    const { err } = await run({ domain: "new.co.ke", title: "New" }, deps);
    ok(!err, "the first order is not blocked by the existing entry");
    const list = brandingOf(cool);
    ok(list.length === 2 && same(list[0], HAND), "the existing entry is first and unchanged");
    ok(same(list[1], entryFor({ domain: "new.co.ke", title: "New" })), "the new client is appended");
    const addr = addressesOf(cool);
    ok(["test.cloud.murzaktech.tech", "webmail.cloud.murzaktech.tech", "webmail.new.co.ke"].every((a) => addr.includes(a)), "its address stays on the service without BULWARK_KEEP_ADDRESSES");
  }

  section("enqueueDomain: stored clients missing from loadActiveClients are kept");
  {
    const stored = [{ domain: "a.co.ke", title: "A" }, { domain: "b.co.ke", title: "B" }, { domain: "c.co.ke", title: "C" }];
    const { deps, cool } = makeDeps({
      envs: [{ key: BRANDING_KEY, value: storedBranding(stored) }],
      activeClients: [{ domain: "a.co.ke", title: "A" }],
    });
    const results = await Promise.all([run({ domain: "d.co.ke", title: "D" }, deps), run({ domain: "e.co.ke", title: "E" }, deps)]);
    ok(results.every((r) => !r.err) && cool.state.restarts === 1, "both new orders go through in one restart");
    const want = ["a", "b", "c", "d", "e"].map((x) => `webmail.${x}.co.ke`);
    ok(!results[0].err && same(hostsOf(cool), want), "all five entries are written");
    ok(want.every((a) => addressesOf(cool).includes(a)), "all five addresses are written");
  }

  section("enqueueDomain: a client's own entry is updated in place and keeps hand-added keys");
  {
    const stored = [{ host: "Webmail.A.co.ke.", appName: "Old name", helpUrl: "https://help.a.co.ke", palette: { light: { primary: "#000000" } } }];
    const { deps, cool } = makeDeps({ envs: [{ key: BRANDING_KEY, value: JSON.stringify(stored) }], activeClients: [] });
    const { err } = await run({ domain: "a.co.ke", title: "New name" }, deps);
    const list = err ? [] : brandingOf(cool);
    ok(list.length === 1, "hosts are matched as Bulwark matches them (case, trailing dot): no duplicate");
    ok(list[0]?.host === "webmail.a.co.ke" && list[0]?.appName === "New name", "our fields are updated");
    ok(list[0]?.helpUrl === "https://help.a.co.ke" && same(list[0]?.palette, stored[0].palette), "hand-added keys survive");
    ok(addressesOf(cool).filter((a) => a === "webmail.a.co.ke").length === 1, "address listed once");
  }

  section("enqueueDomain: entries Bulwark would ignore are kept and are not sent as addresses");
  {
    const odd = [{ domain: "legacy.co.ke", title: "Legacy" }, { host: "*.wild.example.com", appName: "Wild" }, "junk"];
    const { deps, cool } = makeDeps({ envs: [{ key: BRANDING_KEY, value: JSON.stringify(odd) }], activeClients: [] });
    const { err } = await run({ domain: "n.co.ke", title: "N" }, deps);
    ok(!err && same(brandingOf(cool).slice(0, 3), odd), "all three are written back unchanged");
    ok(!addressesOf(cool).some((a) => a.includes("*") || a.includes("legacy") || a === "junk"), "no wildcard or host-less entry becomes an address");
  }

  section("enqueueDomain: a value Coolify hides is never overwritten");
  {
    const { deps, cool } = makeDeps({ envs: [{ key: BRANDING_KEY, value: null, valueHidden: true }], activeClients: [] });
    const { err } = await run({ domain: "x.co.ke", title: "X" }, deps);
    ok(!!err && /hides DOMAIN_BRANDING/.test(err.message), "rejects, naming the hidden value");
    ok(cool.state.restarts === 0 && cool.state.updated.length === 0 && cool.state.addressWrites.length === 0, "nothing written");
  }

  section("enqueueDomain: the variable's Coolify flags are preserved");
  {
    const { deps, cool } = makeDeps({ envs: [{ key: BRANDING_KEY, value: "[]", isLiteral: true, isBuildTime: true }], activeClients: [] });
    await run({ domain: "flags.co.ke", title: "Flags" }, deps);
    const p = cool.state.payloads.find((x) => x.key === BRANDING_KEY);
    ok(p?.isLiteral === true && p?.isBuildTime === true, "update sends the existing literal and build-time flags back");
  }

  section("enqueueDomain: unreadable stored branding is never overwritten");
  for (const [label, value] of [["unparseable", "{not json"], ["not a list", '{"host":"a.co.ke"}']]) {
    const { deps, cool } = makeDeps({ envs: [{ key: BRANDING_KEY, value }], activeClients: [] });
    const { err } = await run({ domain: "x.co.ke", title: "X" }, deps);
    ok(!!err && /refusing to overwrite/.test(err.message), `${label} stored value is refused`);
    ok(cool.state.restarts === 0 && cool.state.updated.length === 0 && cool.state.addressWrites.length === 0, `${label}: nothing written`);
  }

  section("enqueueDomain: same domain twice does not duplicate");
  {
    // Once the first order is provisioned it shows up as an active client.
    const active = [];
    const { deps, cool } = makeDeps({ envs: [], activeClients: active });
    const first = await enqueueDomain(null, { domain: "dup.co.ke", title: "Dup" }, deps);
    ok(first.restarted === true && cool.state.restarts === 1, "first order restarts once");
    active.push({ domain: "dup.co.ke", title: "Dup" });
    const second = await enqueueDomain(null, { domain: "dup.co.ke", title: "Dup" }, deps);
    ok(second.restarted === false, "repeat with unchanged branding does not restart");
    ok(cool.state.restarts === 1, "still one restart in total");
    const value = cool.state.envs.find((e) => e.key === BRANDING_KEY).value;
    ok(JSON.parse(value).length === 1, "env holds the domain once");
    ok(cool.state.updated.length === 0, "unchanged branding is not rewritten");
  }

  section("enqueueDomain: rejects an invalid domain before writing");
  {
    const { deps, cool } = makeDeps({});
    let err = null;
    try { await enqueueDomain(null, { domain: "not a domain,evil.com", title: "X" }, deps); } catch (e) { err = e; }
    ok(!!err, "invalid domain rejects");
    ok(cool.state.restarts === 0 && cool.state.addressWrites.length === 0, "nothing written");
  }

  section("enqueueDomain: missing BULWARK_SERVICE_UUID fails fast, before the merge window");
  {
    const { deps, cool, sleeps } = makeDeps({});
    deps.serviceUuid = undefined;
    let err = null;
    try { await enqueueDomain(null, { domain: "ok.co.ke", title: "OK" }, deps); } catch (e) { err = e; }
    ok(err && /BULWARK_SERVICE_UUID/.test(err.message), "rejects naming BULWARK_SERVICE_UUID");
    ok(sleeps.length === 0, "no merge-window sleep before failing");
    ok(cool.state.restarts === 0 && cool.state.restartAttempts === 0, "no restart attempted");
  }

  section("enqueueDomain: restart failure rejects, and a retry restarts instead of false success");
  {
    const active = [];
    const { deps, cool } = makeDeps({ envs: [], activeClients: active, restartFailures: 1 });
    let firstErr = null;
    try { await enqueueDomain(null, { domain: "flaky.co.ke", title: "Flaky" }, deps); } catch (e) { firstErr = e; }
    ok(firstErr && /restart boom/.test(firstErr.message), "callers see the restart failure (no clean resolve)");
    ok(cool.state.restartAttempts === 1 && cool.state.restarts === 0, "one failed restart attempt, none succeeded");
    // Per the ordering contract the order is provisioned before the retry.
    active.push({ domain: "flaky.co.ke", title: "Flaky" });
    const retry = await enqueueDomain(null, { domain: "flaky.co.ke", title: "Flaky" }, deps);
    ok(retry.restarted === true, "retry restarts and resolves restarted:true");
    ok(cool.state.restarts === 1, "exactly one successful restart after the retry");
    const again = await enqueueDomain(null, { domain: "flaky.co.ke", title: "Flaky" }, deps);
    ok(again.restarted === false, "normal repeat after success does not restart");
    ok(cool.state.restartAttempts === 2, "no extra restart attempt on the repeat");
  }

  section("cert poll runs outside the lock: a second batch's env write is not delayed");
  {
    let releaseA;
    const gateA = new Promise((r) => { releaseA = r; });
    const fetchFn = async (url) => {
      if (url === "https://webmail.gate-a.co.ke") await gateA; // cert for A stays pending
      return { status: 200 };
    };
    const active = [];
    const { deps, cool } = makeDeps({ envs: [], activeClients: active, extra: { fetch: fetchFn, mergeMs: 0 } });
    const pA = enqueueDomain(null, { domain: "gate-a.co.ke", title: "GateA" }, deps);
    for (let i = 0; i < 500 && cool.state.restarts < 1; i++) await new Promise((r) => setImmediate(r));
    ok(cool.state.restarts === 1, "batch A restarted while its cert poll is still pending");
    active.push({ domain: "gate-a.co.ke", title: "GateA" });
    const pB = enqueueDomain(null, { domain: "gate-b.co.ke", title: "GateB" }, deps);
    for (let i = 0; i < 500 && cool.state.restarts < 2; i++) await new Promise((r) => setImmediate(r));
    const written = cool.state.envs.find((e) => e.key === BRANDING_KEY).value;
    ok(cool.state.restarts === 2 && written.includes("gate-b.co.ke"), "batch B wrote and restarted before A's poll finished");
    releaseA();
    const [rA, rB] = await Promise.all([pA, pB]);
    ok(rA.restarted === true && rA.certReady === true, "batch A resolves once its cert answers");
    ok(rB.restarted === true && rB.certReady === true, "batch B resolves with its own cert result");
  }

  section("enqueueDomain: polls webmail after restart and reports cert ready");
  {
    const { deps, fetchCalls, sleeps } = makeDeps({ fetchOpts: { failures: 2 } });
    const res = await enqueueDomain(null, { domain: "poll.co.ke", title: "Poll" }, deps);
    ok(res.restarted === true && res.certReady === true, "cert ready after retries");
    ok(fetchCalls.length === 3 && fetchCalls.every((u) => u === "https://webmail.poll.co.ke"), "polls https://webmail.<domain> until it answers");
    ok(sleeps.filter((ms) => ms === 15000).length === 2, "waits between attempts");
  }

  section("enqueueDomain: cert never ready is fail-soft after 5 minutes");
  {
    const { deps, fetchCalls, sleeps } = makeDeps({ fetchOpts: { always: true } });
    let res = null;
    let threw = false;
    try { res = await enqueueDomain(null, { domain: "slow.co.ke", title: "Slow" }, deps); } catch (e) { threw = true; }
    ok(!threw, "does not throw when the cert is still not ready");
    ok(res && res.restarted === true && res.certReady === false, "reports certReady false");
    const waited = sleeps.filter((ms) => ms === 15000).length * 15000;
    ok(waited >= 300000 && waited <= 330000, "gives up after about 5 minutes");
    ok(fetchCalls.length > 1, "kept polling before giving up");
  }

  section("enqueueDomain: merge window is respected");
  {
    const { deps, sleeps } = makeDeps({ fetchOpts: {} });
    deps.mergeMs = 20000;
    await enqueueDomain(null, { domain: "win.co.ke", title: "Win" }, deps);
    ok(sleeps[0] === 20000, "first sleep is the merge window");
  }

  section("the Bulwark address helper is isolated and marked unverified");
  {
    const fs = require("fs");
    const path = require("path");
    const src = fs.readFileSync(path.join(__dirname, "..", "services", "email", "webmailBranding.js"), "utf8");
    ok(/UNVERIFIED-LIVE/.test(src), "module marks the address call UNVERIFIED-LIVE");
    ok(!/console\.(log|warn|error)\([^)]*(password|token|secret)/i.test(src), "no logging of secrets");
  }
})().then(() => {
  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) { console.error("\nFailures:\n - " + fails.join("\n - ")); process.exit(1); }
}).catch((e) => { console.error("TEST CRASH:", e); process.exit(1); });
