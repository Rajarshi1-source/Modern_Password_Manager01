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
  const signedOut = page.waitForResponse(/\/api\/auth\/(token\/blacklist|cookie\/token\/logout)\/$/);
  answer();
  expect((await signedOut).status()).toBe(200);
  await expect(page.locator('#login-email')).toBeVisible();
  expect(errors).toEqual([]);
});

test('a sign-in still opening the vault stops when the user signs out', async ({ page }) => {
  // Holds the first of the two vault keys a sign-in sets up.
  await page.addInitScript(() => {
    const held = new Promise((resolve) => { window.releaseVaultKey = resolve; });
    const deriveKey = crypto.subtle.deriveKey.bind(crypto.subtle);
    crypto.subtle.deriveKey = async (...args) => {
      if (args[0].name === 'PBKDF2' && args[4].includes('encrypt')) await held;
      return deriveKey(...args);
    };
  });
  const keyRequests = [];
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === '/api/auth/vault/wrapped-dek/') keyRequests.push(request.method());
  });
  await signupAndLogin(page, { baseUrl, emailPrefix: 'logout-early' });
  // Until this is answered, a token sign-in could still fetch the second key.
  let answer;
  const answered = new Promise((resolve) => { answer = resolve; });
  await page.route(/\/api\/auth\/(token\/blacklist|cookie\/token\/logout)\/$/, async (route) => {
    await answered;
    await route.continue();
  });
  await page.locator('.logout-btn').click();
  await expect(page.getByText('Signing out...')).toBeVisible();
  const stopped = page.waitForEvent('console', (message) => message.text().includes('Failed to initialize session vault key'));
  await page.evaluate(() => window.releaseVaultKey());
  await stopped;
  await page.waitForTimeout(500);
  answer();
  await expect(page.locator('#login-email')).toBeVisible();
  expect(keyRequests).toEqual([]);
});
