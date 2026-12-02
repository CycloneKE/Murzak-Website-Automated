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
  await page.goto('/cloud/domains');
  await page.getByPlaceholder('yourbusiness').first().fill('acme');
  await page.getByRole('button', { name: 'Search' }).first().click();

  const row = page.locator('li', { hasText: 'acme.co.ke' });
  await expect(row).toContainText('We confirm availability after you order');
  await expect(row).not.toContainText('Taken');
  await row.getByRole('button', { name: 'Select' }).click();

  const review = page.getByTestId('domain-order-review');
  await expect(review).toContainText('confirm it is free after you order');
  await expect(review).toContainText('our team registers the name for you');
  await expect(page.locator('body')).not.toContainText(/registered as soon as/i);
});
