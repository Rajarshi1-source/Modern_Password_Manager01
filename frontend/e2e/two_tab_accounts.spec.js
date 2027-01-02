// @ts-check
/**
 * Two tabs of one browser, two accounts. Without VITE_USE_COOKIE_AUTH all tabs share
 * the tokens in localStorage, so a tab opened as one account must not go on with the
 * token of another one that signed in since: an item sealed with the first account's
 * key would land in the second one's vault, where nobody can read it.
 * Passes in both sign-in modes.
 */
import { expect, test } from '@playwright/test';
import { navigateInApp, signupAndLogin } from './helpers/auth.js';

const baseUrl = process.env.E2E_BASE_URL || 'http://localhost:5173';
const SIGN_OUT = /\/api\/auth\/(token\/blacklist|cookie\/token\/logout)\/$/;

const usesCookie = (page) => page.evaluate(() => !localStorage.getItem('accessToken'));

const userIdOf = (authorization) => String(
  JSON.parse(Buffer.from(authorization.split('.')[1], 'base64url').toString()).user_id);

/** Records who every request of the tab is sent as, and where to, from now on. */
const watchAccounts = (page) => {
  const sent = [];
  page.on('request', (request) => {
    const { authorization } = request.headers();
    if (authorization?.startsWith('Bearer ey')) sent.push({ id: userIdOf(authorization), to: new URL(request.url()).pathname });
  });
  return sent;
};

const signIn = async (page, { email, password }) => {
  await page.fill('#login-email', email);
  await page.fill('#login-password', password);
  await page.getByRole('button', { name: 'Login to Vault' }).click();
  await page.getByTestId('login-success-status').waitFor({ timeout: 30000 });
};

const saveItem = async (page, name) => {
  await page.fill('#name', name);
  await page.fill('#username', 'someone@example.com');
  await page.fill('#password', 'item-secret');
  await page.getByRole('button', { name: 'Save Password' }).click();
};
/** The server stores it, so the tab has its vault key. */
const saveItemOk = async (page, name) => {
  const answer = page.waitForResponse(
    (r) => r.request().method() === 'POST' && r.url().endsWith('/api/vault/'), { timeout: 30000 });
  await saveItem(page, name);
  expect((await answer).status()).toBe(201);
  await expect(page.locator('#name')).toHaveValue(''); // cleared late: it would empty the next item
};

/** The tab's next vault request finds its access token expired. */
const expireToken = (page) => page.route(
  '**/api/vault/', (route) => route.fulfill({ status: 401, json: {} }), { times: 1 });

/** The vault the server shows this tab. */
const listVault = async (tab) => {
  const listed = tab.waitForResponse((r) => r.request().method() === 'GET' && r.url().endsWith('/api/vault/'));
  await tab.evaluate(() => window.dispatchEvent(new CustomEvent('vault:updated')));
  return listed;
};
const vaultOwner = async (tab) => userIdOf((await listVault(tab)).request().headers().authorization);
const vaultItems = async (tab) => {
  const data = await (await listVault(tab)).json();
  return data.items ?? data.results ?? data;
};

const register = async (browser, emailPrefix) => {
  const context = await browser.newContext();
  const account = await signupAndLogin(await context.newPage(), { baseUrl, emailPrefix });
  await context.close();
  return account;
};

/** Tab 1 is open as account A, with its vault key; tab 2 then signs in as account B. */
const openTwoAccounts = async (browser) => {
  const second = await register(browser, 'tab-b');
  const context = await browser.newContext();
  const tab2 = await context.newPage();
  await tab2.goto(`${baseUrl}/`);
  await tab2.locator('#login-email').waitFor();
  const tab1 = await context.newPage();
  const sent1 = watchAccounts(tab1);
  const first = await signupAndLogin(tab1, { baseUrl, emailPrefix: 'tab-a' });
  await saveItemOk(tab1, 'Saved before');
  const idA = sent1.at(-1).id;
  // Once signed in there, whatever tab 1 sends is checked from here on.
  const signInTab2 = async () => {
    await signIn(tab2, second);
    expect(await vaultOwner(tab2)).not.toBe(idA);
    sent1.length = 0;
  };
  return { tab1, tab2, first, sent1, signInTab2, idA };
};

test('a tab never saves into the vault of an account that signed in in another tab', async ({ browser }) => {
  test.setTimeout(180000);
  const { tab1, tab2, first, sent1, signInTab2, idA } = await openTwoAccounts(browser);
  const isCookieMode = await usesCookie(tab1);
  await signInTab2();

  if (isCookieMode) {
    // This tab has its own access token until it expires; then the cookie is B's.
    await saveItemOk(tab1, 'Saved after');
    await expireToken(tab1);
  }
  await saveItem(tab1, 'Saved after');
  await expect(tab1.locator('#login-email')).toBeVisible({ timeout: 20000 });
  expect(sent1.filter(({ id }) => id !== idA)).toEqual([]);
  expect(await vaultItems(tab2)).toHaveLength(0);

  // The form stays after a reload, and the first account can sign in on it again.
  await tab1.reload();
  await expect(tab1.locator('#login-email')).toBeVisible();
  await signIn(tab1, first);
  await expect.poll(async () => (await vaultItems(tab1)).length).toBe(isCookieMode ? 2 : 1);
});

test('signing out there leaves the other account signed in', async ({ browser }) => {
  test.setTimeout(180000);
  const { tab1, tab2, sent1, signInTab2, idA } = await openTwoAccounts(browser);
  const isCookieMode = await usesCookie(tab1);
  await signInTab2();
  await tab1.locator('.logout-btn').click();
  await expect(tab1.locator('#login-email')).toBeVisible({ timeout: 20000 });
  expect(sent1.filter(({ id }) => id !== idA)).toEqual([]);

  // The page cannot see whose the shared cookie is, and the server ends its session.
  if (isCookieMode) return;
  await tab2.reload();
  await tab2.getByTestId('login-success-status').waitFor({ timeout: 30000 });
  expect(await vaultOwner(tab2)).not.toBe(idA);
});

test('a page with an unsaved secret stays open, and sends nothing as the other account', async ({ browser }) => {
  test.setTimeout(180000);
  const { tab1, sent1, signInTab2, idA } = await openTwoAccounts(browser);
  await navigateInApp(tab1, '/security/mesh');
  await tab1.getByRole('button', { name: '+ Create Dead Drop' }).click();
  await tab1.getByLabel(/^Title/).fill('For Sam');
  await tab1.getByLabel('Secret Data').fill('only-copy');
  await signInTab2();
  // In cookie mode this tab has its own token, which has to expire first.
  await tab1.route('**/api/mesh/deaddrops/', (route) => route.fulfill({ status: 401, json: {} }));
  await tab1.getByRole('button', { name: '🚀 Create Dead Drop' }).click();
  await expect(tab1.getByRole('alert')).toContainText('session has ended');
  await expect(tab1.getByLabel('Secret Data')).toHaveValue('only-copy');
  expect(sent1.filter(({ id }) => id !== idA)).toEqual([]);
});

test('tabs of one account share a refreshed token and a sign-out', async ({ browser }) => {
  test.setTimeout(180000);
  const context = await browser.newContext();
  const tab1 = await context.newPage();
  const account = await signupAndLogin(tab1, { baseUrl, emailPrefix: 'tab-same' });
  const tab2 = await context.newPage();
  await tab2.goto(`${baseUrl}/`);
  await tab2.getByTestId('login-success-status').waitFor({ timeout: 30000 });
  await tab2.getByRole('button', { name: 'Later' }).click();

  // An expired token in tab 2: it refreshes, and the refresh token is replaced.
  await expireToken(tab2);
  const refreshed = tab2.waitForResponse(/\/api\/auth\/(cookie\/)?token\/refresh\/$/);
  await tab2.evaluate(() => window.dispatchEvent(new CustomEvent('vault:updated')));
  expect((await refreshed).status()).toBe(200);

  await saveItemOk(tab1, 'After a refresh');

  const signedOut = tab2.waitForResponse(SIGN_OUT);
  await tab2.locator('.logout-btn').click();
  await signedOut;
  await expireToken(tab1); // in cookie mode its own token is good until then
  await saveItem(tab1, 'After a sign-out');
  await expect(tab1.locator('#login-email')).toBeVisible({ timeout: 20000 });

  // Without a reload in between.
  await signIn(tab2, account);
  await expect(async () => {
    await saveItemOk(tab2, 'After signing in again');
  }).toPass({ timeout: 30000 });
});
