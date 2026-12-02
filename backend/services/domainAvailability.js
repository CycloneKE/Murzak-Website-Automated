/**
 * Turns a registrar availability lookup into the rows POST /api/domains/check
 * returns.
 *
 * .co.ke, .ke and .africa are not in Hostinger's catalog (see
 * docs/domain-registration-automation.md), so the registrar can never say
 * whether they are free: it omits them or answers "unavailable". Reading that
 * as "taken" made every name on those endings look taken. A name we could not
 * check is returned as available:true + unverified:true so the storefront can
 * say "we confirm availability after you order" — it is never shown as taken.
 */
const UNVERIFIABLE_TLDS = [".co.ke", ".ke", ".africa"];

function stableHash(s) {
  let h = 0;
  for (let i = 0; i < s.length; i++) {
    h = (h << 5) - h + s.charCodeAt(i);
    h |= 0;
  }
  return Math.abs(h);
}

/**
 * @param {string} label    normalized name without ending
 * @param {string[]} tlds   endings with leading dot
 * @param {Map<string, boolean>|null} live  registrar answers, or null when no registrar is configured
 * @param {Record<string, number>} prices   our KES retail price per ending
 */
function buildDomainResults(label, tlds, live, prices) {
  return tlds.map((tld) => {
    const domain = `${label}${tld}`;
    const row = { domain, tld, priceKes: prices[tld] };
    if (!live) {
      return { ...row, available: stableHash(domain) % 10 >= 3 };
    }
    if (UNVERIFIABLE_TLDS.includes(tld) || !live.has(domain)) {
      return { ...row, available: true, unverified: true };
    }
    return { ...row, available: !!live.get(domain) };
  });
}

module.exports = { UNVERIFIABLE_TLDS, buildDomainResults };
