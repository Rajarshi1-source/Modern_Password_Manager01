import React, { useEffect, useState } from 'react';
import ApiService from '../../../services/api';
import { deriveLoginVerifier } from '../../../services/loginVerifier';
import ReplaceVaultKey from './ReplaceVaultKey';

/**
 * In-app list of the account's recovery and reset notices (the same events
 * the security emails report), newest first, and after a support unlock the
 * warning that the vault may have been read. Nothing can undo that, so the
 * warning stays, here and in VaultExposureBanner, until the owner says the
 * stored passwords are changed. The owner replaces the vault key from here too.
 */
export default function RecoveryNotices({ onVaultKeyReplaced }) {
  const [notices, setNotices] = useState(null);
  const [exposedSince, setExposedSince] = useState(null);
  const [keyReplacedAt, setKeyReplacedAt] = useState(null);
  const [username, setUsername] = useState('');
  const [replacing, setReplacing] = useState(false);
  const [acknowledging, setAcknowledging] = useState(false);
  const [ackPassword, setAckPassword] = useState('');
  const [error, setError] = useState('');

  function load() {
    setError('');
    ApiService.recoveryNotices.list()
      .then((resp) => {
        setNotices(resp.data?.notices || []);
        setExposedSince(resp.data?.vault_exposed_since || null);
        setKeyReplacedAt(resp.data?.vault_key_replaced_at || null);
        setUsername(resp.data?.username || '');
      })
      .catch((err) => {
        const data = ApiService.handleError(err) || {};
        setError(data.error || data.detail || 'Could not load notices.');
      });
  }

  useEffect(load, []);

  const replacedForThis = Boolean(
    exposedSince && keyReplacedAt && new Date(keyReplacedAt) >= new Date(exposedSince));

  async function acknowledge() {
    if (replacing || acknowledging) return;
    setError('');
    setAcknowledging(true);
    try {
      // Until the key is replaced, closing the warning ends the chance to, so it
      // takes the master password, as the replacement does.
      const verifier = replacedForThis ? undefined : await deriveLoginVerifier(ackPassword, username);
      await ApiService.recoveryNotices.acknowledgeExposure(exposedSince, verifier);
      setExposedSince(null);
    } catch (err) {
      // Support unlocked the account again: show that warning instead.
      if (err?.response?.status === 409 && err.response.data?.vault_exposed_since) {
        setExposedSince(err.response.data.vault_exposed_since);
      }
      const data = ApiService.handleError(err) || {};
      setError(data.error || data.detail || err?.message || 'Could not save that. Try again.');
    } finally {
      setAckPassword('');
      setAcknowledging(false);
    }
  }

  if (notices === null) {
    if (!error) return <p>Loading…</p>;
    return (
      <>
        <p role="alert">{error}</p>
        <button type="button" onClick={load} data-testid="recovery-notices-retry">Try again</button>
      </>
    );
  }

  return (
    <section data-testid="recovery-notices">
      <h1>Recovery activity</h1>
      {error ? <p role="alert">{error}</p> : null}
      {exposedSince ? (
        <div data-testid="vault-exposure-warning">
          <h2>Your vault may have been read</h2>
          <p>
            Support unlocked your account on {new Date(exposedSince).toLocaleString()},
            after a recovery you reported as not yours. Whoever completed it may
            have seen everything stored in your vault.
          </p>
          {keyReplacedAt && new Date(keyReplacedAt) >= new Date(exposedSince) ? (
            <p data-testid="vault-key-replaced">
              Your vault key was replaced on {new Date(keyReplacedAt).toLocaleString()}.
            </p>
          ) : (
            <ReplaceVaultKey
              username={username}
              exposedSince={exposedSince}
              disabled={acknowledging}
              onBusyChange={setReplacing}
              onReplaced={onVaultKeyReplaced}
              onNewerExposure={setExposedSince}
            />
          )}
          <ol>
            <li>Change every password stored in your vault, on the sites they belong to.</li>
            <li>Replace other secrets stored there, such as notes, card numbers and authenticator seeds.</li>
            <li>Enroll a new recovery factor, and check the ones you already have are yours.</li>
          </ol>
          {replacedForThis ? null : (
            <>
              <p>Confirming this ends the warning, and the vault key can no longer be replaced from here.</p>
              <label htmlFor="vault-exposure-password">Master password, to confirm</label>
              <input
                id="vault-exposure-password"
                type="password"
                autoComplete="current-password"
                value={ackPassword}
                onChange={(event) => setAckPassword(event.target.value)}
                data-testid="vault-exposure-password"
              />
            </>
          )}
          {/* Closing the warning while the key is being replaced makes the server refuse
              the replacement, so neither starts while the other is under way. */}
          <button
            type="button"
            onClick={acknowledge}
            disabled={replacing || acknowledging || (!replacedForThis && !ackPassword)}
            data-testid="vault-exposure-acknowledge"
          >
            I have done this
          </button>
        </div>
      ) : null}
      {notices.length === 0 ? (
        <p>No recovery or reset activity on this account.</p>
      ) : (
        <ul>
          {notices.map((n) => (
            <li key={n.id} data-testid="recovery-notice">
              <strong>{n.description}</strong>
              {' '}{new Date(n.created_at).toLocaleString()}
              {n.ip_address ? ` from ${n.ip_address}` : ''}
              {n.cancelled_at ? ' (stopped)' : ''}
            </li>
          ))}
        </ul>
      )}
      <p>
        Did not do one of these? Use the link in its email while the link is
        valid. If it is still in progress, the link stops it. If it already
        completed, the link locks your account and signs out every session:
        contact support to restore access, then change the passwords stored
        in your vault.
      </p>
    </section>
  );
}
