// @ts-check
/**
 * The master password never leaves the browser: not in a request while it is
 * typed, at sign-up or at sign-in, and not in an error report.
 */
import { expect, test } from '@playwright/test';
import { signupAndLogin } from './helpers/auth.js';

const baseUrl = process.env.E2E_BASE_URL || 'http://localhost:5173';
const PASSWORD = 'Zq7-Privacy-Canary-Pass!';

test('no request carries the typed master password', async ({ page }) => {
  const encoded = [PASSWORD, encodeURIComponent(PASSWORD), Buffer.from(PASSWORD).toString('base64')];
  const leaks = [];
  const posts = [];
  const requests = [];
  const check = (where, text) => {
    if (encoded.some((secret) => text.includes(secret))) leaks.push(where);
  };
  page.on('request', (request) => {
    const { pathname } = new URL(request.url());
    if (request.method() === 'POST') posts.push(pathname);
    requests.push(request);
    check(pathname, [request.url(), request.postData() || ''].join('\n'));
  });
  page.on('websocket', (socket) => socket.on('framesent', ({ payload }) => check(socket.url(), String(payload))));

  await page.goto(`${baseUrl}/signup`);
  await page.getByRole('button', { name: 'Sign Up', exact: true }).click();
  await page.locator('#signup-password').pressSequentially(PASSWORD);
  await expect(page.getByText('Very Strong')).toBeVisible({ timeout: 20000 });

  await signupAndLogin(page, { baseUrl, emailPrefix: 'privacy', password: PASSWORD });
  expect(posts.some((path) => path.includes('/auth/'))).toBe(true);

  const reported = page.waitForRequest((request) => request.url().includes('/api/performance/frontend/')
    && (request.postData() || '').includes('ConsoleError'));
  await page.evaluate((secret) => {
    try {
      JSON.parse(secret);
    } catch (error) {
      console.error(`Could not read ${secret}`, error, { password: secret });
    }
  }, PASSWORD);
  await reported;

  // headers() leaves out cookies; allHeaders() waits for what was really sent.
  await Promise.all(requests.map(async (request) => {
    check(new URL(request.url()).pathname, JSON.stringify(await request.allHeaders()));
  }));

  expect(leaks).toEqual([]);
});
