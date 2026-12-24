/** A poll says which enrollment the recovery began on, whatever later answers say. */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import TimeLockedRecover from './TimeLockedRecover';

const service = vi.hoisted(() => ({ initiateTimeLock: vi.fn(), pollTimeLockRelease: vi.fn() }));
vi.mock('../../../services/recoveryFactorService', () => ({ default: service }));
vi.mock('../../../services/sessionVaultCryptoV3', () => ({ default: {} }));

describe('TimeLockedRecover', () => {
  it('sends the release time it started with, and shows why the server refused', async () => {
    service.initiateTimeLock.mockResolvedValue({ release_after: '2026-05-10T00:00:00+00:00' });
    service.pollTimeLockRelease
      .mockResolvedValueOnce({ ready: false, releaseAfter: '2026-06-01T00:00:00+00:00' })
      .mockRejectedValueOnce({ response: { status: 409, data: { error: 'Start again.' } } });
    render(<TimeLockedRecover />);
    fireEvent.change(screen.getByTestId('tl-recover-username'), { target: { value: 'alice' } });
    const text = JSON.stringify({ v: 'dlrec-1', username: 'alice', halfA: 'aGFsZg==' });
    fireEvent.change(screen.getByTestId('tl-recover-file'), { target: { files: [{ text: async () => text }] } });
    await waitFor(() => expect(screen.getByTestId('tl-recover-begin')).toBeEnabled());
    fireEvent.click(screen.getByTestId('tl-recover-begin'));

    fireEvent.click(await screen.findByTestId('tl-recover-poll'));
    await screen.findByText(/has not elapsed yet/);
    fireEvent.click(screen.getByTestId('tl-recover-poll'));
    await screen.findByText('Start again.');
    expect(service.pollTimeLockRelease.mock.calls).toEqual([
      ['alice', '2026-05-10T00:00:00+00:00'], ['alice', '2026-05-10T00:00:00+00:00'],
    ]);
  });
});
