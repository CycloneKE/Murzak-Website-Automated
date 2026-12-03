/**
 * BYOA (bring-your-own-app) git-repo -> Coolify flow regressions.
 *   node test/byoaRepoFixes.test.js
 *
 * 1. /api/byoa/github/repos must NOT hand out mock repos to an account that
 *    never connected GitHub (it used `req.session.githubToken || 'mock_...'`),
 *    which hid the wizard's Connect step. Mock list only when MOCK_FRAPPE=true.
 * 2. Re-running provisionApp for an EXISTING Coolify application (the wizard
 *    re-queues the same job with a new repo/branch) must PATCH the app's
 *    git_repository/git_branch BEFORE triggering the deploy, and fail visibly
 *    if that PATCH fails — never silently rebuild the old repo.
 * 3. Private repos are not deployable through Coolify's public-repo endpoint
 *    (and Coolify's private paths need a GitHub App / deploy key, not an OAuth
 *    user token), so they must not be listed or accepted.
 * 4. A 1024MB App Hosting order that does not fit the fleet headroom is
 *    refused with a clean, customer-readable 409 CAPACITY.
 */
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok:", msg); }
  else { failed++; console.error("  FAIL:", msg); }
}
function section(name) { console.log(`\n# ${name}`); }

const ENV_KEYS = ["MOCK_FRAPPE", "GITHUB_CLIENT_ID", "COOLIFY_BASE_URL", "COOLIFY_TOKEN",
  "COOLIFY_PROJECT_UUID", "COOLIFY_SERVER_UUID", "MAIL_STACK_RAM_MB", "PROVISIONING_RAM_THRESHOLD_PCT"];
function withEnv(vars, fn) {
  const saved = {};
  for (const k of ENV_KEYS) { saved[k] = process.env[k]; delete process.env[k]; }
  Object.assign(process.env, vars);
  const restore = () => { for (const k of ENV_KEYS) { if (saved[k] === undefined) delete process.env[k]; else process.env[k] = saved[k]; } };
  let r;
  try { r = fn(); } catch (e) { restore(); throw e; }
  return Promise.resolve(r).finally(restore);
}

function callRoute(router, method, path, req) {
  const layer = router.stack.find((l) => l.route && l.route.path === path && l.route.methods[method]);
  return new Promise((resolve, reject) => {
    const res = {
      statusCode: 200,
      status(c) { this.statusCode = c; return this; },
      json(b) { resolve({ status: this.statusCode, body: b }); },
      send(b) { resolve({ status: this.statusCode, body: b }); },
    };
    Promise.resolve(layer.route.stack[layer.route.stack.length - 1].handle(req, res)).catch(reject);
  });
}

(async () => {
  const makeRouter = () => require("../routes/byoaRoutes")({
    requireAuth: (_q, _s, n) => n(),
    frappeClient: () => ({}),
    fetchSelectedServicesForUser: async () => [],
    provisioningRunner: {},
    PROVISIONING_JOB_DOCTYPE: "Provisioning Job",
  });

  section("1. repos: no GitHub connection -> 'not connected', never mock repos");
  await withEnv({}, async () => {
    const r = await callRoute(makeRouter(), "get", "/github/repos", { session: {} });
    ok(r.status === 401, `status 401 (got ${r.status})`);
    ok(r.body.ok === false && r.body.code === "github_not_connected", "machine-readable code github_not_connected");
    ok(/not connected/i.test(r.body.error || ""), "customer-readable message says GitHub is not connected");
    ok(!r.body.repos, "no repos in the response");
  });
  await withEnv({}, async () => {
    // A stale session holding the old mock token must not unlock the mock list.
    const r = await callRoute(makeRouter(), "get", "/github/repos", { session: { githubToken: "mock_github_token_12345" } });
    ok(r.status === 401 && !r.body.repos, "mock token in session is not accepted outside mock mode");
  });
  await withEnv({ MOCK_FRAPPE: "true" }, async () => {
    const r = await callRoute(makeRouter(), "get", "/github/repos", { session: {} });
    ok(r.status === 200 && Array.isArray(r.body.repos) && r.body.repos.length > 0, "mock list still available when MOCK_FRAPPE=true");
  });
  await withEnv({}, async () => {
    const svc = require("../services/byoaService");
    let err = null;
    try { await svc.exchangeGithubCode("abc"); } catch (e) { err = e; }
    ok(err !== null, "OAuth code exchange refuses to mint a mock token outside mock mode");
  });

  section("3. private repos are not listed or deployable (public-repo endpoint only)");
  await withEnv({}, async () => {
    const origFetch = global.fetch;
    global.fetch = async () => ({
      ok: true,
      json: async () => [
        { id: 1, name: "pub", full_name: "a/pub", html_url: "https://github.com/a/pub", private: false, updated_at: "2026-01-01", default_branch: "main" },
        { id: 2, name: "priv", full_name: "a/priv", html_url: "https://github.com/a/priv", private: true, updated_at: "2026-01-01", default_branch: "main" },
      ],
    });
    try {
      const r = await callRoute(makeRouter(), "get", "/github/repos", { session: { githubToken: "real_token" } });
      ok(r.status === 200, "real token lists repos");
      ok(r.body.repos.length === 1 && r.body.repos[0].name === "pub", "only the public repo is listed");
      ok(r.body.privateExcluded === 1, "response reports how many private repos were left out");
      ok(/private/i.test(r.body.privateNote || ""), "response carries a clear message about private repos");
    } finally { global.fetch = origFetch; }
  });
  await withEnv({}, async () => {
    const router = require("../routes/byoaRoutes")({
      requireAuth: (_q, _s, n) => n(),
      frappeClient: () => ({}),
      fetchSelectedServicesForUser: async () => [{ serviceId: "starter-app-hosting", status: "Active" }],
      provisioningRunner: {},
      PROVISIONING_JOB_DOCTYPE: "Provisioning Job",
    });
    const r = await callRoute(router, "post", "/deploy", {
      session: { webAccount: "WA-1" },
      body: { config: { repository: { url: "https://github.com/a/priv", private: true }, branch: "main" } },
    });
    ok(r.status === 400 && /private/i.test(r.body.error || ""), "deploying a private repo is refused with a clear 400");
  });

  section("2. existing app: new repo/branch is PATCHed before the deploy, failure is visible");
  const coolify = require("../services/provisioning/lanes/coolify");
  const axios = require("axios");
  const JOB = { name: "PRV-1", web_account: "user-1", service_id: "starter-app-hosting", ram_mb: 1024, disk_gb: 10,
    repo_url: "https://github.com/acme/new-app#staging", app_port: 3000 };
  const mkClient = (calls, { patchFails = false } = {}) => ({
    get: async (url) => {
      calls.push(["GET", url]);
      if (url === "/api/v1/applications") return { data: [{ name: coolify.resourceName(JOB), uuid: "APP-1" }] };
      if (url.startsWith("/api/v1/deployments/")) return { data: { data: { status: "finished", logs: "" } } };
      if (url === "/api/v1/applications/APP-1") return { data: { data: { fqdn: "" } } };
      throw new Error("unexpected GET " + url);
    },
    post: async (url, body) => {
      calls.push(["POST", url, body]);
      if (url.startsWith("/api/v1/deploy")) return { data: { deployments: [{ deployment_uuid: "DEP-1" }] } };
      throw new Error("unexpected POST " + url);
    },
    patch: async (url, body) => {
      calls.push(["PATCH", url, body]);
      if (patchFails && body && body.git_repository) { const e = new Error("422 unprocessable"); e.response = { status: 422 }; throw e; }
      return { data: {} };
    },
  });
  await withEnv({ COOLIFY_BASE_URL: "http://coolify.test", COOLIFY_TOKEN: "t", COOLIFY_PROJECT_UUID: "P", COOLIFY_SERVER_UUID: "S" }, async () => {
    const orig = axios.create;
    try {
      let calls = [];
      axios.create = () => mkClient(calls);
      await coolify.provision(JOB, {});
      const patchIdx = calls.findIndex((c) => c[0] === "PATCH" && c[2] && c[2].git_repository);
      const deployIdx = calls.findIndex((c) => c[0] === "POST" && c[1].startsWith("/api/v1/deploy"));
      ok(patchIdx !== -1, "PATCH carries git_repository");
      ok(patchIdx !== -1 && calls[patchIdx][1] === "/api/v1/applications/APP-1", "PATCH targets the existing application uuid");
      ok(patchIdx !== -1 && calls[patchIdx][2].git_repository === "https://github.com/acme/new-app" && calls[patchIdx][2].git_branch === "staging",
        "PATCH sends the NEW repo url and branch");
      ok(patchIdx !== -1 && deployIdx > patchIdx, "repo/branch PATCH happens before the deploy is triggered");

      calls = [];
      axios.create = () => mkClient(calls, { patchFails: true });
      let err = null;
      try { await coolify.provision(JOB, {}); } catch (e) { err = e; }
      ok(err !== null, "a failed repo/branch update fails the job visibly");
      ok(err && /repo|branch|git/i.test(err.message), "error message names the repository update");
      ok(!calls.some((c) => c[0] === "POST" && c[1].startsWith("/api/v1/deploy")), "no deploy is triggered after a failed update");
    } finally { axios.create = orig; }
  });

  section("4. 1024MB App Hosting beyond fleet headroom is refused cleanly");
  await withEnv({ MAIL_STACK_RAM_MB: String(require("../services/provisioning/catalog").CAPACITY.sellableRamMb - 1741), PROVISIONING_RAM_THRESHOLD_PCT: "100" }, async () => {
    const { assertFleetHasHeadroom } = require("../services/orderCapacity");
    const { thresholdMb } = require("../services/provisioning/capacity");
    ok(thresholdMb() === 1741, `test setup: headroom threshold is 1741 (got ${thresholdMb()})`);
    const client = { get: async () => ({ data: { data: [{ ram_mb: 1316 }] } }) };
    let err = null;
    try { await assertFleetHasHeadroom({ client, selectedServices: [{ serviceId: "starter-app-hosting" }] }); } catch (e) { err = e; }
    ok(err && err.statusCode === 409 && err.code === "CAPACITY", "1316 + 1024 > 1741 -> 409 CAPACITY");
    ok(err && /capacity/i.test(err.message) && !/ram|mb|threshold|1316|1741/i.test(err.message), "message is customer-readable, leaks no internals");
    ok(err && err.footprint && err.footprint.ramMb === 1024, "refusal is for the 1024MB footprint");
    // Fits: 700 + 1024 = 1724 <= 1741
    const fits = { get: async () => ({ data: { data: [{ ram_mb: 700 }] } }) };
    let err2 = null;
    try { await assertFleetHasHeadroom({ client: fits, selectedServices: [{ serviceId: "starter-app-hosting" }] }); } catch (e) { err2 = e; }
    ok(err2 === null, "an order that fits is admitted");
  });

  console.log(`\nBYOA REPO FIXES: ${passed} passed, ${failed} failed`);
  if (failed) process.exit(1);
})().catch((e) => { console.error(e); process.exit(1); });
