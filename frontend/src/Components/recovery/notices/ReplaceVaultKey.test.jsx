import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import ReplaceVaultKey from './ReplaceVaultKey';
import RecoveryNotices from './RecoveryNotices';
import ApiService from '../../../services/api';
import { replaceVaultKey } from '../../../services/vaultEnvelope';

vi.mock('../../../services/api', () => ({
  default: {
    recoveryNotices: { list: vi.fn(), acknowledgeExposure: vi.fn() },
    handleError: vi.fn(),
  },
}));
vi.mock('../../../services/loginVerifier', () => ({ deriveLoginVerifier: vi.fn(async () => 'vf') }));
vi.mock('../../../services/vaultEnvelope', () => ({ replaceVaultKey: vi.fn() }));

function submit(password = 'pw') {
  fireEvent.change(screen.getByLabelText('Master password'), { target: { value: password } });
  fireEvent.click(screen.getByRole('button', { name: 'Replace vault key' }));
}

describe('ReplaceVaultKey', () => {
  beforeEach(() => vi.clearAllMocks());

  it('says what happens to the recovery factors before anything is done', () => {
    render(<ReplaceVaultKey username="alice" />);
    expect(screen.getByTestId('replace-vault-key').textContent).toContain('every recovery factor is removed');
    expect(replaceVaultKey).not.toHaveBeenCalled();
  });

  it('replaces the key and signs this tab out', async () => {
    replaceVaultKey.mockResolvedValue({ dekId: 'new', sentWith: 'Bearer mine' });
    const onReplaced = vi.fn();
    render(<ReplaceVaultKey username="alice" exposedSince="2026-11-01T10:00:00Z" onReplaced={onReplaced} />);
    submit();
    await waitFor(() => expect(onReplaced).toHaveBeenCalledTimes(1));
    expect(onReplaced).toHaveBeenCalledWith('Bearer mine');
    expect(replaceVaultKey).toHaveBeenCalledWith('pw', 'alice', '2026-11-01T10:00:00Z', undefined);
  });

  it('passes on the password the vault still opens with after a reset, then clears it', async () => {
    replaceVaultKey.mockRejectedValue(new Error('Incorrect password or corrupted vault key.'));
    render(<ReplaceVaultKey username="alice" exposedSince="t" />);
    const previous = screen.getByLabelText(/^Previous master password/);
    fireEvent.change(previous, { target: { value: 'old-pw' } });
    submit();
    await screen.findByRole('alert');
    expect(replaceVaultKey).toHaveBeenCalledWith('pw', 'alice', 't', 'old-pw');
    expect(previous.value).toBe('');
  });

  it('does not sign out a session that signed in while it was running', async () => {
    replaceVaultKey.mockResolvedValue({ dekId: 'new', current: false });
    const onReplaced = vi.fn();
    render(<ReplaceVaultKey username="alice" onReplaced={onReplaced} />);
    submit();
    await waitFor(() => expect(replaceVaultKey).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByLabelText('Master password').value).toBe(''));
    expect(onReplaced).not.toHaveBeenCalled();
  });

  it('shows a wrong password and clears the field', async () => {
    replaceVaultKey.mockRejectedValue(new Error('Incorrect password or corrupted vault key.'));
    const onReplaced = vi.fn();
    render(<ReplaceVaultKey username="alice" onReplaced={onReplaced} />);
    submit();
    expect((await screen.findByRole('alert')).textContent).toContain('Incorrect password');
    expect(onReplaced).not.toHaveBeenCalled();
    expect(screen.getByLabelText('Master password').value).toBe('');
  });

  it('shows why the server refused', async () => {
    const err = new Error('Request failed');
    err.response = { status: 403 };
    replaceVaultKey.mockRejectedValue(err);
    ApiService.handleError.mockReturnValue({ error: 'Only after support unlocks the account.' });
    render(<ReplaceVaultKey username="alice" />);
    submit();
    expect((await screen.findByRole('alert')).textContent).toContain('support unlocks');
  });
});

describe('RecoveryNotices', () => {
  beforeEach(() => vi.clearAllMocks());

  const list = (data) => ApiService.recoveryNotices.list.mockResolvedValue({
    data: { notices: [], username: 'alice', vault_exposed_since: '2026-11-01T10:00:00Z', ...data },
  });

  it('offers the replacement while the warning is open', async () => {
    list({ vault_key_replaced_at: null });
    render(<RecoveryNotices />);
    expect(await screen.findByTestId('replace-vault-key')).toBeTruthy();
  });

  it('offers it again for an exposure newer than the last replacement', async () => {
    list({ vault_key_replaced_at: '2026-10-01T10:00:00Z' });
    render(<RecoveryNotices />);
    expect(await screen.findByTestId('replace-vault-key')).toBeTruthy();
  });

  it('warns that confirming the warning ends the offer', async () => {
    list({ vault_key_replaced_at: null });
    render(<RecoveryNotices />);
    await screen.findByTestId('replace-vault-key');
    expect(screen.getByTestId('vault-exposure-warning').textContent).toContain('can no longer be replaced');
  });

  it('cannot close the warning while the key is being replaced', async () => {
    list({ vault_key_replaced_at: null });
    let fail;
    replaceVaultKey.mockReturnValue(new Promise((_, reject) => { fail = reject; }));
    render(<RecoveryNotices />);
    await screen.findByTestId('replace-vault-key');
    const confirm = screen.getByTestId('vault-exposure-acknowledge');
    fireEvent.change(screen.getByTestId('vault-exposure-password'), { target: { value: 'pw' } });
    submit();
    await waitFor(() => expect(confirm.disabled).toBe(true));
    fail(new Error('Incorrect password or corrupted vault key.'));
    await waitFor(() => expect(confirm.disabled).toBe(false));
  });

  it('cannot start a replacement while the warning is being closed', async () => {
    list({ vault_key_replaced_at: null });
    let fail;
    ApiService.recoveryNotices.acknowledgeExposure.mockReturnValue(
      new Promise((_, reject) => { fail = reject; }));
    ApiService.handleError.mockReturnValue({});
    render(<RecoveryNotices />);
    await screen.findByTestId('replace-vault-key');
    fireEvent.change(screen.getByTestId('vault-exposure-password'), { target: { value: 'pw' } });
    fireEvent.click(screen.getByTestId('vault-exposure-acknowledge'));
    await waitFor(() => expect(screen.getByTestId('vault-exposure-acknowledge').disabled).toBe(true));
    submit();
    expect(replaceVaultKey).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Replace vault key' }).disabled).toBe(true);
    expect(screen.getByTestId('vault-exposure-acknowledge').disabled).toBe(true);
    fail(new Error('Request failed'));
    // The password is cleared after each attempt, so the confirmation waits for it again.
    await waitFor(() => expect(
      screen.getByRole('button', { name: 'Replace vault key' }).disabled).toBe(false));
    expect(screen.getByTestId('vault-exposure-password').value).toBe('');
  });

  it('retries for the newer unlock the server reported', async () => {
    list({ vault_key_replaced_at: null });
    const newer = '2026-11-05T10:00:00Z';
    const err = new Error('Request failed');
    err.response = { status: 409, data: { vault_exposed_since: newer } };
    replaceVaultKey.mockRejectedValueOnce(err).mockResolvedValueOnce({ dekId: 'new' });
    ApiService.handleError.mockReturnValue({ error: 'Support unlocked your account again.' });
    render(<RecoveryNotices />);
    await screen.findByTestId('replace-vault-key');
    submit();
    expect((await screen.findByRole('alert')).textContent).toContain('unlocked your account again');
    expect(screen.getByTestId('vault-exposure-warning').textContent)
      .toContain(new Date(newer).toLocaleString());
    submit();
    await waitFor(() => expect(replaceVaultKey).toHaveBeenLastCalledWith('pw', 'alice', newer, undefined));
  });

  it('says it is done once replaced for this exposure', async () => {
    list({ vault_key_replaced_at: '2026-11-02T10:00:00Z' });
    render(<RecoveryNotices />);
    await screen.findByTestId('vault-key-replaced');
    await waitFor(() => expect(screen.queryByTestId('replace-vault-key')).toBeNull());
  });
});
