/**
 * Disk space gate: sales that use disk are refused when the server would be left
 * with less than MIN_FREE_DISK_GB free.
 *   node test/diskSpace.test.js   (or: npm test)
 */
let passed = 0;
let failed = 0;
const fails = [];
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok:", msg); }
  else { failed++; fails.push(msg); console.error("  FAIL:", msg); }
}
function section(name) { console.log(`\n# ${name}`); }
async function errorOf(fn) { try { await fn(); return null; } catch (e) { return e; } }

delete process.env.MIN_FREE_DISK_GB;
delete process.env.E2E_TEST;
process.env.NODE_ENV = "test";

const disk = require("../services/diskSpace");

const has = (gb) => ({ readFree: async () => gb });
const mustNotRead = { readFree: async () => { throw new Error("the disk must not be read"); } };

/** Run with the server's settings: production, and an optional reserve. */
async function onServer(reserve, fn) {
  process.env.NODE_ENV = "production";
  if (reserve === undefined) delete process.env.MIN_FREE_DISK_GB;
  else process.env.MIN_FREE_DISK_GB = reserve;
  try { return await fn(); } finally {
    process.env.NODE_ENV = "test";
    delete process.env.MIN_FREE_DISK_GB;
  }
}

(async () => {
  section("the reserve");
  ok(disk.minFreeDiskGb() === 10, "10 GB when unset");
  for (const [raw, want] of [["20", 20], ["0", 0], ["2.5", 2.5], ["", 10], ["  ", 10], ["abc", 10], ["-1", 10]]) {
    process.env.MIN_FREE_DISK_GB = raw;
    ok(disk.minFreeDiskGb() === want, `${JSON.stringify(raw)} -> ${want} (got ${disk.minFreeDiskGb()})`);
  }
  delete process.env.MIN_FREE_DISK_GB;

  section("refuses only when the reserve would be eaten into");
  await onServer(undefined, async () => {
    ok((await errorOf(() => disk.assertDiskHasRoom(34, has(44)))) === null, "44 free, 34 needed: leaves exactly 10, accepted");
    const err = await errorOf(() => disk.assertDiskHasRoom(35, has(44)));
    ok(err?.statusCode === 409 && err?.code === "CAPACITY", `44 free, 35 needed: 409 CAPACITY (got ${err?.statusCode} ${err?.code})`);
    ok(err?.footprint?.diskGb === 35 && err?.footprint?.freeDiskGb === 44 && err?.footprint?.reserveGb === 10, "the error carries the figures");
    ok(/waitlist/i.test(err?.message || "") && !/44|GB/.test(err?.message || ""), "the customer message offers the waitlist and shows no server figures");
    ok((await errorOf(() => disk.assertDiskHasRoom(1, has(3))))?.statusCode === 409, "already under the reserve: any disk purchase is refused");
  });
  await onServer("20", async () => {
    ok((await errorOf(() => disk.assertDiskHasRoom(25, has(44))))?.statusCode === 409, "a larger reserve refuses sooner");
  });
  await onServer("0", async () => {
    ok((await errorOf(() => disk.assertDiskHasRoom(44, has(44)))) === null, "reserve 0 sells down to empty");
  });

  section("purchases that use no disk, and places that are not the server");
  await onServer(undefined, async () => {
    for (const none of [0, undefined, null, NaN]) {
      ok((await errorOf(() => disk.assertDiskHasRoom(none, mustNotRead))) === null, `${String(none)} GB: accepted without reading the disk`);
    }
  });
  ok((await errorOf(() => disk.assertDiskHasRoom(1000, mustNotRead))) === null, "outside production nothing is read or refused");

  section("an unreadable disk fails closed");
  await onServer(undefined, async () => {
    for (const [label, readFree] of [["throws", async () => { throw new Error("EPERM"); }], ["not a number", async () => NaN], ["nothing", async () => undefined]]) {
      const err = await errorOf(() => disk.assertDiskHasRoom(5, { readFree }));
      ok(err?.statusCode === 503 && err?.code === "CAPACITY_UNKNOWN", `${label} -> 503 CAPACITY_UNKNOWN`);
    }
  });

  section("the real reading");
  const free = await disk.readFreeDiskGb();
  ok(Number.isFinite(free) && free > 0 && free < 1e6, `reads this machine's free space in GB (got ${free})`);

  /* ------------------------------ the sales paths ------------------------------ */
  const { makeMockFrappe } = require("./helpers/mockFrappe");
  const { assertFleetHasHeadroom } = require("../services/orderCapacity");
  const { createOrder, setCompanions } = require("../services/checkout/orderStore");
  // The sales paths read the disk themselves, so give them a fake one: the test
  // must not depend on how full the machine running it is.
  const realStatfs = require("fs").promises.statfs;
  /** onServer, with a server disk that has `freeGb` free (default reserve, 10). */
  async function onDisk(freeGb, fn) {
    require("fs").promises.statfs = async () => ({ bsize: 1024 ** 3, bavail: freeGb });
    try { return await onServer(undefined, fn); } finally { require("fs").promises.statfs = realStatfs; }
  }
  const T0 = Date.UTC(2026, 10, 30, 12, 0, 0);
  const drafts = (c) => Object.keys(c.store["Checkout Order"] || {}).length;
  const buy = (client, serviceId, extra = {}) =>
    createOrder({ client, webAccountName: "acct", serviceId, config: {}, fleetReservedRamMb: 0, nowMs: T0, ...extra });

  section("sign-up, plan selection and add-ons (assertFleetHasHeadroom)");
  await onDisk(3, async () => {
    const client = makeMockFrappe();
    const check = (serviceId) => errorOf(() => assertFleetHasHeadroom({ client, selectedServices: [{ serviceId }] }));
    ok((await check("starter-storage"))?.code === "CAPACITY", "a disk-only product (no memory) is refused");
    ok((await check("starter-web-hosting"))?.code === "CAPACITY", "hosting is refused");
    ok((await check("mail-starter")) === null, "mail is still sold on a full disk");
    ok((await check("domain-com")) === null, "domains are still sold on a full disk");
  });
  await onDisk(500, async () => {
    const client = makeMockFrappe();
    ok((await errorOf(() => assertFleetHasHeadroom({ client, selectedServices: [{ serviceId: "starter-web-hosting" }] }))) === null, "with room, the sale goes through");
  });

  section("checkout orders");
  await onDisk(3, async () => {
    const client = makeMockFrappe();
    const err = await errorOf(() => buy(client, "starter-web-hosting"));
    ok(err?.statusCode === 409 && err?.code === "CAPACITY" && drafts(client) === 0, "no order is created for a product that uses disk");
    ok((await errorOf(() => buy(client, "mail-starter"))) === null && drafts(client) === 1, "a mail order is created");
  });

  section("changing an order's companions");
  process.env.BUNDLES_ENABLED = "true";
  {
    const client = makeMockFrappe();
    const order = await onDisk(500, () => buy(client, "starter-web-hosting"));
    const change = (companions) => setCompanions({ client, webAccountName: "acct", orderId: order.id, companions, nowMs: T0, fleetReservedRamMb: 0 });
    const before = JSON.stringify(client.store["Checkout Order"][order.id]);
    await onDisk(3, async () => {
      const err = await errorOf(() => change([{ serviceId: "biz-crm-helpdesk" }]));
      ok(err?.code === "CAPACITY", `a change that adds disk is refused (got ${err?.message})`);
      ok(JSON.stringify(client.store["Checkout Order"][order.id]) === before, "nothing is written");
      ok((await errorOf(() => change([]))) === null, "a change that adds no disk is accepted");
    });
  }
  delete process.env.BUNDLES_ENABLED;

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) { console.error("\nFailures:\n - " + fails.join("\n - ")); process.exit(1); }
})().catch((e) => { console.error("TEST CRASH:", e); process.exit(1); });
