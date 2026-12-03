# List the ready-made apps on the storefront (design)

Status: approved by the owner in conversation on 2026-12-02 ("List them now at the placeholder prices").
Size: small change.

## Intent

Seven apps can already be bought and installed automatically, but only through the "Launch something" dialog:
Invoicing, Scheduling, E-signature, Nextcloud, Ghost, NocoDB and Uptime Kuma. Nothing on the storefront shows them
or their prices. Put them where a visitor looks: the Cloud page, the Pricing page and the Products page.

## Goals

- Each app has a card with name, one plain sentence, and its catalog price, on `/cloud`, `/pricing` and `/products`.
- Each card opens the launch dialog on that app (`/cloud?launch=<id>`), the same path App hosting already uses.
- Prices are read from `serviceCatalog.ts` through `config/storefront.ts`, never typed on a page.

## Non-goals

- No per-app detail pages, no Home page change, no new apps (the larger CMS list from Coolify is a later project).
- No ecosystem or "works together" content (parked by the owner).
- No change to provisioning, checkout or the catalog.

## Constraints

- Several prices are PLACEHOLDERS in the catalog (Ghost, Nextcloud, NocoDB, Uptime Kuma). The owner chose to list them
  as they are. Changing a price in the catalog changes the storefront.
- Do not state backups, uptime or other unverified claims for these apps.
- No record exists that these apps were deployed on the live server; the listing does not verify that.

## Approaches considered

1. **A separate `APP_OFFERS` list (chosen).** Cloud, Pricing and Products render it as its own group. Home keeps
   its two lanes and stays short, and the Home/Pricing price-consistency spec is unaffected.
2. Append the seven to `CLOUD_OFFERS`. Simpler, but it puts 13 rows on Home, the Cloud hero list and every place
   that reads the Cloud list.
3. Per-app detail pages first. Better selling, much more work, and the prices are not final; left for later.

## Built

`APP_OFFERS` in `frontend/src/config/storefront.ts`; a "Ready-made apps" section in `Cloud.tsx` and `Products.tsx`,
a third price group in `Pricing.tsx`; a spec in `frontend/e2e/qa-marketing.spec.ts`.
