/**
 * Availability rows for POST /api/domains/check — runs without network.
 *   node test/domainAvailabilityResults.test.js
 *
 * Regression: .co.ke/.ke/.africa are not in Hostinger's catalog, so Hostinger
 * either omits them or answers "unavailable". The route used to turn that into
 * available:false and the storefront showed "Taken" for every name. A name the
 * registrar cannot check must come back available:true + unverified:true
 * ("we confirm availability after you order"), never as taken.
 */
const { buildDomainResults, UNVERIFIABLE_TLDS } = require("../services/domainAvailability");

let failed = 0;
function ok(c, m) { if (c) console.log("  ok:", m); else { failed++; console.error("  FAIL:", m); } }

const prices = { ".co.ke": 1200, ".com": 4200, ".ke": 1800, ".africa": 2500, ".org": 3800 };
const tlds = Object.keys(prices);
const by = (rows) => Object.fromEntries(rows.map((r) => [r.tld, r]));

// Hostinger answers only for the TLDs it sells; omits the rest.
let r = by(buildDomainResults("acme", tlds, new Map([["acme.com", true], ["acme.org", false]]), prices));
ok(r[".com"].available === true && !r[".com"].unverified, "checked .com available stays plain available");
ok(r[".org"].available === false && !r[".org"].unverified, "checked .org taken stays taken");
for (const t of [".co.ke", ".ke", ".africa"]) {
  ok(r[t].available === true && r[t].unverified === true, `${t} omitted by Hostinger -> unverified, not taken`);
  ok(r[t].priceKes === prices[t], `${t} keeps our price`);
}

// Hostinger returning an explicit "unavailable" row for an unsellable ending is not an answer either.
r = by(buildDomainResults("acme", tlds, new Map([["acme.co.ke", false], ["acme.ke", false], ["acme.africa", false], ["acme.com", true]]), prices));
for (const t of [".co.ke", ".ke", ".africa"]) ok(r[t].available === true && r[t].unverified === true, `${t} explicit false ignored -> unverified`);

// A sellable ending missing from the response is also unverifiable, not taken.
r = by(buildDomainResults("acme", [".com"], new Map([["acme.org", true]]), prices));
ok(r[".com"].available === true && r[".com"].unverified === true, "sellable TLD with no row -> unverified");

// No live registrar (estimate mode): stub decides, nothing flagged unverified.
r = by(buildDomainResults("acme", tlds, null, prices));
ok(tlds.every((t) => typeof r[t].available === "boolean" && !r[t].unverified), "estimate mode unchanged");
ok(UNVERIFIABLE_TLDS.includes(".co.ke") && UNVERIFIABLE_TLDS.includes(".ke") && UNVERIFIABLE_TLDS.includes(".africa"), "exports the unverifiable list");

if (failed) { console.error(`\n${failed} failed`); process.exit(1); }
console.log("\nall passed");
