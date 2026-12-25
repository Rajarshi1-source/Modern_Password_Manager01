import { expect, test } from '@playwright/test';
import { signupAndLogin } from './helpers/auth.js';

const baseUrl = process.env.E2E_BASE_URL || 'http://localhost:5173';

test('signing out shows the sign-in form', async ({ page }) => {
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await signupAndLogin(page, { baseUrl, emailPrefix: 'logout' });
  await page.locator('.logout-btn').click();
  await expect(page.locator('#login-email')).toBeVisible();
  expect(errors).toEqual([]);
});
