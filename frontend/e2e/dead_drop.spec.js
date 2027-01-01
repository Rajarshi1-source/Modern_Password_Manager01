// @ts-check
/**
 * Dead drops: sealed in the owner's browser, opened once from the link. Neither
 * the secret, the note nor the key in the link may reach the server or storage.
 */
import { expect, test } from '@playwright/test';
import { navigateInApp, signupAndLogin } from './helpers/auth.js';

const baseUrl = process.env.E2E_BASE_URL || 'http://localhost:5173';
const SECRET = 'Zq7-Dead-Drop-Canary!';
const PLACE = 'behind-the-canary-fountain';

// The vault unlock prompt opens over any page after a load.
const dismissUnlock = (page) => page.getByRole('button', { name: 'Later' }).click({ timeout: 5000 }).catch(() => {});

const createDrop = async (page) => {
  await page.getByRole('button', { name: '+ Create Dead Drop' }).click();
  await page.getByLabel(/^Title/).fill('For Sam');
  await page.getByLabel('Secret Data').fill(SECRET);
  await page.getByLabel(/^Place or note/).fill(PLACE);
  // Closing now would lose the only copy of the key.
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  // The server creates the drop, but its answer is lost.
  let firstStatus;
  await page.route('**/api/mesh/deaddrops/', async (route) => {
    await held;
    firstStatus = (await route.fetch()).status();
    await route.abort();
  }, { times: 1 });
  await page.getByRole('button', { name: '🚀 Create Dead Drop' }).click();
  await expect(page.getByRole('button', { name: '×' })).toBeDisabled();
  await expect(page.getByLabel('Secret Data')).toBeDisabled();
  release();
  await expect(page.getByRole('alert')).toContainText('Try again');
  expect(firstStatus).toBe(201);
  await page.getByRole('button', { name: '🚀 Create Dead Drop' }).click();
  return page.getByLabel('Link for the recipient').inputValue();
};

test('a dead drop is opened once and the server never sees the secret or the key', async ({ browser }) => {
  test.setTimeout(150000);
  const canaries = [SECRET, PLACE];
  const sent = [];
  const bodies = [];
  const newPage = async () => {
    const page = await (await browser.newContext()).newPage();
    page.on('request', (request) => {
      sent.push(request.url(), request.postData() || '', JSON.stringify(request.headers()));
      if (request.method() === 'POST' && request.url().includes('/api/mesh/')) bodies.push(request.postDataJSON());
    });
    page.on('websocket', (socket) => socket.on('framesent', ({ payload }) => sent.push(String(payload))));
    return page;
  };
  const stored = (page) => page.evaluate(() => JSON.stringify([
    { ...localStorage }, { ...sessionStorage }, window.location.href]));

  const owner = await newPage();
  await signupAndLogin(owner, { baseUrl, emailPrefix: 'drop-owner' });
  await navigateInApp(owner, '/security/mesh');
  const link = await createDrop(owner);
  const key = link.split('#')[1];
  expect(key).toMatch(/^[A-Za-z0-9_-]{43}$/);
  canaries.push(key);
  expect(Object.keys(bodies[0]).sort()).toEqual(['access_code', 'expires_in_hours', 'sealed_secret', 'title']);
  expect(bodies[1]).toEqual(bodies[0]);
  await owner.getByRole('button', { name: 'Done' }).click();
  // Exactly one: the second request got the drop of the first.
  await expect(owner.getByRole('heading', { name: 'For Sam' })).toBeVisible();

  // The recipient opens the link signed out, and signs in on that page.
  const recipient = await newPage();
  const { email, password } = await signupAndLogin(recipient, { baseUrl, emailPrefix: 'drop-recipient' });
  const later = await newPage();
  await later.goto(link);
  await later.locator('#login-email').or(later.getByRole('button', { name: /^(login|sign in)$/i })).first().waitFor();
  expect(await stored(later)).not.toContain(key);
  await later.fill('#login-email', email);
  await later.fill('#login-password', password);
  await later.getByRole('button', { name: 'Login to Vault' }).click();
  await dismissUnlock(later);
  await later.getByRole('button', { name: '🔓 Open Dead Drop' }).click();
  await expect(later.getByTestId('deaddrop-secret')).toHaveText(SECRET);
  await expect(later.getByText(PLACE)).toBeVisible();

  // Signed in already, but the drop is used up.
  await recipient.goto(link);
  await dismissUnlock(recipient);
  await recipient.getByRole('button', { name: '🔓 Open Dead Drop' }).click();
  await expect(recipient.getByRole('alert')).toContainText('already opened');

  const base64 = (text) => Buffer.from(text).toString('base64').replace(/=+$/, '');
  const everything = [...sent, ...await Promise.all([owner, later, recipient].map(stored))].join('\n');
  for (const canary of canaries) {
    for (const form of [canary, encodeURIComponent(canary), base64(canary)]) {
      expect(everything.includes(form), `leaked: ${form}`).toBe(false);
    }
  }
});

test('a social sign-in on the link page keeps the link', async ({ browser }) => {
  const owner = await (await browser.newContext()).newPage();
  await signupAndLogin(owner, { baseUrl, emailPrefix: 'drop-social' });
  await navigateInApp(owner, '/security/mesh');
  const creation = owner.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith('/api/mesh/deaddrops/'));
  const link = await createDrop(owner);

  // The popup answers with the token of a real session, as /auth/callback does. It is
  // read from a request because cookie sign-in (VITE_USE_COOKIE_AUTH) does not store it.
  const tokens = { access: (await creation).headers().authorization.replace('Bearer ', '') };
  const context = await browser.newContext();
  await context.route('**/api/auth/oauth/google/**', (route) => route.fulfill({
    contentType: 'text/html',
    body: `<script>opener.postMessage({ type: 'oauth_success', tokens: ${JSON.stringify(tokens)} }, location.origin)</script>`,
  }));
  const page = await context.newPage();
  const sent = [];
  page.on('request', (request) => sent.push(request.url(), request.postData() || ''));
  await page.goto(link);
  await page.getByRole('button', { name: /google/i }).click();
  await dismissUnlock(page);

  // While the server has not answered, nothing may close the page that waits for it.
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  await page.route('**/collect/', async (route) => { await held; await route.continue(); });
  await page.getByRole('button', { name: '🔓 Open Dead Drop' }).click();
  await expect(page.getByRole('button', { name: '← Back' })).toBeDisabled();
  release();
  await expect(page.getByTestId('deaddrop-secret')).toHaveText(SECRET);
  expect(sent.join('\n')).not.toContain(link.split('#')[1]);
});

test('leaving while a drop is being created cancels it', async ({ browser }) => {
  const page = await (await browser.newContext()).newPage();
  await signupAndLogin(page, { baseUrl, emailPrefix: 'drop-left' });
  await navigateInApp(page, '/security/mesh');
  await page.getByRole('button', { name: '+ Create Dead Drop' }).click();
  await page.getByLabel(/^Title/).fill('Never sent');
  await page.getByLabel('Secret Data').fill(SECRET);

  let release;
  const held = new Promise((resolve) => { release = resolve; });
  await page.route('**/api/mesh/deaddrops/', async (route) => {
    const response = await route.fetch();
    await held;
    await route.fulfill({ response });
  }, { times: 1 });
  const sent = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith('/api/mesh/deaddrops/'));
  const cancelled = page.waitForResponse((r) => r.url().endsWith('/cancel/'));
  await page.getByRole('button', { name: '🚀 Create Dead Drop' }).click();
  await sent;
  await page.goBack();
  await expect(page.getByLabel('Secret Data')).toHaveCount(0);
  release();
  expect((await cancelled).status()).toBe(200);

  // Its key is gone, so it must not look like a drop that somebody can still open.
  await navigateInApp(page, '/security/mesh');
  await expect(page.locator('.drop-card', { hasText: 'Never sent' })).toContainText('CANCELLED');
});
