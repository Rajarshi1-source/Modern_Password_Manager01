/**
 * sessionVaultCryptoV3.js — wrapped-DEK crypto for the Layered Recovery Mesh.
 *
 *   1. A random 256-bit DEK is generated at enrollment and persists
 *      across master-password rotations.
 *   2. The DEK is wrapped under a KEK derived from the master password
 *      via Argon2id; only the resulting envelope (ciphertext) is sent
 *      to the server.
 *   3. Login = fetch wrapped blob, derive KEK, unwrap DEK in-memory.
 *   4. Master-password change = re-wrap the SAME DEK under a new KEK.
 *      Vault items are untouched.
 *   5. Recovery factors = wrap the DEK under additional KEKs (recovery
 *      key, social-mesh seed, time-lock seed). Recovery uses any of
 *      those KEKs to retrieve the DEK.
 *   6. After a recovery compromise `replaceVaultKey` swaps in a new DEK. The old
 *      one is kept encrypted under the new one (`retired_keys`), so items and
 *      backups still sealed under it stay readable until they are re-encrypted.
 *
 * ZK invariant: master password, recovery key, and unwrapped DEK never
 * leave the browser. Only the envelope (with `wrapped`, `iv`, `salt`)
 * is ever sent to the server.
 *
 * Lives ALONGSIDE the existing v2 `sessionVaultCrypto.js`. Unit 15
 * wires the live signup/login path through here.
 */
import * as argon2 from 'argon2-browser';
import axios from 'axios';
import { deriveAuthHash, deriveLoginVerifier } from './loginVerifier';

const BLOB_VERSION = 'wdek-1';
const PAYLOAD_VERSION = 'svc-gcm-2';
// Exported (not just used below) so a caller of `unlockWithMasterPassword` can
// tell a genuine wrong-password/corrupted-blob failure apart from anything
// else that can reject the same promise (a network error, a 5xx) WITHOUT
// re-deriving or duplicating this literal at the call site -- see App.jsx's
// login flow, where only this specific failure is worth surfacing to the user
// (anything else is transient and self-heals next login).
export const DEK_UNWRAP_FAILURE_MESSAGE = 'Incorrect password or corrupted vault key.';
// OWASP-2024-aligned interactive Argon2id params (matches the medium
// preset in `secureVaultCrypto.js`).
const DEFAULT_KDF = { t: 3, m: 65536, p: 2 };

// `wrapDEK` below always produces exactly these byte lengths: a fresh
// 96-bit GCM IV, and (32-byte AES-256 raw key + 16-byte GCM tag) for the
// wrapped DEK. Used by `unwrapDEK` to reject a malformed SERVER envelope
// before it reaches `unwrapKey` -- see the comment there.
const WRAPPED_DEK_IV_BYTES = 12;
const WRAPPED_DEK_KEY_BYTES = 32 + 16; // AES-256 raw key + AES-GCM tag

const WRAPPED_DEK_URL = '/api/auth/vault/wrapped-dek/';
// Says this build reads items under a replaced key. Once a key was replaced, the
// server gives the vault key to no build that does not say so.
const READS_RETIRED_KEYS = { params: { retired_keys: 1 } };
// Anonymous post-recovery rotation endpoint. The recovery pages run
// while the user is NOT yet authenticated (they forgot the master
// password), so they cannot PUT to the IsAuthenticated WRAPPED_DEK_URL.
// This endpoint accepts (username, factor_type, dek_id, blob) and
// authorizes the rotation through possession of dek_id obtained via
// the `recovery-factors/lookup/` endpoint.
const WRAPPED_DEK_RECOVER_ROTATE_URL = '/api/auth/vault/wrapped-dek/recover-rotate/';
const RECOVERY_FACTORS_URL = '/api/auth/vault/recovery-factors/';
const REPLACE_KEY_URL = '/api/auth/vault/wrapped-dek/replace-key/';
// The server's part is one password check and a few writes.
const REPLACE_KEY_TIMEOUT_MS = 60000;
const RETIRED_KEY_VERSION = 'rdek-1';

let sessionDEK = null; // CryptoKey, non-extractable
let sessionDEKId = null; // UUID string from server
// The wrapped-DEK envelope currently in force for this session, kept so
// `verifyMasterPassword` can re-attempt the unwrap WITHOUT a network call.
// Not a secret: it is ciphertext, it is exactly what the server already
// stores, and the ZK invariant is about the DEK/master password never
// leaving the browser, not the envelope. Caching it is what makes
// verification free -- `WRAPPED_DEK_URL` is served by a view throttled at
// 3 requests/hour/user (RecoveryThrottle), a budget login already spends
// one of, so a verify-by-GET would starve the NEXT login's unlock.
let sessionWrappedBlob = null;
// The last envelope fetched while the vault stayed locked (`{blob, dek_id}`, also
// ciphertext), so `openKeyToReplace` can try another password on it without
// spending the next sign-in's share of that same budget.
let lockedEnvelope = null;
// Replaced DEKs, oldest first, each encrypted under the one that replaced it.
// Independent of the master password and of every recovery factor, so neither
// a password change nor a recovery can lose them. Opened on first need.
let sessionRetiredKeys = [];
let retiredKeyCache = new Map();
// Moves on whenever a session key is installed or cleared, so work started for
// one session can tell that another has taken its place.
let sessionGeneration = 0;

// ─── Encoding helpers ───────────────────────────────────────────────
const toB64 = (b) => {
  const a = b instanceof Uint8Array ? b : new Uint8Array(b);
  let s = '';
  for (let i = 0; i < a.byteLength; i++) s += String.fromCharCode(a[i]);
  return btoa(s);
};
const fromB64 = (s) => {
  const bin = atob(s);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
};
const randomBytes = (n) => window.crypto.getRandomValues(new Uint8Array(n));
const toHex = (a) => Array.from(a, (b) => b.toString(16).padStart(2, '0')).join('');

// ─── KEK derivation (Argon2id) ─────────────────────────────────────
async function deriveKEK(secret, saltBytes, params = DEFAULT_KDF) {
  const result = await argon2.hash({
    pass: secret,
    salt: toHex(saltBytes),
    type: argon2.ArgonType.Argon2id,
    time: params.t,
    mem: params.m,
    parallelism: params.p,
    hashLen: 32,
  });
  return window.crypto.subtle.importKey(
    'raw',
    result.hash,
    { name: 'AES-GCM', length: 256 },
    false,
    ['wrapKey', 'unwrapKey'],
  );
}

// ─── Wrap / unwrap a DEK under a KEK ───────────────────────────────
async function wrapDEK(dekExtractable, kek, params, saltBytes) {
  const iv = randomBytes(12);
  const wrapped = await window.crypto.subtle.wrapKey(
    'raw',
    dekExtractable,
    kek,
    { name: 'AES-GCM', iv },
  );
  return {
    v: BLOB_VERSION,
    kdf: 'argon2id',
    kdf_params: params,
    salt: toB64(saltBytes),
    iv: toB64(iv),
    wrapped: toB64(new Uint8Array(wrapped)),
  };
}

async function unwrapDEK(blob, secret, { extractable = false } = {}) {
  if (!blob || blob.v !== BLOB_VERSION) {
    throw new Error('Unsupported wrapped-DEK version.');
  }
  const saltBytes = fromB64(blob.salt);
  const kek = await deriveKEK(secret, saltBytes, blob.kdf_params || DEFAULT_KDF);
  // Decoded OUTSIDE the try/catch below, matching how `blob.salt` above is
  // already handled: a malformed field here is a corrupt/malformed SERVER
  // RESPONSE, not a password/KEK mismatch, and must not be relabeled as
  // DEK_UNWRAP_FAILURE_MESSAGE -- classifyV3UnlockError (vaultV3UnlockClassifier.js)
  // treats that exact message as a genuine desync worth a persistent
  // "sign out and recover" prompt, while this module's own docstring already
  // says a malformed response should fall through to the transient bucket
  // instead. Only `unwrapKey` itself -- the actual AES-GCM authentication
  // step -- belongs inside the catch.
  const wrappedBytes = fromB64(blob.wrapped);
  const ivBytes = fromB64(blob.iv);
  // Length-checked too, for the same reason as the decode above: a
  // valid-Base64 but wrong-length field (e.g. a 1-byte IV) still reaches
  // `unwrapKey` and throws the SAME generic OperationError as a genuine
  // wrong password -- confirmed empirically (a 1-byte IV and a 4-byte
  // wrapped value both throw `OperationError`, indistinguishable from a
  // wrong-KEK failure by error shape alone) -- so leaving this check out
  // would let the catch below relabel it DEK_UNWRAP_FAILURE_MESSAGE too.
  if (ivBytes.length !== WRAPPED_DEK_IV_BYTES || wrappedBytes.length !== WRAPPED_DEK_KEY_BYTES) {
    throw new Error('Malformed wrapped-DEK envelope from server.');
  }
  try {
    return await window.crypto.subtle.unwrapKey(
      'raw',
      wrappedBytes,
      kek,
      { name: 'AES-GCM', iv: ivBytes },
      { name: 'AES-GCM', length: 256 },
      extractable,
      ['encrypt', 'decrypt'],
    );
  } catch {
    // Wrong secret or corrupted wrapped-key ciphertext -- AES-GCM raises the
    // same OperationError either way. Generic message by design.
    throw new Error(DEK_UNWRAP_FAILURE_MESSAGE);
  }
}

/**
 * Compute the proof-of-secret-knowledge that gates the anonymous
 * recovery rotation endpoint.
 *
 *   auth_hash = SHA-256("rotation-auth-v1:" + recoverySecret)
 *
 * Stored on the factor row at enrollment, recomputed at rotation.
 * The server never disclosed via ``recovery-factors/lookup/``, so
 * an attacker who only hit lookup has the wrapped blob and dek_id
 * but cannot produce a matching auth_hash and is therefore unable
 * to rotate the user's master-wrapped row.
 *
 * @param {string} recoverySecret
 * @returns {Promise<string>} 64-char lowercase hex.
 */
async function computeAuthHash(recoverySecret) {
  const enc = new TextEncoder().encode(`rotation-auth-v1:${recoverySecret}`);
  const buf = await window.crypto.subtle.digest('SHA-256', enc);
  return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, '0')).join('');
}

const retiredKeyAad = (dekId) => new TextEncoder().encode(`retired-dek-v1|${dekId}`);

async function sealRetiredKey(replacementDek, retiredDekX, dekId) {
  const iv = randomBytes(12);
  const raw = await window.crypto.subtle.exportKey('raw', retiredDekX);
  const wrapped = await window.crypto.subtle.encrypt(
    { name: 'AES-GCM', iv, additionalData: retiredKeyAad(dekId) },
    replacementDek,
    raw,
  );
  new Uint8Array(raw).fill(0);
  return {
    v: RETIRED_KEY_VERSION,
    dek_id: dekId,
    iv: toB64(iv),
    wrapped: toB64(new Uint8Array(wrapped)),
  };
}

async function openRetiredKey(entry, replacementDek) {
  const raw = await window.crypto.subtle.decrypt(
    { name: 'AES-GCM', iv: fromB64(entry.iv), additionalData: retiredKeyAad(entry.dek_id) },
    replacementDek,
    fromB64(entry.wrapped),
  );
  const key = await window.crypto.subtle.importKey(
    'raw',
    raw,
    { name: 'AES-GCM', length: 256 },
    false,
    ['encrypt', 'decrypt'],
  );
  new Uint8Array(raw).fill(0);
  return key;
}

// The replaced DEK with this id, walking back from the current one, or null.
async function retiredKeyFor(dekId) {
  const cache = retiredKeyCache; // a lock during the walk replaces the live map
  if (cache.has(dekId)) return cache.get(dekId);
  let key = sessionDEK;
  try {
    for (let i = sessionRetiredKeys.length - 1; i >= 0; i -= 1) {
      const entry = sessionRetiredKeys[i];
      // eslint-disable-next-line no-await-in-loop -- each key opens the next
      key = await openRetiredKey(entry, key);
      cache.set(entry.dek_id, key);
      if (entry.dek_id === dekId) return key;
    }
  } catch {
    return null; // a damaged entry: the item reads as stale, and nothing is lost
  }
  return null;
}

// Opens an envelope that names no key with the replaced DEKs, newest first, or null.
async function decryptWithRetiredKeys(params, ct) {
  const retired = sessionRetiredKeys; // a lock during the walk replaces the live list
  for (let i = retired.length - 1; i >= 0; i -= 1) {
    const key = await retiredKeyFor(retired[i].dek_id);
    try {
      if (key) return await window.crypto.subtle.decrypt(params, key, ct);
    } catch {
      // Not this one's.
    }
  }
  return null;
}

async function reimportNonExtractable(extractableKey) {
  const raw = await window.crypto.subtle.exportKey('raw', extractableKey);
  return window.crypto.subtle.importKey(
    'raw',
    raw,
    { name: 'AES-GCM', length: 256 },
    false,
    ['encrypt', 'decrypt'],
  );
}

// Before a recovered DEK is installed: a signed-in session that recovers the key it
// already holds keeps the replaced keys, which are sealed under it. Another key
// cannot open them, and gets its own at the next sign-in. The envelope goes with them:
// it holds the previous key, and must not be paired with the new one's id.
function dropStateOfOtherDEK(dekId) {
  if (dekId === sessionDEKId) return;
  sessionWrappedBlob = null;
  sessionRetiredKeys = [];
  retiredKeyCache = new Map();
}

// A check for work that spans awaits: throws once the session it began in was
// signed out or replaced, so its result is not installed into the next one.
function requireSameSession() {
  const generation = sessionGeneration;
  return () => {
    if (generation !== sessionGeneration) throw new Error('The session changed while the vault was opening.');
  };
}

// ─── Public API: enrollment / login / change-password ─────────────

export async function enrollWithMasterPassword(masterPassword) {
  const checkSession = requireSameSession();
  const dek = await window.crypto.subtle.generateKey(
    { name: 'AES-GCM', length: 256 },
    true, // extractable for wrapKey
    ['encrypt', 'decrypt'],
  );
  const saltBytes = randomBytes(16);
  const kek = await deriveKEK(masterPassword, saltBytes);
  const blob = await wrapDEK(dek, kek, DEFAULT_KDF, saltBytes);
  checkSession(); // this would enroll whoever is signed in now
  const { data } = await axios.put(WRAPPED_DEK_URL, { blob });
  // Re-import as non-extractable; nothing references the original
  // extractable handle after this point.
  const sealedDek = await reimportNonExtractable(dek);
  checkSession();
  sessionDEK = sealedDek;
  sessionDEKId = data.dek_id;
  sessionWrappedBlob = blob;
  sessionRetiredKeys = [];
  retiredKeyCache = new Map();
  sessionGeneration += 1;
  return { dekId: sessionDEKId };
}

export async function unlockWithMasterPassword(masterPassword) {
  const checkSession = requireSameSession();
  lockedEnvelope = null; // may be another account's, if this request fails
  const { data } = await axios.get(WRAPPED_DEK_URL, READS_RETIRED_KEYS);
  checkSession();
  if (!data.enrolled) {
    throw new Error('NOT_ENROLLED');
  }
  lockedEnvelope = data;
  // Also when the unwrap fails: a wrong password is then not this session's news.
  const dek = await unwrapDEK(data.blob, masterPassword, { extractable: false }).finally(checkSession);
  sessionDEK = dek;
  sessionDEKId = data.dek_id;
  sessionWrappedBlob = data.blob;
  sessionRetiredKeys = Array.isArray(data.retired_keys) ? data.retired_keys : [];
  retiredKeyCache = new Map();
  sessionGeneration += 1;
  return { dekId: sessionDEKId };
}

/**
 * Re-wrap the same DEK under `newPassword`. Changes the vault only, not the
 * password sign-in checks (`change_master` does that).
 *
 * The server asks for proof of the password sign-in checks now, so that a stolen
 * session cannot overwrite the envelope. That is `oldPassword`, except after an
 * email reset, which has already moved sign-in to another: pass it as
 * `signInPassword` then.
 *
 * @param {string} oldPassword - The one the vault opens with now.
 * @param {string} newPassword
 * @param {string} username - Account name the login verifier is derived from.
 * @param {string} [signInPassword]
 */
export async function changeMasterPassword(
  oldPassword, newPassword, username, signInPassword = oldPassword,
) {
  if (!sessionDEK) throw new Error('Vault is locked.');
  const { data } = await axios.get(WRAPPED_DEK_URL, READS_RETIRED_KEYS);
  const dekX = await unwrapDEK(data.blob, oldPassword, { extractable: true });
  const saltBytes = randomBytes(16);
  const kek = await deriveKEK(newPassword, saltBytes);
  const blob = await wrapDEK(dekX, kek, DEFAULT_KDF, saltBytes);
  const loginVerifier = await deriveLoginVerifier(signInPassword, username);
  // The id that came with the key wrapped here: the session's may have changed since.
  await axios.put(WRAPPED_DEK_URL, { blob, dek_id: data.dek_id, login_verifier: loginVerifier });
  // Refresh AFTER the PUT succeeds, so a failed rotation leaves the cache
  // describing the password that is still in force. Skipping this would
  // make `verifyMasterPassword` keep accepting the OLD password and reject
  // the new one -- a worse bug than the unverified derivation it exists to
  // close. Only while the session still holds the key this envelope wraps.
  if (sessionDEKId === data.dek_id) sessionWrappedBlob = blob;
}

/**
 * The current DEK, extractable, and its id. An email reset changes only the sign-in
 * password, so after one the vault may still open with `previousPassword`. This
 * session could not open it at sign-in, or was reloaded since, so it may have to
 * fetch the envelope: once, whatever is typed.
 */
export async function openKeyToReplace(masterPassword, previousPassword) {
  let blob = sessionWrappedBlob;
  let dekId = sessionDEKId;
  if (!sessionDEK || !blob) {
    let envelope = lockedEnvelope;
    if (!envelope) {
      const generation = sessionGeneration;
      ({ data: envelope } = await axios.get(WRAPPED_DEK_URL, READS_RETIRED_KEYS));
      if (!envelope.enrolled) throw new Error('Vault is locked.');
      // Not kept for a session that has since taken this one's place.
      if (generation === sessionGeneration) lockedEnvelope = envelope;
    }
    blob = envelope.blob;
    dekId = envelope.dek_id;
  }
  return { key: await unwrapDEK(blob, previousPassword || masterPassword, { extractable: true }), dekId };
}

/** The slow part of checking a typed password, with no key or envelope involved. */
export async function spendPasswordCheck(password) {
  await deriveKEK(password, randomBytes(16));
}

/**
 * Replace the DEK after a recovery compromise (VaultKeyReplaceView).
 *
 * The server writes the new wrapped DEK and the sealed old one together, so
 * there is no state with no working key, and it ends every session, this one
 * included. The next sign-in re-encrypts the rows (`legacyVaultMigration`).
 * Both new ciphertexts are opened again before anything leaves the browser:
 * a key sent in a form that cannot be opened would lose the vault.
 *
 * @param {string} masterPassword - The one the owner signs in with: the server checks
 *   it, and the new key is wrapped under it.
 * @param {string} username - Account name the login verifier is derived from.
 * @returns {Promise<{dekId: string, current: boolean, sentWith?: string}>} `sentWith` is
 *   the Authorization header the server accepted: the session that has now ended.
 */
// `exposedSince`: the warning the owner is answering. The server replaces the
// key only for that unlock, not for one that came after it.
// `previousPassword`: see openKeyToReplace.
export async function replaceVaultKey(masterPassword, username, exposedSince, previousPassword) {
  const generation = sessionGeneration;
  const { key: oldDekX, dekId: oldDekId } = await openKeyToReplace(masterPassword, previousPassword);
  const newDek = await window.crypto.subtle.generateKey(
    { name: 'AES-GCM', length: 256 },
    true, // extractable for wrapKey
    ['encrypt', 'decrypt'],
  );
  const saltBytes = randomBytes(16);
  const kek = await deriveKEK(masterPassword, saltBytes);
  const blob = await wrapDEK(newDek, kek, DEFAULT_KDF, saltBytes);
  const retiredKey = await sealRetiredKey(newDek, oldDekX, oldDekId);

  const probe = toB64(randomBytes(16));
  const reopenedNew = await unwrapDEK(blob, masterPassword, { extractable: true });
  const reopenedOld = await openRetiredKey(retiredKey, reopenedNew);
  const iv = randomBytes(12);
  const sealed = await window.crypto.subtle.encrypt(
    { name: 'AES-GCM', iv },
    reopenedOld,
    new TextEncoder().encode(probe),
  );
  const opened = await window.crypto.subtle.decrypt({ name: 'AES-GCM', iv }, oldDekX, sealed);
  if (new TextDecoder().decode(opened) !== probe) {
    throw new Error('The new vault key failed its check. Nothing was changed.');
  }

  const loginVerifier = await deriveLoginVerifier(masterPassword, username);
  // The derivation takes seconds. If this session ended and another signed in
  // meanwhile, the request would go out with that session's token and end it.
  const signedOut = new Error('You were signed out while this was running. Nothing was replaced.');
  const stillSignedIn = (body) => {
    if (generation !== sessionGeneration) throw signedOut;
    return body;
  };
  stillSignedIn();
  let data;
  let sent;
  // One deadline for the whole call: `timeout` bounds one request, not the wait
  // for a token refresh after a 401. Aborting the signal also stops the retry
  // that refresh would send later, which reuses this request's config.
  const abort = new AbortController();
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => {
      abort.abort();
      reject(new Error('The replace-key request ran out of time.'));
    }, REPLACE_KEY_TIMEOUT_MS);
  });
  try {
    ({ data, config: sent } = await Promise.race([axios.post(REPLACE_KEY_URL, {
      dek_id: oldDekId,
      blob,
      retired_key: retiredKey,
      login_verifier: loginVerifier,
      exposed_since: exposedSince,
    }, {
      timeout: REPLACE_KEY_TIMEOUT_MS,
      signal: abort.signal,
      // Runs on every send, so also before the retry that follows a 401 and a refresh.
      transformRequest: [stillSignedIn].concat(axios.defaults?.transformRequest || []),
    }), deadline]));
  } catch (err) {
    if (err === signedOut) throw err; // never sent, or refused with a 401
    // A refusal (4xx) changed nothing. Without a response (a timeout, a dropped
    // connection), or with a 5xx, the request may have committed: the server may have
    // replaced the key and ended this session, so do not keep
    // sealing items under a key that may be retired, and do not retry from here.
    // A session signed in since is not this one's to end.
    // A 5xx may come from a gateway after the server committed: unknown too.
    if (err?.response && err.response.status < 500) throw err;
    if (generation === sessionGeneration) clearSessionKey();
    throw new Error('No answer from the server. The vault key may already have been '
      + 'replaced, so do not try again from here: sign out and sign in again to see which.');
  } finally {
    clearTimeout(timer);
  }
  // This session has ended on the server, and holds a key that is now replaced.
  // `current` is false if another session was signed in while the request was
  // in flight: its key stays here (the server may still have ended its tokens).
  const current = generation === sessionGeneration;
  if (current) clearSessionKey();
  return { dekId: data.dek_id, current, sentWith: sent?.headers?.Authorization };
}

// ─── Public API: recovery factor enroll / use ─────────────────────

/**
 * Wrap the current DEK under a KEK derived from `secret` and POST it as
 * a new RecoveryWrappedDEK row. `masterPassword` is required because
 * we need an extractable handle on the DEK for wrapKey, and the session
 * DEK is non-extractable by design.
 */
export async function enrollRecoveryFactor({ factorType, secret, meta = {}, masterPassword }) {
  if (!sessionDEKId) throw new Error('Vault is locked.');
  const { data } = await axios.get(WRAPPED_DEK_URL, READS_RETIRED_KEYS);
  const dekX = await unwrapDEK(data.blob, masterPassword, { extractable: true });
  const saltBytes = randomBytes(16);
  const kek = await deriveKEK(secret, saltBytes);
  const blob = await wrapDEK(dekX, kek, DEFAULT_KDF, saltBytes);
  const authHash = await computeAuthHash(secret);
  await axios.post(RECOVERY_FACTORS_URL, {
    factor_type: factorType,
    // The id that came with the key wrapped here: the session's may have changed since,
    // and a factor must not name another key than the one it holds.
    dek_id: data.dek_id,
    blob,
    meta,
    auth_hash: authHash,
  });
}

/**
 * Build (but do NOT POST) a recovery-factor envelope wrapping the
 * current DEK under a KEK derived from `secret`. Returns the envelope
 * plus the `dekId` of the key it holds so the caller can include both in a
 * higher-level bundle write (e.g. the atomic time-locked
 * enroll-bundle endpoint, which writes the wdek row and the Shamir
 * server half in one transaction).
 *
 * Same crypto as `enrollRecoveryFactor`; the only difference is the
 * server-side POST is the caller's responsibility.
 *
 * @param {object} args
 * @param {string} args.secret         - The recovery secret (key/seed).
 * @param {string} args.masterPassword - Needed to derive an extractable DEK.
 * @returns {Promise<{blob: object, dekId: string}>}
 */
export async function buildRecoveryFactorEnvelope({ secret, masterPassword }) {
  if (!sessionDEKId) throw new Error('Vault is locked.');
  const { data } = await axios.get(WRAPPED_DEK_URL, READS_RETIRED_KEYS);
  const dekX = await unwrapDEK(data.blob, masterPassword, { extractable: true });
  const saltBytes = randomBytes(16);
  const kek = await deriveKEK(secret, saltBytes);
  const blob = await wrapDEK(dekX, kek, DEFAULT_KDF, saltBytes);
  const authHash = await computeAuthHash(secret);
  return { blob, dekId: data.dek_id, authHash };
}

/**
 * Recovery: install the DEK in the session by unwrapping a recovery
 * factor's blob with its corresponding secret. The recovery UI MUST
 * drive the user through `rewrapMasterPasswordFromRecovery` (or
 * `changeMasterPassword` in the rare case the user remembered the old
 * password) immediately after — recovery without setting a new master
 * password leaves the master-wrapped row pinned to the FORGOTTEN
 * password, which means the user is locked out again on next login.
 */
export async function unlockWithRecoveryFactor(blob, secret, dekId) {
  sessionDEK = await unwrapDEK(blob, secret, { extractable: false });
  dropStateOfOtherDEK(dekId);
  sessionDEKId = dekId;
  sessionGeneration += 1;
  return sessionDEK;
}

/**
 * Post-recovery master-password rotation.
 *
 * Used immediately after `unlockWithRecoveryFactor` when the user has
 * forgotten the old master password. We unwrap the DEK from the
 * recovery factor's blob (NOT the master-wrapped row, which is pinned
 * to the forgotten password — `changeMasterPassword` cannot handle
 * this case because it tries to unwrap the master row with the
 * recovery secret, which always fails), then wrap that same DEK under
 * a fresh KEK derived from the new master password and POST it to the
 * anonymous recover-rotate endpoint — keeping `dek_id` stable so the
 * user's other recovery factors are not orphaned.
 *
 * Why this can't use the standard WRAPPED_DEK_URL PUT: that endpoint
 * is `IsAuthenticated`, but the recovery pages run BEFORE the user is
 * authenticated (they're recovering precisely because they can't log
 * in). The anonymous WRAPPED_DEK_RECOVER_ROTATE_URL accepts
 * (username, factor_type, dek_id, blob, auth_hash, login_verifier,
 * new_auth_hash) and
 * authorizes the rotation through `auth_hash`, which only the recovery
 * secret produces. The same request sets the login verifier of the new
 * master password, so the user signs in with it afterwards.
 *
 * The session DEK is also re-installed (non-extractable) so the user
 * can use the vault immediately without a separate unlock step.
 *
 * @param {object} args
 * @param {object} args.factorBlob   - Recovery-factor envelope ({v:'wdek-1', ...}).
 * @param {string} args.recoverySecret - The secret that unwraps factorBlob
 *   (recovery key, hex-encoded recovery seed, hex-encoded time seed, etc.).
 * @param {string} args.newPassword  - The new master password to set.
 * @param {string} args.dekId        - Stable DEK identity (from listRecoveryFactors).
 * @param {string} args.username     - Account being recovered (used to address
 *   the rotation server-side; recovery pages are anonymous).
 * @param {('recovery_key'|'social_mesh'|'time_locked'|'passkey')} args.factorType
 *   The factor used to unwrap (lets the server confirm a real factor
 *   of this type exists and audit the rotation against it).
 * @param {{attempt_id: string, requester_token: string}} [args.recoveryAttempt]
 *   The finished guardian recovery, which a 'social_mesh' rotation needs.
 * @returns {Promise<{dekId: string}>}
 */
export async function rewrapMasterPasswordFromRecovery({
  factorBlob,
  recoverySecret,
  newPassword,
  dekId,
  username,
  factorType,
  recoveryAttempt,
}) {
  if (!factorBlob || !recoverySecret || !newPassword || !dekId || !username || !factorType) {
    throw new Error(
      'factorBlob, recoverySecret, newPassword, dekId, username, and factorType are required.',
    );
  }
  // Unwrap the DEK from the recovery factor as EXTRACTABLE so we can
  // re-wrap it under the new KEK. The extractable handle goes out of
  // scope at function exit; the only persistent reference is the
  // non-extractable session key we re-import below.
  const dekX = await unwrapDEK(factorBlob, recoverySecret, { extractable: true });

  const saltBytes = randomBytes(16);
  const kek = await deriveKEK(newPassword, saltBytes);
  const blob = await wrapDEK(dekX, kek, DEFAULT_KDF, saltBytes);

  // Recompute the auth_hash from the same recovery secret. The
  // server will compare against the value stored at enrollment;
  // matching proves the caller actually knew the recovery secret
  // (not just the dek_id, which is publicly leaked by lookup).
  const authHash = await computeAuthHash(recoverySecret);
  // Sign-in must move to the new master password in the same server
  // transaction as the envelope; rotating only the envelope left sign-in
  // on the forgotten password and locked the user out.
  const loginVerifier = await deriveLoginVerifier(newPassword, username);
  // The stored master-password check (UserSalt.auth_hash) moves with it.
  const newAuthHash = await deriveAuthHash(newPassword, username);

  try {
    await axios.post(WRAPPED_DEK_RECOVER_ROTATE_URL, {
      username,
      factor_type: factorType,
      dek_id: dekId,
      blob,
      auth_hash: authHash,
      login_verifier: loginVerifier,
      new_auth_hash: newAuthHash,
      // Refused without it once the key was replaced: see READS_RETIRED_KEYS.
      reads_retired_keys: true,
      ...recoveryAttempt,
    });
  } catch (err) {
    // The server returns 409 with `re_enroll_required: true` for
    // recovery factors that pre-date the auth_hash field. The user
    // can still unwrap their factor blob locally (the unwrap above
    // succeeded), but the master row cannot be rotated anonymously.
    // Surface a recognisable error so the UI can show an actionable
    // message instead of a generic "Recovery failed".
    if (err?.response?.status === 409 && err.response.data?.re_enroll_required) {
      const detail = err.response.data?.detail || '';
      const ex = new Error(
        'This recovery factor pre-dates the rotation auth_hash and cannot be '
        + 'used to set a new master password through the anonymous flow. '
        + (detail ? detail : 'Re-enroll the factor while signed in, then retry recovery.'),
      );
      ex.code = 'RECOVERY_REENROLL_REQUIRED';
      throw ex;
    }
    throw err;
  }

  // Install the same DEK as the live session key, non-extractable.
  sessionDEK = await reimportNonExtractable(dekX);
  dropStateOfOtherDEK(dekId);
  sessionDEKId = dekId;
  sessionGeneration += 1;
  // Same reasoning as `changeMasterPassword`: `newPassword` is now the
  // master password in force, so the cache must describe it, not the
  // pre-recovery one.
  sessionWrappedBlob = blob;
  return { dekId };
}

// ─── Public API: item encryption ───────────────────────────────────

export const hasSessionKey = () => sessionDEK !== null;
/**
 * Read the current session's `dek_id`. Used by callers that need
 * proof-of-DEK-possession for follow-up PATCH endpoints (e.g.
 * factor_meta updates after CircleSetup commits server-side).
 * Returns `null` when the vault is locked.
 */
export const getSessionDEKId = () => sessionDEKId;
/** Whether this session knows of replaced DEKs whose rows may need re-encrypting. */
export const hasRetiredKeys = () => sessionRetiredKeys.length > 0;
export const clearSessionKey = () => {
  sessionDEK = null;
  sessionDEKId = null;
  sessionWrappedBlob = null;
  lockedEnvelope = null;
  sessionRetiredKeys = [];
  retiredKeyCache = new Map();
  sessionGeneration += 1;
};

/**
 * Whether {@link verifyMasterPassword} can answer at all this session.
 *
 * False before any unlock/enroll, and after `clearSessionKey()`. Callers
 * that treat an unverifiable password as a hard stop should check this
 * first so they can say something actionable ("sign in again") instead of
 * surfacing a generic failure.
 *
 * @returns {boolean}
 */
export const canVerifyMasterPassword = () => sessionWrappedBlob !== null;

/**
 * Check a typed master password against the session's wrapped-DEK envelope.
 *
 * Exists because Argon2id has no "wrong password" outcome: it derives
 * different-but-well-formed key material from any input, so any feature
 * that re-asks for the master password and derives from it directly will
 * silently succeed on a typo. The AES-GCM unwrap below is the actual
 * check -- it fails loudly on the wrong KEK.
 *
 * Deliberately does NOT touch `sessionDEK` / `sessionDEKId`: this is a
 * question, not an unlock. That non-mutation is what makes it safe to call
 * from an unrelated feature, and is precisely why the v2
 * `sessionVaultCrypto.unlockWithVaultPassword` (which reassigns the live
 * session key, and is scoped to the OAuth/no-master-password flow) is not
 * a substitute.
 *
 * Costs one Argon2id derivation and no network request.
 *
 * @param {string} masterPassword - The password to check.
 * @returns {Promise<true>} Resolves `true` when the password is correct.
 * @throws {Error} `'Vault key unavailable...'` when nothing is cached to
 *   check against; `'Incorrect password or corrupted vault key.'` (from
 *   `unwrapDEK`) when the password is wrong.
 */
export async function verifyMasterPassword(masterPassword) {
  if (!sessionWrappedBlob) {
    throw new Error(
      'Vault key unavailable in this session — sign out and back in to verify '
      + 'your master password.',
    );
  }
  // Result discarded on purpose: we want the throw/no-throw, not the key.
  await unwrapDEK(sessionWrappedBlob, masterPassword, { extractable: false });
  return true;
}

export async function encryptItem(obj) {
  if (!sessionDEK) throw new Error('Vault is locked.');
  // Read together, before the await: the session can change meanwhile, and an
  // envelope must name the key that sealed it.
  const key = sessionDEK;
  const dekId = sessionDEKId;
  const iv = randomBytes(12);
  const ct = await window.crypto.subtle.encrypt(
    { name: 'AES-GCM', iv },
    key,
    new TextEncoder().encode(JSON.stringify(obj)),
  );
  return JSON.stringify({
    v: PAYLOAD_VERSION,
    iv: toB64(iv),
    ct: toB64(new Uint8Array(ct)),
    dek_id: dekId,
  });
}

export async function decryptItem(payloadStr) {
  if (typeof payloadStr !== 'string' || !payloadStr) return {};
  let parsed;
  try {
    parsed = JSON.parse(payloadStr);
  } catch {
    return {};
  }
  // Anything older than svc-gcm-2 is treated as legacy/untrusted —
  // do NOT leak fields; the legacy migration helper will re-encrypt.
  if (
    !parsed ||
    parsed.v !== PAYLOAD_VERSION ||
    typeof parsed.iv !== 'string' ||
    typeof parsed.ct !== 'string'
  ) {
    return { _legacyPlaintext: true };
  }
  const generation = sessionGeneration;
  let key = sessionDEK;
  if (parsed.dek_id && sessionDEKId && parsed.dek_id !== sessionDEKId) {
    key = await retiredKeyFor(parsed.dek_id);
    if (!key) return { _staleDek: true };
  }
  if (!key) throw new Error('Vault is locked.');
  const params = { name: 'AES-GCM', iv: fromB64(parsed.iv) };
  const ct = fromB64(parsed.ct);
  let buf;
  try {
    buf = await window.crypto.subtle.decrypt(params, key, ct);
  } catch (err) {
    // encryptItem always names the key, but the item API takes an envelope that
    // does not: it may be from before the key was replaced.
    buf = parsed.dek_id ? null : await decryptWithRetiredKeys(params, ct);
    if (!buf) throw err;
  }
  // Signed out, or signed in as someone else, meanwhile: not this session's to see.
  if (generation !== sessionGeneration) throw new Error('Vault is locked.');
  return JSON.parse(new TextDecoder().decode(buf));
}

export default {
  enrollWithMasterPassword,
  unlockWithMasterPassword,
  changeMasterPassword,
  replaceVaultKey,
  hasRetiredKeys,
  enrollRecoveryFactor,
  buildRecoveryFactorEnvelope,
  openKeyToReplace,
  spendPasswordCheck,
  unlockWithRecoveryFactor,
  rewrapMasterPasswordFromRecovery,
  hasSessionKey,
  getSessionDEKId,
  clearSessionKey,
  canVerifyMasterPassword,
  verifyMasterPassword,
  encryptItem,
  decryptItem,
};
