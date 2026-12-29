/**
 * Replacing the vault key (`replaceVaultKey`) with real AES-GCM. argon2-browser
 * is mocked as in sessionVaultCryptoV3.verify.test.js. The point of these tests
 * is that nothing sealed under the old key becomes unreadable, across a sign-in,
 * a second replacement and a master-password change.
 */
import { describe, it, expect, beforeAll, beforeEach, vi } from 'vitest';
import axios from 'axios';
import { deriveLoginVerifier } from '../loginVerifier';

vi.mock('argon2-browser', () => ({
  ArgonType: { Argon2id: 2 },
  hash: vi.fn(async ({ pass, salt }) => {
    const enc = new TextEncoder().encode(`${pass}:${salt}`);
    const digest = await crypto.subtle.digest('SHA-256', enc);
    return { hash: new Uint8Array(digest) };
  }),
}));

vi.mock('axios', () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), patch: vi.fn() },
}));

const PASSWORD = 'correct-horse-battery-staple';
const USERNAME = 'alice@example.com';
const FIRST_ID = '11111111-1111-4111-8111-111111111111';
const SECOND_ID = '22222222-2222-4222-8222-222222222222';
const THIRD_ID = '33333333-3333-4333-8333-333333333333';

let v3;
let server;

beforeAll(async () => {
  v3 = (await import('../sessionVaultCryptoV3')).default;
});

async function enroll() {
  vi.mocked(axios.put).mockResolvedValue({ data: { dek_id: FIRST_ID } });
  await v3.enrollWithMasterPassword(PASSWORD);
  server = { blob: vi.mocked(axios.put).mock.calls.at(-1)[1].blob, dek_id: FIRST_ID, retired_keys: [] };
}

// Does what VaultKeyReplaceView does to the row.
async function replace(newId) {
  vi.mocked(axios.post).mockResolvedValueOnce({ data: { dek_id: newId } });
  await v3.replaceVaultKey(PASSWORD, USERNAME);
  const sent = vi.mocked(axios.post).mock.calls.at(-1)[1];
  server = {
    blob: sent.blob,
    dek_id: newId,
    retired_keys: [...server.retired_keys, sent.retired_key],
  };
  return sent;
}

async function signIn() {
  vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: true, ...server } });
  await v3.unlockWithMasterPassword(PASSWORD);
}

describe('a recovery factor built while the key is replaced elsewhere', () => {
  it.each(['enrollRecoveryFactor', 'buildRecoveryFactorEnvelope'])(
    '%s names the key it wrapped, not the one signed in with since',
    async (build) => {
      vi.clearAllMocks();
      v3.clearSessionKey();
      await enroll();
      let answer;
      vi.mocked(axios.get).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
      const pending = v3[build]({ factorType: 'recovery_key', secret: 'KEY', masterPassword: PASSWORD });
      const old = { ...server };
      vi.mocked(axios.get).mockResolvedValueOnce(
        { data: { enrolled: true, blob: old.blob, dek_id: SECOND_ID, retired_keys: [] } });
      await v3.unlockWithMasterPassword(PASSWORD);
      if (build === 'enrollRecoveryFactor') vi.mocked(axios.post).mockResolvedValueOnce({ data: {} });
      answer({ data: { enrolled: true, ...old } });
      const built = await pending;
      expect(built ? built.dekId : vi.mocked(axios.post).mock.calls.at(-1)[1].dek_id).toBe(FIRST_ID);
    },
  );
});

describe('a master-password change while the key is replaced elsewhere', () => {
  it('names the key it wrapped, and leaves the new session alone', async () => {
    vi.clearAllMocks();
    v3.clearSessionKey();
    await enroll();
    let answer;
    vi.mocked(axios.get).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    const pending = v3.changeMasterPassword(PASSWORD, 'another-password', USERNAME);
    const old = { ...server };
    vi.mocked(axios.get).mockResolvedValueOnce(
      { data: { enrolled: true, blob: old.blob, dek_id: SECOND_ID, retired_keys: [] } });
    await v3.unlockWithMasterPassword(PASSWORD);
    answer({ data: { enrolled: true, ...old } });
    await pending;
    expect(vi.mocked(axios.put).mock.calls.at(-1)[1].dek_id).toBe(FIRST_ID);
    await expect(v3.verifyMasterPassword(PASSWORD)).resolves.toBe(true);
  });
});

describe('replaceVaultKey', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    v3.clearSessionKey();
    await enroll();
  });

  it('sends only ciphertext, and never the master password or a raw key', async () => {
    const sent = await replace(SECOND_ID);
    expect(Object.keys(sent).sort()).toEqual(['blob', 'dek_id', 'exposed_since', 'login_verifier', 'retired_key']);
    expect(sent.dek_id).toBe(FIRST_ID);
    expect(sent.retired_key.dek_id).toBe(FIRST_ID);
    expect(sent.retired_key.v).toBe('rdek-1');
    expect(JSON.stringify(sent)).not.toContain(PASSWORD);
  });

  it('wraps a different key from the one it replaces', async () => {
    const sealed = JSON.parse(await v3.encryptItem({ secret: 'old row' }));
    await replace(SECOND_ID);
    await signIn();
    // Labelled as the new key's, so it is the new key that fails to open it.
    await expect(v3.decryptItem(JSON.stringify({ ...sealed, dek_id: SECOND_ID }))).rejects.toThrow();
  });

  it('keeps older items readable when a signed-in session recovers the key it holds', async () => {
    const oldRow = await v3.encryptItem({ secret: 'old row' });
    await replace(SECOND_ID);
    await signIn();
    vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: true, ...server } });
    const { blob } = await v3.buildRecoveryFactorEnvelope({ secret: 'KEY', masterPassword: PASSWORD });

    await v3.unlockWithRecoveryFactor(blob, 'KEY', SECOND_ID);
    await expect(v3.decryptItem(oldRow)).resolves.toEqual({ secret: 'old row' });

    vi.mocked(axios.post).mockResolvedValueOnce({ data: {} });
    await v3.rewrapMasterPasswordFromRecovery({
      factorBlob: blob, recoverySecret: 'KEY', newPassword: 'another-password',
      dekId: SECOND_ID, username: USERNAME, factorType: 'recovery_key',
    });
    await expect(v3.decryptItem(oldRow)).resolves.toEqual({ secret: 'old row' });

    // Another key does not inherit them.
    await v3.unlockWithRecoveryFactor(blob, 'KEY', THIRD_ID);
    expect(v3.hasRetiredKeys()).toBe(false);
  });

  it('replaces the signed-in account\'s key after another account was recovered in the tab', async () => {
    const own = { ...server };
    // Another account's factor, whose key has its own id.
    vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: true, ...own } });
    const { blob } = await v3.buildRecoveryFactorEnvelope({ secret: 'KEY', masterPassword: PASSWORD });
    await v3.unlockWithRecoveryFactor(blob, 'KEY', THIRD_ID);
    vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: true, ...own } });
    const sent = await replace(SECOND_ID);
    expect(sent.dek_id).toBe(FIRST_ID);
  });

  it('leaves the session locked, since the server ended it', async () => {
    await replace(SECOND_ID);
    expect(v3.hasSessionKey()).toBe(false);
  });

  it('opens the same master password after a sign-in', async () => {
    await replace(SECOND_ID);
    await signIn();
    expect(v3.hasSessionKey()).toBe(true);
    expect(v3.getSessionDEKId()).toBe(SECOND_ID);
  });

  it('keeps an item sealed under the old key readable', async () => {
    const sealed = await v3.encryptItem({ secret: 'old row' });
    await replace(SECOND_ID);
    await signIn();
    expect(v3.hasRetiredKeys()).toBe(true);
    expect(await v3.decryptItem(sealed)).toEqual({ secret: 'old row' });
  });

  it('seals new items under the new key', async () => {
    await replace(SECOND_ID);
    await signIn();
    const sealed = JSON.parse(await v3.encryptItem({ secret: 'new row' }));
    expect(sealed.dek_id).toBe(SECOND_ID);
  });

  it('reads through two replacements', async () => {
    const first = await v3.encryptItem({ secret: 'first' });
    await replace(SECOND_ID);
    await signIn();
    const second = await v3.encryptItem({ secret: 'second' });
    await replace(THIRD_ID);
    await signIn();
    expect(await v3.decryptItem(first)).toEqual({ secret: 'first' });
    expect(await v3.decryptItem(second)).toEqual({ secret: 'second' });
  });

  it('survives a master-password change after the replacement', async () => {
    const sealed = await v3.encryptItem({ secret: 'old row' });
    await replace(SECOND_ID);
    await signIn();
    vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: true, ...server } });
    vi.mocked(axios.put).mockResolvedValue({ data: { dek_id: SECOND_ID } });
    await v3.changeMasterPassword(PASSWORD, 'a-new-master-password', USERNAME);
    const blob = vi.mocked(axios.put).mock.calls.at(-1)[1].blob;
    v3.clearSessionKey();
    vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: true, ...server, blob } });
    await v3.unlockWithMasterPassword('a-new-master-password');
    expect(await v3.decryptItem(sealed)).toEqual({ secret: 'old row' });
  });

  it('changes nothing on a wrong password', async () => {
    await expect(v3.replaceVaultKey('wrong', USERNAME)).rejects.toThrow('Incorrect password');
    expect(axios.post).not.toHaveBeenCalled();
    expect(v3.hasSessionKey()).toBe(true);
  });

  it('keeps the session when the server refuses, so nothing is lost', async () => {
    const sealed = await v3.encryptItem({ secret: 'row' });
    vi.mocked(axios.post).mockRejectedValueOnce(Object.assign(new Error('403'), { response: { status: 403 } }));
    await expect(v3.replaceVaultKey(PASSWORD, USERNAME)).rejects.toThrow('403');
    expect(await v3.decryptItem(sealed)).toEqual({ secret: 'row' });
  });

  it('gives up after a deadline, says the outcome is unknown and stops using the key', async () => {
    vi.mocked(axios.post).mockRejectedValueOnce(Object.assign(new Error('timeout'), { code: 'ECONNABORTED' }));
    await expect(v3.replaceVaultKey(PASSWORD, USERNAME)).rejects.toThrow('may already have been replaced');
    expect(vi.mocked(axios.post).mock.calls.at(-1)[2]).toMatchObject({ timeout: 60000 });
    expect(v3.hasSessionKey()).toBe(false);
  });

  it('sends the warning it answers', async () => {
    vi.mocked(axios.post).mockResolvedValueOnce({ data: { dek_id: SECOND_ID } });
    await v3.replaceVaultKey(PASSWORD, USERNAME, '2026-11-01T10:00:00Z');
    expect(vi.mocked(axios.post).mock.calls.at(-1)[1].exposed_since).toBe('2026-11-01T10:00:00Z');
  });

  it('treats a gateway error as an unknown outcome: the server may have committed', async () => {
    vi.mocked(axios.post).mockRejectedValueOnce(Object.assign(new Error('502'), { response: { status: 502 } }));
    await expect(v3.replaceVaultKey(PASSWORD, USERNAME)).rejects.toThrow('may already have been replaced');
    expect(v3.hasSessionKey()).toBe(false);
  });

  it('gives up at the deadline even while a token refresh holds the request, and stops its retry', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      vi.mocked(axios.post).mockReturnValueOnce(new Promise(() => {})); // a 401 waiting on a refresh
      const pending = expect(v3.replaceVaultKey(PASSWORD, USERNAME)).rejects.toThrow('may already have been replaced');
      await vi.waitFor(() => expect(vi.mocked(axios.post).mock.calls.at(-1)?.[0]).toContain('replace'));
      const { signal } = vi.mocked(axios.post).mock.calls.at(-1)[2];
      expect(signal.aborted).toBe(false);
      await vi.advanceTimersByTimeAsync(60000);
      await pending;
      expect(signal.aborted).toBe(true); // the retry reuses this config, so it is cancelled unsent
      expect(v3.hasSessionKey()).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('treats a dropped connection as an unknown outcome too', async () => {
    vi.mocked(axios.post).mockRejectedValueOnce(Object.assign(new Error('Network Error'), { code: 'ERR_NETWORK' }));
    await expect(v3.replaceVaultKey(PASSWORD, USERNAME)).rejects.toThrow('may already have been replaced');
    expect(v3.hasSessionKey()).toBe(false);
  });

  it('sends nothing if the session changed before the request', async () => {
    const pending = v3.replaceVaultKey(PASSWORD, USERNAME);
    v3.clearSessionKey(); // signed out...
    await signIn(); // ...and in again, before the request was sent
    await expect(pending).rejects.toThrow('Nothing was replaced');
    expect(axios.post).not.toHaveBeenCalled();
    expect(v3.hasSessionKey()).toBe(true);
  });

  it('does not retry a refused request on a session signed in since', async () => {
    let refused;
    const sends = [];
    vi.mocked(axios.post).mockImplementationOnce(async (_url, body, config) => {
      // As axios does on every send, the retry after a refresh included.
      const send = () => sends.push(config.transformRequest.reduce((data, fn) => fn(data), body));
      send();
      await new Promise((resolve) => { refused = resolve; });
      return send();
    });
    const pending = v3.replaceVaultKey(PASSWORD, USERNAME);
    await vi.waitFor(() => expect(refused).toBeTypeOf('function'));
    v3.clearSessionKey(); // signed out...
    await signIn(); // ...and in again, before the 401 arrives
    refused();
    await expect(pending).rejects.toThrow('Nothing was replaced');
    expect(sends).toHaveLength(1);
    expect(v3.hasSessionKey()).toBe(true);
  });

  it('leaves a session signed in meanwhile alone', async () => {
    let answer;
    vi.mocked(axios.post).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    const pending = v3.replaceVaultKey(PASSWORD, USERNAME);
    await vi.waitFor(() => expect(axios.post).toHaveBeenCalled());
    v3.clearSessionKey(); // signed out...
    await signIn(); // ...and in again
    answer({ data: { dek_id: SECOND_ID } });
    await expect(pending).resolves.toEqual({ dekId: SECOND_ID, current: false });
    expect(v3.hasSessionKey()).toBe(true);
  });

  it('replaces the key after a reload with the password alone', async () => {
    v3.clearSessionKey(); // a reload keeps no key
    vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: true, ...server } });
    await replace(SECOND_ID);
    await signIn();
    expect(v3.getSessionDEKId()).toBe(SECOND_ID);
  });

  it('says which session the server ended', async () => {
    vi.mocked(axios.post).mockResolvedValueOnce(
      { data: { dek_id: SECOND_ID }, config: { headers: { Authorization: 'Bearer mine' } } });
    await expect(v3.replaceVaultKey(PASSWORD, USERNAME)).resolves.toMatchObject({ sentWith: 'Bearer mine' });
  });

  it('installs nothing from a sign-in another one has replaced', async () => {
    const mine = { data: { enrolled: true, ...server } };
    v3.clearSessionKey();
    for (const password of [PASSWORD, 'wrong']) {
      let answer;
      vi.mocked(axios.get).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
      const stale = v3.unlockWithMasterPassword(password);
      v3.clearSessionKey(); // signed out while the request was out...
      vi.mocked(axios.get).mockResolvedValueOnce(mine);
      await expect(v3.unlockWithMasterPassword('after-reset')).rejects.toThrow('Incorrect password'); // ...and in again
      answer({ data: { ...mine.data, dek_id: THIRD_ID, blob: { ...server.blob, salt: 'AAAA' } } });
      await expect(stale).rejects.toThrow('session changed');
      expect(v3.hasSessionKey()).toBe(false);
      // The envelope kept for the replace form is still the current session's.
      const key = await v3.openKeyToReplace('after-reset', PASSWORD);
      expect(key.dekId).toBe(FIRST_ID);
    }

    // Signed out during the unwrap instead: a wrong password is not reported either.
    for (const password of [PASSWORD, 'wrong']) {
      vi.mocked(axios.get).mockResolvedValueOnce(mine);
      const stale = v3.unlockWithMasterPassword(password);
      const unwrap = vi.spyOn(window.crypto.subtle, 'unwrapKey')
        .mockImplementationOnce(async (...args) => {
          v3.clearSessionKey();
          unwrap.mockRestore();
          return window.crypto.subtle.unwrapKey(...args);
        });
      await expect(stale).rejects.toThrow('session changed');
      expect(v3.hasSessionKey()).toBe(false);
    }
  });

  it('enrolls nobody else after a sign-out', async () => {
    vi.mocked(axios.put).mockClear();
    const stale = v3.enrollWithMasterPassword(PASSWORD);
    v3.clearSessionKey();
    await expect(stale).rejects.toThrow('session changed');
    expect(axios.put).not.toHaveBeenCalled();
  });

  it('refuses for an account with no vault key', async () => {
    v3.clearSessionKey();
    vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: false } });
    await expect(v3.replaceVaultKey(PASSWORD, USERNAME)).rejects.toThrow('Vault is locked.');
  });

  it('replaces a key still under the password from before an email reset', async () => {
    const sealed = await v3.encryptItem({ secret: 'old row' });
    // Signed in with the new password, which does not open the vault.
    v3.clearSessionKey();
    vi.mocked(axios.get).mockClear();
    vi.mocked(axios.get).mockResolvedValueOnce({ data: { enrolled: true, ...server } });
    await expect(v3.unlockWithMasterPassword('after-reset')).rejects.toThrow('Incorrect password');
    await expect(v3.replaceVaultKey('after-reset', USERNAME, 't', 'wrong')).rejects.toThrow('Incorrect password');
    expect(axios.post).not.toHaveBeenCalled();

    vi.mocked(axios.post).mockResolvedValueOnce({ data: { dek_id: SECOND_ID } });
    await v3.replaceVaultKey('after-reset', USERNAME, 't', PASSWORD);
    // The server gives the key out three times an hour: a typo must not use up a sign-in.
    expect(axios.get).toHaveBeenCalledTimes(1);
    const sent = vi.mocked(axios.post).mock.calls.at(-1)[1];
    expect(sent.dek_id).toBe(FIRST_ID);
    expect(sent.login_verifier).toBe(await deriveLoginVerifier('after-reset', USERNAME));
    expect(JSON.stringify(sent)).not.toContain(PASSWORD);
    expect(JSON.stringify(sent)).not.toContain('after-reset');

    // From now on the sign-in password opens the vault, old items included.
    vi.mocked(axios.get).mockResolvedValueOnce(
      { data: { enrolled: true, blob: sent.blob, dek_id: SECOND_ID, retired_keys: [sent.retired_key] } });
    await v3.unlockWithMasterPassword('after-reset');
    expect(await v3.decryptItem(sealed)).toEqual({ secret: 'old row' });
  });

  it('reads as stale, not as an error, for a key it has no record of', async () => {
    const sealed = JSON.parse(await v3.encryptItem({ secret: 'row' }));
    sealed.dek_id = THIRD_ID;
    expect(await v3.decryptItem(JSON.stringify(sealed))).toEqual({ _staleDek: true });
  });

  it('reads an item that names no key, whichever key sealed it', async () => {
    const unlabelled = async (secret) => {
      const { dek_id: _id, ...rest } = JSON.parse(await v3.encryptItem({ secret }));
      return JSON.stringify(rest);
    };
    const first = await unlabelled('first');
    await replace(SECOND_ID);
    await signIn();
    const second = await unlabelled('second');
    await replace(THIRD_ID);
    await signIn();
    const third = await unlabelled('third');
    expect(await v3.decryptItem(first)).toEqual({ secret: 'first' });
    expect(await v3.decryptItem(second)).toEqual({ secret: 'second' });
    expect(await v3.decryptItem(third)).toEqual({ secret: 'third' });
    const damaged = JSON.stringify({ ...JSON.parse(first), ct: btoa('nope'.repeat(8)) });
    await expect(v3.decryptItem(damaged)).rejects.toThrow();
  });

  it('reads as stale when a retired key entry is damaged', async () => {
    const sealed = await v3.encryptItem({ secret: 'row' });
    await replace(SECOND_ID);
    server.retired_keys[0] = { ...server.retired_keys[0], wrapped: btoa('x'.repeat(48)) };
    await signIn();
    expect(await v3.decryptItem(sealed)).toEqual({ _staleDek: true });
  });

  it('forgets retired keys on lock', async () => {
    const sealed = await v3.encryptItem({ secret: 'row' });
    await replace(SECOND_ID);
    await signIn();
    await v3.decryptItem(sealed);
    v3.clearSessionKey();
    expect(v3.hasRetiredKeys()).toBe(false);
    await expect(v3.decryptItem(sealed)).rejects.toThrow('Vault is locked.');
  });
});

describe('re-encrypting rows at sign-in', () => {
  let migrate;

  beforeAll(async () => {
    ({ migrateRemainingV2Items: migrate } = await import('../legacyVaultMigration'));
  });

  beforeEach(async () => {
    vi.clearAllMocks();
    v3.clearSessionKey();
    await enroll();
  });

  // Answers the vault list (empty) and the stale-row pages.
  function serve(pages) {
    let page = 0;
    vi.mocked(axios.get).mockImplementation(async (url) => {
      if (url === '/api/vault/') return { data: { results: [], next: null } };
      const data = pages[page] || { items: [], next: null };
      page += 1;
      return { data };
    });
  }

  it('moves a stale row to the current key and keeps its contents', async () => {
    const sealed = await v3.encryptItem({ secret: 'old row' });
    await replace(SECOND_ID);
    await signIn();
    serve([{ items: [{ id: 'a', updated_at: 't', encrypted_data: sealed }], next: null }]);
    vi.mocked(axios.post).mockResolvedValueOnce({ data: { rewritten: 1 } });
    const result = await migrate();
    expect(result.migratedCount).toBe(1);
    const row = vi.mocked(axios.post).mock.calls.at(-1)[1].items[0];
    expect(row.id).toBe('a');
    expect(row.updated_at).toBe('t');
    expect(JSON.parse(row.encrypted_data).dek_id).toBe(SECOND_ID);
    expect(await v3.decryptItem(row.encrypted_data)).toEqual({ secret: 'old row' });
  });

  it('moves a row that names no key, and labels it', async () => {
    const { dek_id: _id, ...rest } = JSON.parse(await v3.encryptItem({ secret: 'old row' }));
    await replace(SECOND_ID);
    await signIn();
    serve([{ items: [{ id: 'a', updated_at: 't', encrypted_data: JSON.stringify(rest) }], next: null }]);
    vi.mocked(axios.post).mockResolvedValueOnce({ data: { rewritten: 1 } });
    expect((await migrate()).migratedCount).toBe(1);
    const row = vi.mocked(axios.post).mock.calls.at(-1)[1].items[0];
    expect(JSON.parse(row.encrypted_data).dek_id).toBe(SECOND_ID);
    expect(await v3.decryptItem(row.encrypted_data)).toEqual({ secret: 'old row' });
  });

  it('still moves stale rows when the vault list fails', async () => {
    const sealed = await v3.encryptItem({ secret: 'old row' });
    await replace(SECOND_ID);
    await signIn();
    serve([{ items: [{ id: 'a', updated_at: 't', encrypted_data: sealed }], next: null }]);
    const answer = vi.mocked(axios.get).getMockImplementation();
    vi.mocked(axios.get).mockImplementation(async (url) => {
      if (url === '/api/vault/') throw new Error('500');
      return answer(url);
    });
    vi.mocked(axios.post).mockResolvedValueOnce({ data: { rewritten: 1 } });
    expect(await migrate()).toEqual({ migratedCount: 1, totalCount: 0 });
  });

  it('tells the server that it reads retired keys whenever it asks for the vault key', async () => {
    vi.mocked(axios.get).mockClear();
    await signIn();
    expect(axios.get).toHaveBeenCalledWith(
      '/api/auth/vault/wrapped-dek/', { params: { retired_keys: 1 } });
  });

  it('gives back nothing from a read that outlives its session', async () => {
    const old = await v3.encryptItem({ secret: 'old' });
    await replace(SECOND_ID);
    await signIn();
    const read = v3.decryptItem(old);
    v3.clearSessionKey();
    await expect(read).rejects.toThrow('Vault is locked.');
  });

  it('leaves an unreadable row alone and carries on', async () => {
    const good = await v3.encryptItem({ secret: 'good' });
    await replace(SECOND_ID);
    await signIn();
    const damaged = JSON.stringify({ ...JSON.parse(good), ct: btoa('nope'.repeat(8)) });
    const unknown = JSON.stringify({ ...JSON.parse(good), dek_id: THIRD_ID });
    serve([{
      items: [
        { id: 'damaged', updated_at: 't', encrypted_data: damaged },
        { id: 'unknown', updated_at: 't', encrypted_data: unknown },
        { id: 'good', updated_at: 't', encrypted_data: good },
      ],
      next: null,
    }]);
    vi.mocked(axios.post).mockResolvedValueOnce({ data: { rewritten: 1 } });
    await migrate();
    const { items } = vi.mocked(axios.post).mock.calls.at(-1)[1];
    expect(items.map((i) => i.id)).toEqual(['good']);
  });

  it('never writes an empty item back over an envelope it cannot parse', async () => {
    await replace(SECOND_ID);
    await signIn();
    serve([{ items: [{ id: 'bad', updated_at: 't', encrypted_data: 'not json "v":"svc-gcm-2"' }], next: null }]);
    await migrate();
    expect(axios.post).toHaveBeenCalledTimes(1); // only the replacement itself
  });

  it('follows pages by cursor from a random row, then from the start back to it', async () => {
    await replace(SECOND_ID);
    await signIn();
    const start = '80000000-0000-4000-8000-000000000000';
    vi.spyOn(crypto, 'randomUUID').mockReturnValueOnce(start);
    const before = '40000000-0000-4000-8000-000000000000';
    const past = 'c0000000-0000-4000-8000-000000000000';
    serve([
      { items: [], next: past }, { items: [], next: null },
      { items: [], next: before }, { items: [], next: past }, { items: [], next: null },
    ]);
    await migrate();
    const stale = vi.mocked(axios.get).mock.calls.filter(([url]) => url.endsWith('/stale-items/'));
    expect(stale.map(([, opts]) => opts.params)).toEqual([
      { after: start }, { after: past }, {}, { after: before },
    ]);
  });

  it('survives a throttled server, leaving the rest for the next sign-in', async () => {
    await replace(SECOND_ID);
    await signIn();
    vi.mocked(axios.get).mockImplementation(async (url) => {
      if (url === '/api/vault/') return { data: { results: [], next: null } };
      throw new Error('429');
    });
    await expect(migrate()).resolves.toEqual({ migratedCount: 0, totalCount: 0 });
  });

  it('asks nothing for an account that never replaced its key', async () => {
    serve([]);
    await migrate();
    expect(vi.mocked(axios.get).mock.calls.map(([url]) => url)).toEqual(['/api/vault/']);
  });
});
