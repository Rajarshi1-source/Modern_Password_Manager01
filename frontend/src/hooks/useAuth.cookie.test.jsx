/** The refresh of the cookie sign-in (VITE_USE_COOKIE_AUTH), when its session changes meanwhile. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import axios, { AxiosError } from 'axios';
import { act, renderHook, waitFor as until } from '@testing-library/react';

const LOGIN = '/api/auth/cookie/token/';
const REFRESH = '/api/auth/cookie/token/refresh/';
const LOGOUT = '/api/auth/cookie/token/logout/';
const realAdapter = axios.defaults.adapter;
const realLocation = window.location;

const jwt = (userId, name) => `h.${btoa(JSON.stringify({ user_id: userId, name }))}.s`;
const OLD = jwt(1, 'old');
const FRESH = jwt(1, 'fresh');

let sent; // requests in flight or answered, oldest first
let cookie; // the service under test
let store;
let hook;

const waitFor = (url, nth = 0) => vi.waitFor(() => {
  const found = sent.filter((r) => r.url === url)[nth];
  expect(found).toBeDefined();
  return found;
});
const settled = () => new Promise((resolve) => { setTimeout(resolve, 0); });

/** One request at a time, like the browser's. */
function fakeLocks() {
  let last = Promise.resolve();
  return {
    request: (_name, { signal }, run) => {
      const mine = last.then(() => (signal?.aborted ? null : run()));
      last = mine.catch(() => {});
      const stopped = new Promise((_resolve, reject) => {
        signal?.addEventListener('abort', () => reject(signal.reason));
      });
      return Promise.race([mine, stopped]);
    },
  };
}

beforeEach(async () => {
  localStorage.clear();
  sessionStorage.clear();
  sent = [];
  delete window.location;
  window.location = { href: '/vault' };
  vi.stubGlobal('navigator', { ...window.navigator, locks: fakeLocks() });
  axios.defaults.adapter = (config) => new Promise((resolve, reject) => {
    const answer = (status, data = {}) => {
      const response = { status, data, headers: {}, config };
      if (status < 400) resolve(response);
      else reject(new AxiosError('refused', 'ERR', config, null, response));
    };
    const cancelled = () => reject(new AxiosError('cancelled', 'ERR_CANCELED', config));
    config.signal?.addEventListener('abort', cancelled);
    if ([LOGIN, REFRESH, LOGOUT].includes(config.url)) sent.push({ url: config.url, timeout: config.timeout, answer });
    else answer(config.headers.Authorization === `Bearer ${OLD}` ? 401 : 200);
  });
  vi.stubEnv('VITE_USE_COOKIE_AUTH', 'true');
  vi.resetModules();
  // The hook adds its interceptors when loaded; the ones of the last test go.
  axios.interceptors.request.clear();
  axios.interceptors.response.clear();
  hook = await import('./useAuth');
  cookie = await import('../services/cookieAuthService');
  store = await import('../services/tokenStore');
  store.setAccessToken(OLD);
});

afterEach(() => {
  axios.defaults.adapter = realAdapter;
  window.location = realLocation;
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

const requestsDuringRefresh = async (failed = (err) => err.response.status) => {
  const first = axios.post('/api/a/').catch(failed);
  await waitFor(REFRESH);
  const waiting = axios.get('/api/b/').catch(failed);
  await settled();
  return [first, waiting];
};

describe('a cookie refresh', () => {
  it('retries the requests that waited for it', async () => {
    const requests = await requestsDuringRefresh();
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    expect((await Promise.all(requests)).map((r) => r.status)).toEqual([200, 200]);
    expect(store.getAccessToken()).toBe(FRESH);
  });

  it('is cancelled by a sign-out, and the requests that waited fail', async () => {
    const requests = await requestsDuringRefresh();
    const signedOut = cookie.logoutWithCookie();
    expect(await Promise.all(requests)).toEqual([401, 401]);
    (await waitFor(LOGOUT)).answer(200);
    await signedOut;
    expect(store.getAccessToken()).toBeNull();
    expect(window.location.href).toBe('/vault');
  });

  it.each([
    ['the session ends', () => store.clearAccessToken(), true],
    ['30 seconds pass', () => vi.advanceTimersByTime(30000), false],
  ])('stops waiting for another tab when %s', async (_name, stop, sessionChanged) => {
    let release;
    navigator.locks.request('auth-refresh-cookie', {}, () => new Promise((r) => { release = r; }));
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const refreshed = cookie.refreshAccessTokenViaCookie().catch((err) => err);
      stop();
      const err = await refreshed;
      expect(err).toBeTruthy();
      expect(err instanceof cookie.SessionChangedError).toBe(sessionChanged);
    } finally {
      vi.useRealTimers();
    }
    release();
    await settled();
    expect(sent).toEqual([]);
  });

  it('has its full time once the wait for another tab is over', async () => {
    let release;
    navigator.locks.request('auth-refresh-cookie', {}, () => new Promise((r) => { release = r; }));
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    let refreshed;
    try {
      refreshed = cookie.refreshAccessTokenViaCookie().catch((err) => err);
      await vi.advanceTimersByTimeAsync(29000);
      release();
      await vi.advanceTimersByTimeAsync(29000);
    } finally {
      vi.useRealTimers();
    }
    const request = await waitFor(REFRESH);
    expect(request.timeout).toBe(30000);
    request.answer(200, { access: FRESH });
    expect(await refreshed).toBe(FRESH);
  });

  it('leaves the session signed in to since alone', async () => {
    const requests = await requestsDuringRefresh();
    const signedOut = cookie.logoutWithCookie();
    (await waitFor(LOGOUT)).answer(200);
    await signedOut;
    const signedIn = cookie.loginWithCookie({ username: 'new', password: 'v' });
    (await waitFor(LOGIN)).answer(200, { access: jwt(2, 'new') });
    await signedIn;
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    expect(await Promise.all(requests)).toEqual([401, 401]);
    expect(store.getAccessToken()).toBe(jwt(2, 'new'));
    expect(window.location.href).toBe('/vault');
  });

  it('drops an answer that arrives as the session ends', async () => {
    const refreshed = cookie.refreshAccessTokenViaCookie().catch((err) => err);
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    store.clearAccessToken();
    expect(await refreshed).toBeInstanceOf(cookie.SessionChangedError);
    expect(store.getAccessToken()).toBeNull();
  });

  it('that waited for a sign-in is not sent', async () => {
    const signedIn = cookie.loginWithCookie({ username: 'new', password: 'v' });
    const refreshed = cookie.refreshAccessTokenViaCookie().catch((err) => err);
    (await waitFor(LOGIN)).answer(200, { access: jwt(2, 'new') });
    await signedIn;
    expect(await refreshed).toBeInstanceOf(cookie.SessionChangedError);
    expect(sent.map((r) => r.url)).toEqual([LOGIN]);
    expect(store.getAccessToken()).toBe(jwt(2, 'new'));
  });

  it('that is refused does not cancel the next one, which waits its turn', async () => {
    const first = cookie.refreshAccessTokenViaCookie();
    const second = cookie.refreshAccessTokenViaCookie();
    await waitFor(REFRESH);
    await settled();
    expect(sent).toHaveLength(1);
    sent[0].answer(401);
    expect(await first).toBeNull();
    (await waitFor(REFRESH, 1)).answer(200, { access: FRESH });
    expect(await second).toBe(FRESH);
    expect(store.getAccessToken()).toBe(FRESH);
  });

  it('signs the tab out if another tab signed in to another account', async () => {
    const [request, waiting] = await requestsDuringRefresh((err) => err.message);
    (await waitFor(REFRESH)).answer(200, { access: jwt(2, 'other') });
    expect(await request).toBe('Cookie session could not be refreshed');
    expect(await waiting).toBe('refused');
    expect(store.getAccessToken()).toBeNull();
    expect(window.location.href).toBe('/');
    expect(sent.map((r) => r.url)).toEqual([REFRESH]); // the other session is not signed out
  });

  it('that fails for an outage does not say that the session of a kept page ended', async () => {
    const release = (await import('../utils/keepPage')).keepPage();
    const requests = await requestsDuringRefresh();
    (await waitFor(REFRESH)).answer(503);
    expect(await Promise.all(requests)).toEqual([503, 503]);
    release();
    expect(window.location.href).toBe('/vault');
    const again = axios.post('/api/a/');
    (await waitFor(REFRESH, 1)).answer(200, { access: FRESH });
    expect((await again).status).toBe(200);
  });

  describe('on a page that is kept after its session ended', () => {
    let release;
    beforeEach(async () => {
      release = (await import('../utils/keepPage')).keepPage();
      const request = axios.post('/api/a/').catch((err) => err.response.status);
      (await waitFor(REFRESH)).answer(401);
      expect(await request).toBe(401);
      expect(window.location.href).toBe('/vault');
    });

    it('never goes on as another account', async () => {
      localStorage.setItem('accessToken', 'oauth-access'); // another tab's
      localStorage.setItem('refreshToken', 'oauth-refresh');
      const request = axios.post('/api/a/').catch((err) => err.response.status);
      (await waitFor(REFRESH, 1)).answer(200, { access: jwt(2, 'other') });
      expect(await request).toBe(401);
      expect(window.location.href).toBe('/vault');
      release();
      expect(window.location.href).toBe('/');
    });

    it('goes on after another account was refused, once its own has the cookie again', async () => {
      const refused = axios.post('/api/a/').catch((err) => err.response.status);
      (await waitFor(REFRESH, 1)).answer(200, { access: jwt(2, 'other') });
      expect(await refused).toBe(401);
      const request = axios.post('/api/a/');
      (await waitFor(REFRESH, 2)).answer(200, { access: FRESH });
      expect((await request).status).toBe(200);
    });

    it('goes on once the same account signs in through OAuth, which sets no cookie', async () => {
      localStorage.setItem('accessToken', FRESH);
      localStorage.setItem('refreshToken', 'social-refresh');
      const request = axios.post('/api/a/');
      (await waitFor(REFRESH, 1)).answer(401);
      expect((await request).config.headers.Authorization).toBe(`Bearer ${FRESH}`);
      expect(store.getAccessToken()).toBeNull();
      release();
      expect(window.location.href).toBe('/vault');
    });

    it('goes on once the same account signs in again', async () => {
      const request = axios.post('/api/a/');
      (await waitFor(REFRESH, 1)).answer(200, { access: FRESH });
      expect((await request).status).toBe(200);
      release();
      expect(window.location.href).toBe('/vault');
    });
  });

  it.each([
    ['refused', 401, {}],
    ['for another account', 200, { access: jwt(2, 'other') }],
  ])('%s does not take over a sign-in another tab stored', async (_name, status, data) => {
    localStorage.setItem('accessToken', 'oauth-access');
    localStorage.setItem('refreshToken', 'oauth-refresh');
    const request = axios.post('/api/a/').catch((err) => err.message);
    (await waitFor(REFRESH)).answer(status, data);
    expect(await request).toBe('Cookie session could not be refreshed');
    expect(store.getAccessToken()).toBeNull();
    expect(localStorage.getItem('refreshToken')).toBe('oauth-refresh');
  });

  it('the app asked for does not sign that other tab out either', async () => {
    const { result } = renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider });
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    await until(() => expect(result.current.isAuthenticated).toBe(true));
    localStorage.setItem('refreshToken', 'oauth-refresh');
    await act(async () => {
      const asked = result.current.refreshToken().catch((err) => err);
      (await waitFor(REFRESH, 1)).answer(200, { access: jwt(2, 'other') });
      expect(await asked).toBeInstanceOf(Error);
    });
    expect(result.current.isAuthenticated).toBe(false);
    expect(store.getAccessToken()).toBeNull();
    expect(sent.map((r) => r.url)).toEqual([REFRESH, REFRESH]);
    expect(localStorage.getItem('refreshToken')).toBe('oauth-refresh');
  });

  it('does not let requests continue with a sign-in another tab stored meanwhile', async () => {
    store.clearAccessToken();
    localStorage.setItem('accessToken', OLD);
    localStorage.setItem('refreshToken', 'mine');
    const [request, waiting] = await requestsDuringRefresh();
    localStorage.setItem('accessToken', 'oauth-access');
    localStorage.setItem('refreshToken', 'oauth-refresh');
    (await waitFor(REFRESH)).answer(401);
    expect(await Promise.all([request, waiting])).toEqual([401, 401]);
    expect(localStorage.getItem('refreshToken')).toBe('oauth-refresh');
    expect(window.location.href).toBe('/vault');
  });

  it('that refused another account keeps it closed in this tab until it signs in', async () => {
    const refreshed = cookie.refreshAccessTokenViaCookie();
    (await waitFor(REFRESH)).answer(200, { access: jwt(2, 'other') });
    expect(await refreshed).toBeNull();
    localStorage.setItem('accessToken', 'oauth-access'); // another tab's
    const reload = async () => {
      vi.resetModules();
      axios.interceptors.request.clear();
      axios.interceptors.response.clear();
      hook = await import('./useAuth');
      cookie = await import('../services/cookieAuthService');
      return renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider }).result;
    };
    for (let i = 0; i < 2; i += 1) {
      const page = await reload();
      await until(() => expect(page.current.isLoading).toBe(false));
      expect(page.current.isAuthenticated).toBe(false);
    }
    expect(await cookie.refreshAccessTokenViaCookie()).toBeNull();
    expect(sent).toHaveLength(1);
    expect(localStorage.getItem('accessToken')).toBe('oauth-access');

    const signedIn = cookie.loginWithCookie({ username: 'other', password: 'v' });
    (await waitFor(LOGIN)).answer(200, { access: jwt(2, 'other') });
    await signedIn;
    localStorage.clear();
    const page = await reload();
    (await waitFor(REFRESH, 1)).answer(200, { access: jwt(2, 'other') });
    await until(() => expect(page.current.isAuthenticated).toBe(true));
  });

  it('that refused the cookie does not lock out a stored sign-in', async () => {
    store.clearAccessToken();
    localStorage.setItem('accessToken', OLD);
    const refreshed = cookie.refreshAccessTokenViaCookie();
    (await waitFor(REFRESH)).answer(200, { access: jwt(2, 'other') });
    expect(await refreshed).toBeNull();
    expect((await import('../utils/authStorage')).isCookieRefused()).toBe(false);
  });

  it('that refuses another account is remembered even if the storage is full', async () => {
    const first = cookie.refreshAccessTokenViaCookie();
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    await first;
    const { setItem } = Storage.prototype;
    const full = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function set(key, value) {
      if ((this.getItem(key) ?? '').length < value.length) throw new Error('QuotaExceededError');
      setItem.call(this, key, value);
    });
    const second = cookie.refreshAccessTokenViaCookie();
    (await waitFor(REFRESH, 1)).answer(200, { access: jwt(2, 'other') });
    expect(await second).toBeNull();
    full.mockRestore();
    expect((await import('../utils/authStorage')).isCookieRefused()).toBe(true);
  });

  it('is possible again after a sign-in that stores its token', async () => {
    const storage = await import('../utils/authStorage');
    storage.refuseCookie();
    storage.setSessionToken('accessToken', 'oauth-access');
    expect(storage.isCookieRefused()).toBe(false);
  });

  describe('when the page opens', () => {
    const open = async (key) => {
      store.clearAccessToken();
      localStorage.setItem(key, OLD);
      const { result } = renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider });
      (await waitFor(REFRESH)).answer(200, { access: jwt(2, 'cookie') });
      return result;
    };

    it('signs in to the account of the cookie, whatever an unused `token` says', async () => {
      const result = await open('token');
      await until(() => expect(result.current.isAuthenticated).toBe(true));
      expect(store.getAccessToken()).toBe(jwt(2, 'cookie'));
    });

    it('leaves a sign-in stored since the cookie was set in place', async () => {
      const result = await open('accessToken');
      await waitFor(REFRESH, 1); // OLD is answered with a 401
      expect(store.getAccessToken()).toBeNull();
      expect(result.current.isAuthenticated).toBe(false);
      expect(localStorage.getItem('accessToken')).toBe(OLD);
    });
  });

  it('for another account does not answer for an OAuth sign-in that keeps the page', async () => {
    const adapter = axios.defaults.adapter;
    const profiles = []; // the token of each profile request
    axios.defaults.adapter = (config) => {
      if (config.url === '/api/auth/me/') profiles.push(config.headers.Authorization);
      return adapter(config);
    };
    const { result } = renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider });
    (await waitFor(REFRESH)).answer(200, { access: OLD }); // its profile is answered with a 401
    await until(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.isAuthenticated).toBe(false);

    const SOCIAL = jwt(2, 'social');
    localStorage.setItem('accessToken', SOCIAL);
    act(() => result.current.restoreSession());
    (await waitFor(REFRESH, 1)).answer(200, { access: FRESH });
    await until(() => expect(result.current.isAuthenticated).toBe(true));
    expect(profiles).toEqual([`Bearer ${OLD}`, `Bearer ${SOCIAL}`]);
  });

  it('for another account is refused by a tab signed in through OAuth', async () => {
    store.clearAccessToken();
    localStorage.setItem('token', OLD);
    const refreshed = cookie.refreshAccessTokenViaCookie();
    (await waitFor(REFRESH)).answer(200, { access: jwt(2, 'cookie') });
    expect(await refreshed).toBeNull();
    expect(store.getAccessToken()).toBeNull();
  });

  it('works where the browser has no locks', async () => {
    vi.stubGlobal('navigator', {});
    const refreshed = cookie.refreshAccessTokenViaCookie();
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    expect(await refreshed).toBe(FRESH);
  });
});

describe('a cookie sign-out', () => {
  it('reaches the server even if the stored tokens cannot be cleared', async () => {
    const { result } = renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider });
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    await until(() => expect(result.current.isAuthenticated).toBe(true));
    const blocked = vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => { throw new Error('blocked'); });
    await act(async () => {
      const signedOut = result.current.logout();
      (await waitFor(LOGOUT)).answer(503);
      expect(await signedOut).toBe(false);
    });
    blocked.mockRestore();
    expect(result.current.isAuthenticated).toBe(false);
  });

  it('does not open the cookie session of another tab for a background request', async () => {
    const { result } = renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider });
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    await until(() => expect(result.current.isAuthenticated).toBe(true));
    await act(async () => {
      const signedOut = result.current.logout();
      (await waitFor(LOGOUT)).answer(200);
      await signedOut;
    });
    const adapter = axios.defaults.adapter;
    axios.defaults.adapter = (config) => adapter(config.url === '/api/a/'
      ? { ...config, headers: { Authorization: `Bearer ${OLD}` } } : config); // answered with 401
    const status = axios.get('/api/a/').catch((err) => err.response.status);
    await settled();
    await settled();
    expect(sent.filter((r) => r.url === REFRESH)).toHaveLength(1); // the one of the start
    expect(await status).toBe(401);
  });

  it.each([[200, true], [503, false]])('answered with %s reports %s', async (status, ended) => {
    const signedOut = cookie.logoutWithCookie();
    (await waitFor(LOGOUT)).answer(status);
    expect(await signedOut).toBe(ended);
    expect(store.getAccessToken()).toBeNull();
  });

  it.each([
    ['leaves the cookie of another account alone', 200, { access: jwt(2, 'other') }, false],
    ['ends the cookie session too if it may be its own', 503, {}, true],
  ])('of a stored sign-in revokes it, and %s', async (_name, status, data, endsCookie) => {
    store.clearAccessToken();
    const { result } = renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider });
    (await waitFor(REFRESH)).answer(401);
    await until(() => expect(result.current.isLoading).toBe(false));
    localStorage.setItem('refreshToken', 'oauth-refresh');
    const refreshed = cookie.refreshAccessTokenViaCookie(OLD).catch(() => null);
    (await waitFor(REFRESH, 1)).answer(status, data);
    expect(await refreshed).toBeNull();
    const post = vi.spyOn(axios, 'post');
    await act(async () => {
      const signedOut = result.current.logout();
      if (endsCookie) (await waitFor(LOGOUT)).answer(200);
      expect(await signedOut).toBe(true);
    });
    expect(post).toHaveBeenCalledWith('/api/auth/token/blacklist/', { refresh: 'oauth-refresh' }, expect.anything());
    post.mockRestore();
    expect(sent.some((r) => r.url === LOGOUT)).toBe(endsCookie);
    expect(localStorage.getItem('refreshToken')).toBeNull();
    // Nor does this tab open the other account next.
    expect((await import('../utils/authStorage')).isCookieRefused()).toBe(!endsCookie);
  });

  it.each([
    ['leaves the stored sign-in of another account alone', 2, false],
    ['ends a stored sign-in to its own account too', 1, true],
  ])('%s', async (_name, userId, endsStored) => {
    store.clearAccessToken();
    const { result } = renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider });
    (await waitFor(REFRESH)).answer(200, { access: jwt(userId, 'cookie') });
    await until(() => expect(result.current.isAuthenticated).toBe(true));
    localStorage.setItem('refreshToken', OLD); // account 1, signed in to in another tab
    const post = vi.spyOn(axios, 'post');
    await act(async () => {
      const signedOut = result.current.logout();
      (await waitFor(LOGOUT)).answer(200);
      expect(await signedOut).toBe(true);
    });
    expect(post.mock.calls.some(([url]) => url === '/api/auth/token/blacklist/')).toBe(endsStored);
    post.mockRestore();
    expect(result.current.isAuthenticated).toBe(false);
    expect(store.getAccessToken()).toBeNull();
    expect(localStorage.getItem('refreshToken')).toBe(endsStored ? null : OLD);
    // A reload must not open the other tab's account here.
    expect((await import('../utils/authStorage')).isCookieRefused()).toBe(!endsStored);
  });

  it('clears the stored tokens at once, and keeps those another tab stores meanwhile', async () => {
    const { result } = renderHook(() => hook.useAuth(), { wrapper: hook.AuthProvider });
    (await waitFor(REFRESH)).answer(200, { access: FRESH });
    await until(() => expect(result.current.isAuthenticated).toBe(true));
    localStorage.setItem('refreshToken', 'before-the-cookie');
    await act(async () => {
      const signedOut = result.current.logout();
      expect(localStorage.getItem('refreshToken')).toBeNull();
      const request = await waitFor(LOGOUT);
      localStorage.setItem('refreshToken', 'oauth-refresh');
      request.answer(200);
      await signedOut;
    });
    expect(result.current.isAuthenticated).toBe(false);
    expect(store.getAccessToken()).toBeNull();
    expect(localStorage.getItem('refreshToken')).toBe('oauth-refresh');
  });
});
