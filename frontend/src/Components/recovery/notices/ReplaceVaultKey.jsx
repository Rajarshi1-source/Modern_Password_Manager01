import React, { useState } from 'react';
import ApiService from '../../../services/api';
import { replaceVaultKey } from '../../../services/vaultEnvelope';

/**
 * Replaces the vault key after a recovery compromise, so what whoever completed
 * the recovery may hold stops opening the vault. Done in the browser: the server
 * receives the new key only wrapped under the master password. `onReplaced`
 * signs this tab out: the server has already ended every session.
 */
export default function ReplaceVaultKey({
  username, exposedSince, disabled = false, onBusyChange, onReplaced, onNewerExposure,
}) {
  const [password, setPassword] = useState('');
  const [previous, setPrevious] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function submit(event) {
    event.preventDefault();
    if (disabled || busy) return;
    setBusy(true);
    onBusyChange?.(true);
    setError('');
    try {
      const { current, sentWith } = await replaceVaultKey(password, username, exposedSince, previous || undefined);
      // Not when the tab has signed in again meanwhile: signing out is for the session that asked.
      if (current !== false) await onReplaced?.(sentWith);
    } catch (err) {
      // Support unlocked the account again: the next try has to answer that warning.
      if (err?.response?.status === 409 && err.response.data?.vault_exposed_since) {
        onNewerExposure?.(err.response.data.vault_exposed_since);
      }
      // A failure in the browser carries its own message; a server one is in the response.
      const data = err?.response ? ApiService.handleError(err) || {} : {};
      setError(data.error || data.detail || err?.message || 'Could not replace the vault key.');
    } finally {
      setPassword('');
      setPrevious('');
      setBusy(false);
      onBusyChange?.(false);
    }
  }

  return (
    <form onSubmit={submit} data-testid="replace-vault-key">
      <h3>Replace your vault key</h3>
      <p>
        Do this first. Whoever completed the recovery may still hold your current
        key. Your items stay readable and your master password stays the same, but
        <strong> every recovery factor is removed</strong>, so you have no way back
        into the vault if you forget that password until you enroll new ones. You
        will be signed out everywhere.
      </p>
      {error ? <p role="alert">{error}</p> : null}
      <label htmlFor="replace-vault-key-password">Master password</label>
      <input
        id="replace-vault-key-password"
        type="password"
        autoComplete="current-password"
        value={password}
        onChange={(event) => setPassword(event.target.value)}
        required
      />
      <label htmlFor="replace-vault-key-previous">
        Previous master password, only if you changed it by email reset. Your vault still
        opens with that one; afterwards it opens with the one above.
      </label>
      <input
        id="replace-vault-key-previous"
        type="password"
        autoComplete="off"
        value={previous}
        onChange={(event) => setPrevious(event.target.value)}
      />
      <button type="submit" disabled={disabled || busy || !password}>
        {busy ? 'Replacing…' : 'Replace vault key'}
      </button>
    </form>
  );
}
