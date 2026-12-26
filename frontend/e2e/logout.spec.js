import { expect, test } from '@playwright/test';
import { signupAndLogin } from './helpers/auth.js';

const baseUrl = process.env.E2E_BASE_URL || 'http://localhost:5173';

test('signing out hides the vault at once, then shows the sign-in form', async ({ page }) => {
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await signupAndLogin(page, { baseUrl, emailPrefix: 'logout' });
  // The answer to the sign-out request, in either sign-in mode, waits.
  let answer;
  const held = new Promise((resolve) => { answer = resolve; });
  await page.route(/\/api\/auth\/(token\/blacklist|cookie\/token\/logout)\/$/, async (route) => {
    await held;
    await route.continue();
  });
  await page.locator('.logout-btn').click();
  await expect(page.getByText('Signing out...')).toBeVisible();
  await expect(page.locator('.logout-btn')).toHaveCount(0);
  answer();
  await expect(page.locator('#login-email')).toBeVisible();
  expect(errors).toEqual([]);
});
