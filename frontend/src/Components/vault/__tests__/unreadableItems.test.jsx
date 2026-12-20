/**
 * An item this session holds no key for: the editor refuses it, since saving
 * would overwrite the only copy, and an export says it is not in the file.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { toast } from 'react-hot-toast';
import VaultDashboard from '../../dashboard/VaultDashboard';
import ExportVault from '../ExportVault';
import { useVault } from '../../../contexts/VaultContext';
import { decryptEnvelope } from '../../../services/vaultEnvelope';

vi.mock('react-hot-toast', () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock('../../../contexts/VaultContext', () => ({ useVault: vi.fn() }));
vi.mock('../../../services/vaultEnvelope', () => ({ decryptEnvelope: vi.fn() }));
vi.mock('../VaultItemCard', () => ({
  default: ({ item, onEdit }) => <button type="button" onClick={() => onEdit(item)}>edit</button>,
}));
vi.mock('../../forms/PasswordItemForm', () => ({ default: () => <div data-testid="editor" /> }));

describe('editing', () => {
  beforeEach(() => vi.clearAllMocks());

  const open = (data) => {
    render(
      <VaultDashboard
        items={[{ id: '1', item_id: 'i1', type: 'password', data }]}
        canEdit
        onUpdateItem={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'edit' }));
  };

  it.each([['_staleDek'], ['_legacyPlaintext']])('refuses a synced item that is only a %s marker', async (marker) => {
    open({ [marker]: true });
    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(screen.queryByTestId('editor')).toBeNull();
  });

  it('opens a readable item', async () => {
    open({ name: 'Bank' });
    expect(await screen.findByTestId('editor')).toBeTruthy();
  });
});

describe('exporting', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    globalThis.URL.createObjectURL = vi.fn(() => 'blob:x');
    globalThis.URL.revokeObjectURL = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    vi.spyOn(console, 'error').mockImplementation(() => {});
    useVault.mockReturnValue({
      items: ['a', 'b'].map((id) => ({ item_id: id, encrypted_data: id, _lazyLoaded: true })),
    });
  });

  it.each([['_staleDek'], ['_legacyPlaintext']])('says how many items are missing for a %s marker', async (marker) => {
    decryptEnvelope.mockImplementation(async (id) => (id === 'a' ? { name: 'A' } : { [marker]: true }));
    const { rerender } = render(<ExportVault />);
    fireEvent.click(screen.getByRole('button', { name: /Export 2 Items/ }));
    expect(await screen.findByText(/1 of 2 items could not be decrypted/)).toBeTruthy();
    expect(screen.queryByTestId('export-status')).toBeNull();

    // The file does not change when the vault does.
    useVault.mockReturnValue({ items: [{}, {}, {}] });
    rerender(<ExportVault />);
    expect(screen.getByText(/1 of 2 items could not be decrypted/)).toBeTruthy();
  });

  it('reports a full export as complete', async () => {
    decryptEnvelope.mockResolvedValue({ name: 'A' });
    render(<ExportVault />);
    fireEvent.click(screen.getByRole('button', { name: /Export 2 Items/ }));
    expect(await screen.findByTestId('export-status')).toBeTruthy();
  });
});
