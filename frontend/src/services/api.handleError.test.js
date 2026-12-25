import { describe, expect, it, vi } from 'vitest';
import ApiService from './api';

describe('ApiService.handleError', () => {
  it('shows a key store message as written, not as a failed request', () => {
    const err = Object.assign(new Error('Start recovery again.'), { name: 'KeyStorageError' });
    expect(ApiService.handleError(err)).toEqual({ error: 'Start recovery again.' });
  });

  it('leaves the page for a 401 on a call that opted out of the login redirect', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const before = window.location.href;
    localStorage.setItem('token', 'kept');
    const data = { error: 'Invalid recovery key' };
    const answer = ApiService.handleError({
      response: { status: 401, data },
      config: { _noAuthRedirect: true },
    });
    expect(answer).toBe(data);
    expect(window.location.href).toBe(before);
    expect(localStorage.getItem('token')).toBe('kept');
    localStorage.removeItem('token');
  });

  it.each([
    ['newer', 'keeps the tokens of a sign-in made meanwhile', 'newer'],
    ['ended', 'clears those of the session that sent the request', null],
  ])('on a 401 with the stored token "%s" %s', (stored, _what, left) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    localStorage.setItem('accessToken', stored);
    localStorage.setItem('refreshToken', `${stored}-refresh`);
    ApiService.handleError({
      response: { status: 401, data: {} },
      config: { headers: { Authorization: 'Bearer ended' } },
    });
    expect(localStorage.getItem('accessToken')).toBe(left);
    expect(localStorage.getItem('refreshToken')).toBe(left && `${left}-refresh`);
    localStorage.clear();
  });
});
