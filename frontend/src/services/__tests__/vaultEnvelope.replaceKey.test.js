/**
 * The decoy guard on replacing the vault key: a decoy session never reaches the
 * real key, and answers any password as a wrong one, after the same key derivation.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import * as argon2 from 'argon2-browser';
import sessionVaultCrypto from '../sessionVaultCrypto';
import sessionVaultCryptoV3, { DEK_UNWRAP_FAILURE_MESSAGE } from '../sessionVaultCryptoV3';
import { replaceVaultKey } from '../vaultEnvelope';

vi.mock('argon2-browser', () => ({ ArgonType: { Argon2id: 2 }, hash: vi.fn() }));
vi.mock('axios', () => ({ default: { get: vi.fn(), put: vi.fn(), post: vi.fn() } }));

describe('replaceVaultKey', () => {
  beforeEach(() => vi.restoreAllMocks());

  it('passes through in a real session', async () => {
    vi.spyOn(sessionVaultCrypto, 'isDecoySession').mockReturnValue(false);
    const replace = vi.spyOn(sessionVaultCryptoV3, 'replaceVaultKey').mockResolvedValue({ dekId: 'new' });
    await expect(replaceVaultKey('pw', 'alice')).resolves.toEqual({ dekId: 'new' });
    expect(replace).toHaveBeenCalledWith('pw', 'alice', undefined, undefined);
  });

  it('neither fetches nor opens the real key in a decoy session, whatever is typed', async () => {
    vi.spyOn(sessionVaultCrypto, 'isDecoySession').mockReturnValue(true);
    vi.mocked(argon2.hash).mockResolvedValue({ hash: new Uint8Array(32) });
    const replace = vi.spyOn(sessionVaultCryptoV3, 'replaceVaultKey');
    const open = vi.spyOn(sessionVaultCryptoV3, 'openKeyToReplace');
    const unwrap = vi.spyOn(window.crypto.subtle, 'unwrapKey');
    await expect(replaceVaultKey('pw', 'alice', 't', 'old')).rejects.toThrow(DEK_UNWRAP_FAILURE_MESSAGE);
    expect(argon2.hash).toHaveBeenCalledTimes(1); // what a wrong password costs a real session
    for (const real of [replace, open, unwrap, axios.get, axios.post]) expect(real).not.toHaveBeenCalled();
  });
});
