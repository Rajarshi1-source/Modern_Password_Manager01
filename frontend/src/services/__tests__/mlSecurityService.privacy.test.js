/** No strength method sends the password it rates. */
import { beforeEach, expect, it, vi } from 'vitest';
import axios from 'axios';
import { fheService } from '../fhe/fheService';
import mlSecurityService from '../mlSecurityService';

vi.mock('axios', () => {
  const post = vi.fn(async () => ({ data: { success: true } }));
  const instance = { post, get: post, interceptors: { request: { use() {} }, response: { use() {} } } };
  return { default: { ...instance, create: () => instance } };
});

const SECRET = 'Sup3rSecret-Passw0rd!';

beforeEach(() => axios.post.mockClear());

it('rates a password without a request', async () => {
  expect((await mlSecurityService.predictPasswordStrength(SECRET)).strength).toBeTruthy();
  expect(axios.post).not.toHaveBeenCalled();
});

it('keeps the password here when the FHE service fails and in the combined analysis', async () => {
  vi.spyOn(fheService, 'checkPasswordStrength').mockRejectedValue(new Error('no'));
  vi.spyOn(fheService, 'batchCheckStrength').mockRejectedValue(new Error('no'));

  expect((await mlSecurityService.checkPasswordStrengthFHE(SECRET)).strength).toBeTruthy();
  expect((await mlSecurityService.batchCheckPasswordStrengthFHE([SECRET])).results[0].strength).toBeTruthy();
  await mlSecurityService.getComprehensivePasswordAnalysis(SECRET);

  expect(axios.post).toHaveBeenCalled(); // the adversarial analysis sends features only
  expect(JSON.stringify(axios.post.mock.calls)).not.toContain(SECRET);
});
