/** The server is told which enrollment a recovery file is from. */
import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import TimeLockedRecover from './TimeLockedRecover';
import TimeLockedEnroll from './TimeLockedEnroll';

const service = vi.hoisted(() => ({
  initiateTimeLock: vi.fn(), pollTimeLockRelease: vi.fn(), enrollTimeLockBundle: vi.fn(),
}));
vi.mock('../../../services/recoveryFactorService', () => ({ default: service }));
vi.mock('../../../services/sessionVaultCryptoV3', () => ({
  default: { buildRecoveryFactorEnvelope: async () => ({ blob: {}, dekId: 'd', authHash: 'a' }) },
}));

const readText = (blob) => new Promise((resolve) => {
  const reader = new FileReader();
  reader.onload = () => resolve(reader.result);
  reader.readAsText(blob);
});

const poll = async (file) => {
  render(<TimeLockedRecover />);
  fireEvent.change(screen.getByTestId('tl-recover-username'), { target: { value: 'alice' } });
  fireEvent.change(screen.getByTestId('tl-recover-file'), { target: { files: [file] } });
  await waitFor(() => expect(screen.getByTestId('tl-recover-begin')).toBeEnabled());
  fireEvent.click(screen.getByTestId('tl-recover-begin'));
  fireEvent.click(await screen.findByTestId('tl-recover-poll'));
};

describe('time-locked recovery files', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    service.initiateTimeLock.mockResolvedValue({ release_after: '2026-05-10T00:00:00+00:00' });
    service.pollTimeLockRelease.mockRejectedValue(
      { response: { status: 409, data: { error: 'Start again.' } } });
  });
  afterEach(() => vi.restoreAllMocks());

  it('sends the id of a file as the server stored it, and shows why it refused', async () => {
    const blobs = [];
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    URL.createObjectURL = (blob) => { blobs.push(blob); return 'blob:x'; };
    URL.revokeObjectURL = () => {};
    const { unmount } = render(<TimeLockedEnroll username="alice" />);
    fireEvent.change(screen.getByTestId('tl-enroll-master-password'), { target: { value: 'pw' } });
    fireEvent.click(screen.getByTestId('tl-enroll-generate'));
    fireEvent.click(await screen.findByTestId('tl-enroll-redownload'));
    unmount();

    const id = service.enrollTimeLockBundle.mock.calls[0][0].halfMetadata.file_id;
    expect(id).toMatch(/^[0-9a-f]{32}$/);
    const texts = await Promise.all(blobs.map(readText));
    expect(texts.map((text) => JSON.parse(text).fileId)).toEqual([id, id]);

    await poll({ text: async () => texts[1] });
    await screen.findByText('Start again.');
    expect(service.pollTimeLockRelease).toHaveBeenCalledWith('alice', id);
  });

  it('says so when a file has no id', async () => {
    await poll({ text: async () => JSON.stringify({ v: 'dlrec-1', username: 'alice', halfA: 'aGFsZg==' }) });
    await waitFor(() => expect(service.pollTimeLockRelease).toHaveBeenCalledWith('alice', null));
  });
});
