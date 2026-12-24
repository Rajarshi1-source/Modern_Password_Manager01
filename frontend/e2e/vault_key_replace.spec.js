/**
 * Replacing the vault key after a recovery compromise, end to end: real
 * endpoints and real client crypto (Argon2id and AES-GCM in the browser).
 *
 * The owner has an item and a recovery key -> support's unlock opens the warning
 * -> the key is replaced -> the next sign-in reads the item through the old key
 * and moves it to the new one -> a row restored from an old backup comes back
 * readable too -> the owner enrolls a new recovery key and recovers with it.
 *
 * Needs a live Django backend on :8000. `manage.py shell` stands in for support's
 * unlock (its effects have tests in auth_module/tests) and reads what the server
 * stored, which is how this checks that only ciphertext reached it.
 */
import { test, expect } from '@playwright/test';
import { execFileSync } from 'child_process';
import path from 'path';
import { fileURLToPath } from 'url';
import { signupAndLogin } from './helpers/auth.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const BASE_URL = process.env.BASE_URL || 'http://localhost:5173';
const PYTHON = process.env.E2E_PYTHON || 'python';

function django(code) {
  const out = execFileSync(PYTHON, ['manage.py', 'shell', '-c', code], {
    cwd: path.resolve(__dirname, '../../password_manager'),
    encoding: 'utf-8',
    stdio: ['ignore', 'pipe', 'ignore'],
  });
  return JSON.parse(out.trim().split('\n').pop());
}

const serverState = (email) => django(`
import json
from django.contrib.auth.models import User
from auth_module.recovery_models_v2 import RecoveryWrappedDEK, VaultWrappedDEK
from vault.models.vault_models import EncryptedVaultItem
u = User.objects.get(username=${JSON.stringify(email)})
w = VaultWrappedDEK.objects.get(user=u)
print(json.dumps({
    'dek_id': str(w.dek_id),
    'wrapped': w.blob['wrapped'],
    'retired': [r['dek_id'] for r in w.retired_keys],
    'active_factors': list(RecoveryWrappedDEK.objects.filter(user=u, status='active').values_list('factor_type', flat=True)),
    'rows': {str(i.id): {'data': i.encrypted_data, 'updated_at': i.updated_at.isoformat()}
             for i in EncryptedVaultItem.objects.filter(user=u)},
}))
`);

const openExposureWarning = (email) => django(`
import json
from django.contrib.auth.models import User
from auth_module.quantum_recovery_models import RecoveryAuditLog
from auth_module.recovery_notice import create_notice
u = User.objects.get(username=${JSON.stringify(email)})
RecoveryAuditLog.objects.create(user=u, event_type='account_unlocked', event_data={})
create_notice(u, 'account_unlocked', send_email=False)
print(json.dumps(True))
`);

// The path of the emailed link (auth_module.tasks.send_password_reset_email).
const resetLink = (email) => django(`
import json
from django.contrib.auth.models import User
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from auth_module.views import password_reset_token_generator
u = User.objects.get(username=${JSON.stringify(email)})
print(json.dumps(f'/reset-password/{urlsafe_base64_encode(force_bytes(u.pk))}/{password_reset_token_generator.make_token(u)}'))
`);

const restoreRow = (id, encryptedData) => django(`
import json
from vault.models.vault_models import EncryptedVaultItem
n = EncryptedVaultItem.objects.filter(id=${JSON.stringify(id)}).update(encrypted_data=${JSON.stringify(encryptedData)})
print(json.dumps(n))
`);

// goto would drop the in-memory vault session the owner just unlocked.
const navigateInApp = (page, to) => page.evaluate((target) => {
  window.history.pushState({}, '', target);
  window.dispatchEvent(new PopStateEvent('popstate'));
}, to);

async function signIn(browser, email, password) {
  const page = await (await browser.newContext()).newPage();
  await page.goto(`${BASE_URL}/`);
  await page.fill('#login-email', email);
  await page.fill('#login-password', password);
  await page.getByRole('button', { name: 'Login to Vault' }).click();
  await page.getByTestId('login-success-status').waitFor({ timeout: 30000 });
  return page;
}

// Retried because the login's own unlock finishes after the sign-in marker.
async function enrollRecoveryKey(page, password) {
  await navigateInApp(page, '/recovery/key/enroll-v2');
  await page.getByTestId('rk-enroll-master-password').fill(password);
  await page.getByTestId('rk-enroll-start').click();
  const key = await page.getByTestId('recovery-key-display').innerText();
  await page.getByTestId('rk-confirm-phrase').fill('I have saved this key');
  const save = page.getByTestId('rk-enroll-save');
  await expect(async () => {
    if (await save.isVisible()) await save.click({ timeout: 5000 });
    await expect(page.getByTestId('rk-enroll-success')).toBeVisible({ timeout: 15000 });
  }).toPass({ timeout: 60000 });
  return key;
}

// `oldPage`: send what a page from before key replacement does.
async function recoverWithKey(browser, { email, key, newPassword, oldPage = false }) {
  const page = await (await browser.newContext()).newPage();
  if (oldPage) {
    await page.route('**/wrapped-dek/recover-rotate/', (route) => {
      const { reads_retired_keys: _flag, ...body } = route.request().postDataJSON();
      return route.continue({ postData: JSON.stringify(body) });
    });
  }
  await page.goto(`${BASE_URL}/recovery/key/use-v2`);
  await page.getByTestId('rk-use-username').fill(email);
  await page.getByTestId('rk-use-input').fill(key);
  await page.getByTestId('rk-use-recover').click();
  await page.getByTestId('rk-use-new-password').fill(newPassword, { timeout: 30000 });
  await page.getByTestId('rk-use-confirm-new-password').fill(newPassword);
  const answer = page.waitForResponse('**/wrapped-dek/recover-rotate/', { timeout: 60000 });
  await page.getByTestId('rk-use-set-password').click();
  return (await answer).status();
}

async function addItem(page, name, website, itemPassword) {
  await page.fill('#name', name);
  await page.fill('#website', website);
  await page.fill('#username', 'owner@example.com');
  await page.fill('#password', itemPassword);
  await page.getByRole('button', { name: 'Save Password' }).click();
}

const envelopeKey = (row) => JSON.parse(row.data).dek_id;

test('the owner replaces the vault key without losing an item', async ({ browser }) => {
  test.setTimeout(300000);
  const password = 'TestPassword123!';
  const itemPassword = 'item-secret-do-not-leak';
  const owner = await (await browser.newContext()).newPage();
  const { email } = await signupAndLogin(owner, { baseUrl: BASE_URL, emailPrefix: 'key-replace', password });

  // A real item under the first key, and a recovery factor that wraps that key.
  await enrollRecoveryKey(owner, password);
  await navigateInApp(owner, '/');
  await addItem(owner, 'Bank login', 'https://bank.example.com', itemPassword);
  await expect.poll(() => Object.keys(serverState(email).rows).length, { timeout: 30000 }).toBe(1);
  const before = serverState(email);
  const [rowId] = Object.keys(before.rows);
  await expect(owner.getByTestId('vault-item').filter({ hasText: 'Bank login' })).toBeVisible({ timeout: 30000 });
  expect(envelopeKey(before.rows[rowId])).toBe(before.dek_id);
  expect(before.rows[rowId].data).not.toContain(itemPassword);
  expect(before.active_factors).toEqual(['recovery_key']);

  // Nothing offers the replacement until support's unlock opens the warning.
  await navigateInApp(owner, '/security/recovery-notices');
  await owner.getByTestId('recovery-notices').waitFor({ timeout: 30000 });
  await expect(owner.getByTestId('replace-vault-key')).toHaveCount(0);

  openExposureWarning(email);
  await owner.reload();
  await owner.waitForLoadState();
  // The reload dropped the in-memory key, so sign in afresh and go by the app's own link.
  const session = await signIn(browser, email, password);
  await session.getByTestId('vault-exposure-banner').getByRole('link').click({ timeout: 30000 });
  await session.getByTestId('replace-vault-key').waitFor({ timeout: 30000 });
  await expect(session.getByTestId('vault-exposure-warning')).toContainText('can no longer be replaced');
  // Closing the warning would end the chance to replace the key: it takes the password.
  await expect(session.getByTestId('vault-exposure-acknowledge')).toBeDisabled();
  await expect(session.getByTestId('vault-exposure-password')).toBeVisible();

  // A wrong password changes nothing, and is refused in the browser.
  const replaceBodies = [];
  session.on('request', (request) => {
    if (request.url().includes('/wrapped-dek/replace-key/')) replaceBodies.push(request.postData());
  });
  await session.getByLabel('Master password', { exact: true }).fill('not-the-master-password');
  await session.getByRole('button', { name: 'Replace vault key' }).click();
  await expect(session.getByRole('alert')).toContainText('Incorrect password', { timeout: 30000 });
  expect(replaceBodies).toHaveLength(0);
  expect(serverState(email).dek_id).toBe(before.dek_id);

  const oldToken = await session.evaluate(() => localStorage.getItem('accessToken'));
  expect(oldToken).toBeTruthy();

  // Retried like enrolling: the login's own unlock can still be running.
  await expect(async () => {
    await session.getByLabel('Master password', { exact: true }).fill(password);
    await session.getByRole('button', { name: 'Replace vault key' }).click();
    await expect(session.getByTestId('replace-vault-key-done')).toBeVisible({ timeout: 20000 });
  }).toPass({ timeout: 90000 });

  // Only ciphertext left the browser.
  expect(replaceBodies).toHaveLength(1);
  const sent = JSON.parse(replaceBodies[0]);
  expect(Object.keys(sent).sort()).toEqual(['blob', 'dek_id', 'exposed_since', 'login_verifier', 'retired_key']);
  expect(replaceBodies[0]).not.toContain(password);

  const replaced = serverState(email);
  expect(replaced.dek_id).not.toBe(before.dek_id);
  expect(replaced.wrapped).not.toBe(before.wrapped);
  expect(replaced.retired).toEqual([before.dek_id]);
  expect(replaced.active_factors).toEqual([]);
  expect(envelopeKey(replaced.rows[rowId])).toBe(before.dek_id);

  // Every session ended, this one included.
  const status = await session.evaluate(async (token) => (await fetch('/api/auth/recovery-notices/', {
    headers: { Authorization: `Bearer ${token}` },
  })).status, oldToken);
  expect(status).toBe(401);

  // ...and this tab signed itself out, without waiting for a refused request.
  await expect(session.getByTestId('recovery-notices')).toHaveCount(0);
  await expect(session.locator('input[type="password"]').first()).toBeVisible();
  expect(await session.evaluate(() => [
    localStorage.getItem('accessToken'), localStorage.getItem('refreshToken'),
  ])).toEqual([null, null]);

  // The same master password opens the vault: the item reads through the old
  // key, and this sign-in moves it to the new one.
  const fresh = await signIn(browser, email, password);
  await navigateInApp(fresh, '/');
  await expect(fresh.getByTestId('vault-item').filter({ hasText: 'Bank login' })).toBeVisible({ timeout: 30000 });
  await expect(fresh.getByTestId('vault-item').filter({ hasText: 'bank.example.com' })).toBeVisible();
  await expect.poll(() => envelopeKey(serverState(email).rows[rowId]), { timeout: 60000 }).toBe(replaced.dek_id);
  const moved = serverState(email).rows[rowId];
  expect(moved.data).not.toBe(before.rows[rowId].data);
  expect(moved.data).not.toContain(itemPassword);
  expect(moved.updated_at).toBe(before.rows[rowId].updated_at);

  // The warning stays, but the key for this exposure is done.
  await fresh.getByTestId('vault-exposure-banner').getByRole('link').click({ timeout: 30000 });
  await fresh.getByTestId('vault-key-replaced').waitFor({ timeout: 30000 });
  await expect(fresh.getByTestId('replace-vault-key')).toHaveCount(0);
  // Replaced for this warning: closing it now needs no password.
  await expect(fresh.getByTestId('vault-exposure-password')).toHaveCount(0);

  // A new factor wraps the new key.
  const newKey = await enrollRecoveryKey(fresh, password);
  expect(serverState(email).active_factors).toEqual(['recovery_key']);

  // A row sealed under the old key, as a restored backup would bring back, is
  // still readable, and the next sign-in moves it as well.
  restoreRow(rowId, before.rows[rowId].data);
  const afterRestore = await signIn(browser, email, password);
  await navigateInApp(afterRestore, '/');
  await expect(afterRestore.getByTestId('vault-item').filter({ hasText: 'Bank login' })).toBeVisible({ timeout: 30000 });
  await expect.poll(() => envelopeKey(serverState(email).rows[rowId]), { timeout: 60000 }).toBe(replaced.dek_id);

  // Recovering with that factor, while a row is still under the old key: refused
  // for a page that cannot read such a row, and nothing is lost for one that can.
  restoreRow(rowId, before.rows[rowId].data);
  const newPassword = 'NewMasterPw2!';
  const { wrapped } = serverState(email);
  expect(await recoverWithKey(browser, { email, key: newKey, newPassword, oldPage: true })).toBe(409);
  expect(serverState(email).wrapped).toBe(wrapped);
  expect(await recoverWithKey(browser, { email, key: newKey, newPassword })).toBe(200);
  const recovered = await signIn(browser, email, newPassword);
  await navigateInApp(recovered, '/');
  await expect(recovered.getByTestId('vault-item').filter({ hasText: 'Bank login' })).toBeVisible({ timeout: 30000 });
  await expect.poll(() => envelopeKey(serverState(email).rows[rowId]), { timeout: 60000 }).toBe(replaced.dek_id);
});

test('the owner replaces the key after choosing another password in the email reset', async ({ browser }) => {
  test.setTimeout(240000);
  const password = 'TestPassword123!';
  const newPassword = 'AfterTheReset456!';
  const owner = await (await browser.newContext()).newPage();
  const { email } = await signupAndLogin(owner, { baseUrl: BASE_URL, emailPrefix: 'key-reset', password });
  // A factor's enrollment waits for the vault key, so the item below is sealed under it.
  await enrollRecoveryKey(owner, password);
  await navigateInApp(owner, '/');
  await addItem(owner, 'Bank login', 'https://bank.example.com', 'item-secret');
  await expect.poll(() => Object.keys(serverState(email).rows).length, { timeout: 30000 }).toBe(1);
  const before = serverState(email);
  const [rowId] = Object.keys(before.rows);
  expect(envelopeKey(before.rows[rowId])).toBe(before.dek_id);

  openExposureWarning(email);
  const reset = await (await browser.newContext()).newPage();
  await reset.goto(`${BASE_URL}${resetLink(email)}`);
  await reset.fill('#reset-username', email);
  await reset.fill('#reset-password', newPassword);
  await reset.fill('#reset-confirm', newPassword);
  await reset.getByRole('button', { name: 'Reset password' }).click();
  await reset.getByTestId('reset-password-done').waitFor({ timeout: 30000 });
  await expect(reset.getByTestId('reset-replace-key-first')).toContainText('replace your vault key first');

  // The new password signs in but does not open the vault: the form needs both.
  const session = await signIn(browser, email, newPassword);
  await session.getByTestId('vault-exposure-banner').getByRole('link').click({ timeout: 30000 });
  const done = session.getByTestId('replace-vault-key-done');
  const stopped = session.getByRole('alert').filter({ hasText: 'storage blocked' });
  let signOutStopped = false; // a retry would hide it
  await expect(async () => {
    await session.getByLabel('Master password', { exact: true }).fill(newPassword);
    await session.getByLabel(/^Previous master password/).fill(password);
    // A storage failure must not stop the sign-out and its reload.
    await session.evaluate(() => {
      const remove = Storage.prototype.removeItem;
      Storage.prototype.removeItem = function removeItem(key) {
        if (key === 'device_fingerprint') throw new DOMException('storage blocked', 'SecurityError');
        remove.call(this, key);
      };
    });
    await session.getByRole('button', { name: 'Replace vault key' }).click();
    await expect(done.or(stopped).first()).toBeVisible({ timeout: 20000 });
    signOutStopped ||= await stopped.isVisible();
    await expect(done).toBeVisible();
  }).toPass({ timeout: 90000 });
  expect(signOutStopped).toBe(false);
  const replaced = serverState(email);
  expect(replaced.retired).toEqual([before.dek_id]);

  // The new password alone now opens the vault, the old item included.
  const fresh = await signIn(browser, email, newPassword);
  await navigateInApp(fresh, '/');
  await expect(fresh.getByTestId('vault-item').filter({ hasText: 'bank.example.com' })).toBeVisible({ timeout: 30000 });
  await expect.poll(() => envelopeKey(serverState(email).rows[rowId]), { timeout: 60000 }).toBe(replaced.dek_id);
});
