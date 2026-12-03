import { test, expect } from '@playwright/test';

// Endings the registrar cannot check (.co.ke/.ke/.africa) must never read as
// "Taken", and domain pages must not promise instant/automatic registration.
test('unchecked ending is orderable, not taken, and copy says the team registers it', async ({ page }) => {
  await page.route('**/api/domains/check', (route) =>
    route.fulfill({
      json: {
        source: 'hostinger',
        results: [
          { domain: 'acme.com', tld: '.com', available: true, priceKes: 4200 },
          { domain: 'acme.co.ke', tld: '.co.ke', available: true, unverified: true, priceKes: 1200 },
        ],
      },
    })
  );
  await page.goto('/cloud/domains', { waitUntil: 'domcontentloaded' });
  const order = page.getByTestId('domain-order');
  await order.getByLabel('Type the name you want').fill('acme');
  await order.getByRole('button', { name: 'Search', exact: true }).click();

  const row = order.locator('li', { hasText: 'acme.co.ke' });
  await expect(row).toContainText('We confirm availability after you order');
  await expect(row).not.toContainText('Taken');
  await row.getByRole('button', { name: 'Select' }).click();

  const review = page.getByTestId('domain-order-review');
  await expect(review).toContainText('confirm it is free after you order');
  await expect(review).toContainText('our team registers the name for you');
  await expect(page.locator('body')).not.toContainText(/registered as soon as/i);
});
