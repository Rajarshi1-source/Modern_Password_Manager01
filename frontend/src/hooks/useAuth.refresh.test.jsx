import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import axios, { AxiosError } from 'axios';
import { act, renderHook, waitFor } from '@testing-library/react';
import { AuthProvider, useAuth } from './useAuth';
import ApiService, { api } from '../services/api';
import { keepPage } from '../utils/keepPage';

const REFRESH_URL = '/api/auth/token/refresh/';
const realAdapter = axios.defaults.adapter;
const realLocation = window.location;
let refresh; // settles the refresh request in flight

const answer = (config, status, data = {}) => {
  const response = { status, data, headers: {}, config };
  return status < 400 ? response
    : Promise.reject(new AxiosError('refused', 'ERR', config, null, response));
};
const signIn = (name) => {
  localStorage.setItem('accessToken', `${name}-access`);
  localStorage.setItem('refreshToken', `${name}-refresh`);
};
const stored = () => [localStorage.getItem('accessToken'), localStorage.getItem('refreshToken')];

beforeEach(() => {
  localStorage.clear();
  delete window.location;
  window.location = { href: '/vault' };
  axios.defaults.adapter = vi.fn(async (config) => {
    if (config.url === REFRESH_URL) {
      return new Promise((resolve) => {
        refresh = (status, data) => resolve(answer(config, status, data));
      });
    }
    return answer(config, config.headers.Authorization === 'Bearer old-access' ? 401 : 200);
  });
  signIn('old');
});

afterEach(() => {
  axios.defaults.adapter = realAdapter;
  window.location = realLocation;
});

const requestsDuringRefresh = async () => {
  const first = axios.post('/api/a/').catch((err) => err.response.status);
  await vi.waitFor(() => expect(refresh).toBeTypeOf('function'));
  const waiting = axios.get('/api/b/').catch((err) => err.response.status);
  await new Promise((resolve) => { setTimeout(resolve, 0); });
  return [first, waiting];
};

describe('a token refresh that outlives its session', () => {
  afterEach(() => { refresh = undefined; });

  it.each([
    ['refused', 401, {}],
    ['answered', 200, { access: 'late-access', refresh: 'late-refresh' }],
  ])('leaves the session signed in since alone when %s', async (_name, status, data) => {
    const requests = await requestsDuringRefresh();
    signIn('new');
    refresh(status, data);
    expect(await Promise.all(requests)).toEqual([401, 401]);
    expect(stored()).toEqual(['new-access', 'new-refresh']);
    expect(window.location.href).toBe('/vault');
  });

  it('leaves that session alone when the caller handles the error too', async () => {
    const handled = (err) => { ApiService.handleError(err); return err.response.status; };
    const first = axios.post('/api/a/').catch(handled);
    await vi.waitFor(() => expect(refresh).toBeTypeOf('function'));
    const waiting = axios.get('/api/b/').catch(handled);
    await new Promise((resolve) => { setTimeout(resolve, 0); });
    signIn('new');
    refresh(401, {});
    expect(await Promise.all([first, waiting])).toEqual([401, 401]);
    expect(stored()).toEqual(['new-access', 'new-refresh']);
    expect(window.location.href).toBe('/vault');
  });

  it('does not sign a signed-out browser in again', async () => {
    const requests = await requestsDuringRefresh();
    localStorage.clear();
    refresh(200, { access: 'late-access', refresh: 'late-refresh' });
    await Promise.all(requests);
    expect(stored()).toEqual([null, null]);
  });

  it('still retries in the same session', async () => {
    const requests = await requestsDuringRefresh();
    refresh(200, { access: 'fresh-access', refresh: 'fresh-refresh' });
    expect((await Promise.all(requests)).map((r) => r.status)).toEqual([200, 200]);
    expect(stored()).toEqual(['fresh-access', 'fresh-refresh']);
  });

  it('still signs out when its own refresh token is refused', async () => {
    const first = axios.post('/api/a/').catch((err) => err.response.status);
    await vi.waitFor(() => expect(refresh).toBeTypeOf('function'));
    refresh(401);
    expect(await first).toBe(401);
    expect(stored()).toEqual([null, null]);
    expect(window.location.href).toBe('/');
  });

  it('signs out without a refresh when its refresh token is already dead', async () => {
    localStorage.setItem('accessToken', 'valid-access');
    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));
    const adapter = axios.defaults.adapter;
    axios.defaults.adapter = vi.fn((config) => (
      config.url === '/api/auth/token/blacklist/' ? answer(config, 401) : adapter(config)));
    await act(() => result.current.logout());
    expect(axios.defaults.adapter.mock.calls.map(([config]) => config.url))
      .toEqual(['/api/auth/token/blacklist/']);
    expect(stored()).toEqual([null, null]);
    expect(result.current.isAuthenticated).toBe(false);
    expect(window.location.href).toBe('/vault');
  });

  it.each([
    ['refused', 401, {}],
    ['answered', 200, { access: 'late-access', refresh: 'late-refresh' }],
  ])('leaves it alone in a refresh the app asked for, when %s', async (_name, status, data) => {
    localStorage.setItem('accessToken', 'valid-access');
    const { result } = renderHook(() => useAuth(), { wrapper: AuthProvider });
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));
    const asked = result.current.refreshToken().catch((err) => err);
    await vi.waitFor(() => expect(refresh).toBeTypeOf('function'));
    signIn('new');
    await act(async () => {
      refresh(status, data);
      expect(await asked).toBeInstanceOf(Error);
    });
    expect(stored()).toEqual(['new-access', 'new-refresh']);
    expect(axios.defaults.adapter.mock.calls.map(([config]) => config.url))
      .not.toContain('/api/auth/token/blacklist/');
  });
});

it.each([
  ['refreshes an expired token and sends the request again', 200, { access: 'new-access' }],
  ['keeps the page when the session cannot be refreshed', 401, undefined],
])('a dead drop request %s', async (_name, status, data) => {
  refresh = undefined;
  const answered = ApiService.mesh.collect('drop-1', { access_code: 'code' })
    .then((response) => response, (err) => err.response);
  await vi.waitFor(() => expect(refresh).toBeTypeOf('function'));
  refresh(status, data);
  expect((await answered).status).toBe(status);
  expect(window.location.href).toBe('/vault');
  const bodies = axios.defaults.adapter.mock.calls.map(([c]) => c).filter((c) => c.url.includes('/collect/'));
  expect(bodies.map((c) => c.data)).toEqual(Array(status === 200 ? 2 : 1).fill('{"access_code":"code"}'));
});

it('a background request leaves the page only when nothing on it would be lost', async () => {
  const viaAxios = () => axios.post('/api/analytics/events/');
  const viaApi = () => ApiService.mesh.listDeadDrops();
  const pageAfter = async (send, status = 500) => {
    refresh = undefined;
    const answered = send().catch((err) => err);
    if (send === viaAxios) {
      await vi.waitFor(() => expect(refresh).toBeTypeOf('function'));
      refresh(status);
    }
    await answered;
    const { href } = window.location;
    window.location.href = '/vault';
    window.location.pathname = '/vault';
    return href;
  };
  window.location.pathname = '/vault';
  api.defaults.adapter = axios.defaults.adapter; // it copied the real one when it was made

  const release = keepPage();
  expect(await pageAfter(viaAxios)).toBe('/vault');
  expect(await pageAfter(viaApi)).toBe('/vault');
  expect(stored()).toEqual(['old-access', 'old-refresh']);
  release(); // that was an outage: the session may still be good
  expect(window.location.href).toBe('/vault');

  const releaseEnded = keepPage();
  expect(await pageAfter(viaAxios, 401)).toBe('/vault');
  releaseEnded(); // the page that was kept is left now
  expect(window.location.href).toBe('/');
  signIn('old');
  window.location.href = '/vault';
  expect(await pageAfter(viaAxios)).toBe('/');
  signIn('old');
  expect(await pageAfter(viaApi)).toBe('/login');
  api.defaults.adapter = realAdapter;
});

it.each([429, 503])('a refresh answered with %i is an error to try again, also for requests that waited', async (status) => {
  refresh = undefined;
  const release = keepPage();
  const requests = await requestsDuringRefresh();
  refresh(status);
  expect(await Promise.all(requests)).toEqual([status, status]);
  expect(stored()).toEqual(['old-access', 'old-refresh']);
  release();
  expect(window.location.href).toBe('/vault');
});

describe('a page that is kept after its session ended', () => {
  const jwt = (userId, name) => `h.${btoa(JSON.stringify({ user_id: userId, name }))}.s`;
  const collect = () => ApiService.mesh.collect('drop-1', { access_code: 'code' })
    .then((response) => response.status, (err) => err.response.status);
  let ended;
  let release;
  beforeEach(async () => {
    ended = true;
    refresh = undefined;
    axios.defaults.adapter = vi.fn(async (config) => {
      if (config.url === REFRESH_URL) return answer(config, 401);
      return answer(config, ended ? 401 : 200);
    });
    localStorage.setItem('accessToken', jwt(1, 'old'));
    release = keepPage();
    expect(await collect()).toBe(401);
    expect(stored()).toEqual([null, null]);
    ended = false;
    axios.defaults.adapter.mockClear();
  });

  it.each(['accessToken', 'token'])('sends nothing as another account (%s)', async (key) => {
    localStorage.setItem(key, jwt(2, 'other'));
    localStorage.setItem('refreshToken', 'other-refresh');
    expect(await collect()).toBe(401);
    expect(axios.defaults.adapter).not.toHaveBeenCalled();
    expect(localStorage.getItem('refreshToken')).toBe('other-refresh');
    release();
    expect(window.location.href).toBe('/');
  });

  it('is bound to its account by a request of the other client too', async () => {
    release();
    window.location.href = '/vault';
    localStorage.setItem('accessToken', jwt(1, 'old'));
    release = keepPage();
    ended = true;
    api.defaults.adapter = axios.defaults.adapter;
    await ApiService.mesh.listDeadDrops().catch((err) => err);
    api.defaults.adapter = realAdapter;
    ended = false;
    axios.defaults.adapter.mockClear();

    localStorage.setItem('accessToken', jwt(2, 'other'));
    expect(await collect()).toBe(401);
    expect(axios.defaults.adapter).not.toHaveBeenCalled();
    release();
    expect(window.location.href).toBe('/');
  });

  it('shows nothing of another account through the other client either', async () => {
    const list = () => ApiService.mesh.listDeadDrops().then((r) => r.status, (err) => err.response.status);
    api.defaults.adapter = axios.defaults.adapter;
    try {
      localStorage.setItem('accessToken', jwt(2, 'other'));
      expect(await list()).toBe(401);
      expect(axios.defaults.adapter).not.toHaveBeenCalled();
      expect(localStorage.getItem('accessToken')).toBe(jwt(2, 'other'));
      expect(window.location.href).toBe('/vault');

      localStorage.setItem('accessToken', jwt(1, 'new'));
      expect(await list()).toBe(200);
      release();
      expect(window.location.href).toBe('/vault');
    } finally {
      api.defaults.adapter = realAdapter;
    }
  });

  it('is still left after another try without signing in', async () => {
    ended = true;
    expect(await collect()).toBe(401);
    release();
    expect(window.location.href).toBe('/');
  });

  it('sends nothing as another account after it went on', async () => {
    localStorage.setItem('accessToken', jwt(1, 'new'));
    expect(await collect()).toBe(200);
    axios.defaults.adapter.mockClear();
    localStorage.setItem('accessToken', jwt(2, 'other'));
    expect(await collect()).toBe(401);
    expect(axios.defaults.adapter).not.toHaveBeenCalled();
    release();
    expect(window.location.href).toBe('/');
  });

  it('goes on, and is not left, once the same account signs in again', async () => {
    localStorage.setItem('accessToken', jwt(1, 'new'));
    expect(await collect()).toBe(200);
    release();
    expect(window.location.href).toBe('/vault');
  });
});

describe('a kept page whose session has not failed yet', () => {
  const jwt = (userId) => `h.${btoa(JSON.stringify({ user_id: userId }))}.s`;
  const collect = () => ApiService.mesh.collect('drop-1', { access_code: 'code' })
    .then((response) => response.status, (err) => err.response.status);
  const signInOther = () => {
    localStorage.setItem('accessToken', jwt(2));
    localStorage.setItem('refreshToken', 'other-refresh');
  };
  let release;
  beforeEach(() => {
    localStorage.setItem('accessToken', jwt(1));
    release = keepPage();
  });
  const expectOtherKept = () => {
    expect(stored()).toEqual([jwt(2), 'other-refresh']);
    expect(window.location.href).toBe('/vault');
    release();
    expect(window.location.href).toBe('/');
  };

  it('sends nothing as another account that signed in', async () => {
    signInOther();
    expect(await collect()).toBe(401);
    expect(axios.defaults.adapter).not.toHaveBeenCalled();
    expectOtherKept();
  });

  it('does not retry as another account that signs in before the 401 arrives', async () => {
    axios.defaults.adapter = vi.fn((config) => {
      signInOther();
      return answer(config, 401);
    });
    expect(await collect()).toBe(401);
    expect(axios.defaults.adapter).toHaveBeenCalledTimes(1);
    expectOtherKept();
  });

  it('is left if its session was ended in another tab', async () => {
    axios.defaults.adapter = vi.fn((config) => answer(config, 401));
    localStorage.clear();
    expect(await collect()).toBe(401);
    release();
    expect(window.location.href).toBe('/');
  });

  it('can be closed by a sign-out', () => {
    localStorage.clear();
    release();
    expect(window.location.href).toBe('/vault');
  });
});

it('a visitor without a session is not sent away when the page is released', async () => {
  localStorage.clear();
  axios.defaults.adapter = vi.fn((config) => answer(config, 401));
  const release = keepPage();
  await ApiService.mesh.collect('drop-1', { access_code: 'code' }).catch((err) => err);
  release();
  expect(window.location.href).toBe('/vault');
});

it('a refresh without an answer ends in time and keeps the stored session', async () => {
  const adapter = axios.defaults.adapter;
  axios.defaults.adapter = vi.fn((config) => (config.url === REFRESH_URL
    ? Promise.reject(new AxiosError('timeout', 'ECONNABORTED', config)) : adapter(config)));
  const err = await ApiService.mesh.collect('drop-1', { access_code: 'code' }).catch((e) => e);
  expect(err.code).toBe('ECONNABORTED'); // not the 401, which would say that the session ended
  expect(stored()).toEqual(['old-access', 'old-refresh']);
  const sent = axios.defaults.adapter.mock.calls.map(([c]) => c).find((c) => c.url === REFRESH_URL);
  expect(sent.timeout).toBe(30000);
});

it('restoreSession signs in with tokens stored after the page loaded, without a reload', async () => {
  localStorage.clear();
  const wrapper = ({ children }) => <AuthProvider>{children}</AuthProvider>;
  const { result } = renderHook(() => useAuth(), { wrapper });
  await waitFor(() => expect(result.current.isLoading).toBe(false));
  expect(result.current.isAuthenticated).toBe(false);

  signIn('social');
  act(() => result.current.restoreSession());
  expect(result.current.isLoading).toBe(true);
  await waitFor(() => expect(result.current.isAuthenticated).toBe(true));
  expect(result.current.isLoading).toBe(false);
  expect(window.location.href).toBe('/vault');
});
