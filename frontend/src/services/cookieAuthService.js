/**
 * cookieAuthService.js — client for the HttpOnly-cookie refresh-token
 * endpoints (`/api/auth/cookie/token/`, `.../refresh/`, `.../logout/`).
 *
 * Pairs with:
 *   * Backend:  auth_module/cookie_auth_view.py
 *   * Frontend: services/tokenStore.js (in-memory access token)
 *
 * The functions here are the ONLY places that know how to mint or
 * destroy an access token in the cookie-based flow. UI code calls
 * `loginWithCookie()` / `logoutWithCookie()`; the axios interceptor
 * calls `refreshAccessTokenViaCookie()` on 401 (or proactively when
 * the in-memory token is near expiry).
 *
 * `withCredentials: true` is required so the browser actually
 * includes the HttpOnly refresh cookie on these requests — axios
 * does NOT do this by default. We set it explicitly per call instead
 * of mutating `axios.defaults` so other API surfaces (vault,
 * social-recovery, etc.) are unaffected.
 *
 * `X-Requested-With: XMLHttpRequest` is required by the refresh
 * endpoint as a belt-and-suspenders check on top of SameSite=Strict.
 * See cookie_auth_view.py for the rationale.
 */
import axios from 'axios';

import {
  setAccessToken,
  clearAccessToken,
  getAccessToken,
  sessionSignal,
} from './tokenStore';
import { authHeader } from '../utils/authHeader';
import { acceptCookie, isCookieRefused, refuseCookie } from '../utils/authStorage';

const COOKIE_LOGIN_URL = '/api/auth/cookie/token/';
const COOKIE_REFRESH_URL = '/api/auth/cookie/token/refresh/';
const COOKIE_LOGOUT_URL = '/api/auth/cookie/token/logout/';

// SimpleJWT default access lifetime is 15 minutes; cookieAuth_view.py
// inherits that. We pass the hint to tokenStore so the interceptor can
// pre-emptively refresh before the next request.
const ACCESS_TOKEN_LIFETIME_SECONDS = 15 * 60;

const _commonHeaders = {
  // Marks the request as same-origin XHR. The backend's refresh
  // endpoint refuses calls without this header on top of the
  // SameSite=Strict cookie check.
  'X-Requested-With': 'XMLHttpRequest',
};

// Finite: these requests hold the lock below, and initAuth awaits a refresh at
// startup while App.jsx gates every route on it.
const TIMEOUT_MS = 30000;

/** The session a refresh was started for ended, or was replaced by another, while
 *  the refresh was in flight: its answer must not touch the tokens stored now. */
export class SessionChangedError extends Error {}

// All tabs share the refresh cookie, so one request at a time may change it.
// Otherwise a late refresh could overwrite the cookie of a newer sign-in, and of two
// tabs refreshing together the second would be refused. Browsers offer the lock on
// HTTPS and localhost only; elsewhere requests run as they come.
// `signal` ends the wait for it.
const withCookieLock = (run, signal) => (
  typeof navigator !== 'undefined' && navigator.locks?.request
    ? navigator.locks.request('auth-refresh-cookie', signal ? { signal } : {}, run)
    : run()
);

// The cookie was last seen to belong to another account than this tab's, which is
// signed in with stored tokens (OAuth). Its session is not this tab's to end.
let isOthersCookie = false;

/** The account a JWT names, or null. Only compares tokens; the server verifies them. */
export function userIdOf(token) {
  try {
    const payload = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    return String(JSON.parse(atob(payload)).user_id);
  } catch {
    return null;
  }
}

/**
 * Log in via the cookie endpoint. On success the backend sets the
 * HttpOnly refresh cookie and returns the access token in the JSON
 * body; we store the access token in memory.
 *
 * @param {{username: string, password: string, legacy_password?: string}} credentials
 *   `password` is the login verifier (services/loginVerifier.js);
 *   `legacy_password` is sent only to switch a legacy account over.
 * @returns {Promise<{access: string, user?: object}>}
 */
export async function loginWithCookie({ username, password, legacy_password }) {
  const resp = await withCookieLock(() => axios.post(
    COOKIE_LOGIN_URL,
    legacy_password ? { username, password, legacy_password } : { username, password },
    {
      // Include the (initially empty) cookie jar so the response
      // Set-Cookie is accepted by the browser.
      withCredentials: true,
      headers: _commonHeaders,
      timeout: TIMEOUT_MS,
    },
  ));
  const { access, user } = resp.data || {};
  if (!access) {
    throw new Error('cookie login: backend response missing access token');
  }
  clearAccessToken(); // a refresh waiting since before this sign-in is not its own
  setAccessToken(access, ACCESS_TOKEN_LIFETIME_SECONDS);
  acceptCookie(); // it is this tab's again
  isOthersCookie = false;
  return { access, user };
}

/**
 * Ask the backend to mint a new access token from the refresh
 * cookie. The cookie is rotated in place (Set-Cookie on the
 * response) and the new access token is stored in memory.
 *
 * Returns `null` if the refresh cookie is missing or expired, or now
 * belongs to another account (signed in to in another tab) — the
 * caller should treat that as "logged out". The refused access token
 * stays until the caller clears it: a page that stays open
 * (utils/keepPage.js) still belongs to that account, so a later refresh
 * must not take the cookie of another one. Does not throw on
 * 401 (the expected unauthenticated path). Throws SessionChangedError
 * if this tab's session ended meanwhile.
 *
 * @param {string | null} [current] - a token of the account this tab is signed in
 *   to; null when it is signed in to none yet, and takes the cookie's.
 * @returns {Promise<string | null>} the new access token, or null
 */
export async function refreshAccessTokenViaCookie(current = authHeader().Authorization) {
  // A page kept after its session ended still has that session's token to compare
  // with, so its account may have the cookie again.
  if (isCookieRefused() && getAccessToken() === null) return null;
  const signal = sessionSignal();
  const userId = userIdOf(current);
  // A stored sign-in goes on without the cookie; this tab then has nothing to refuse.
  const isCookieSession = getAccessToken() !== null;
  // Stops the refresh when the session ends, or the wait for the lock takes too long.
  const stop = new AbortController();
  const end = () => stop.abort();
  signal.addEventListener('abort', end);
  const timer = setTimeout(end, TIMEOUT_MS);
  try {
    const resp = await withCookieLock(() => {
      // The request has its own limit: cut short by the wait, it could lose the
      // new cookie after the server has replaced the old one.
      clearTimeout(timer);
      return axios.post(
        COOKIE_REFRESH_URL,
        null,
        {
          withCredentials: true,
          headers: _commonHeaders,
          signal: stop.signal,
          timeout: TIMEOUT_MS,
          // Don't let an interceptor recursively trigger a refresh on
          // the refresh call itself. Callers that wire up an axios
          // interceptor should skip `config.url === COOKIE_REFRESH_URL`.
        },
      );
    }, stop.signal);
    if (signal.aborted) throw new SessionChangedError();
    const { access } = resp.data || {};
    // This tab shows, and holds the vault key of, the account it signed in to.
    if (!access || (userId && userIdOf(access) !== userId)) {
      isOthersCookie = Boolean(access);
      if (access && isCookieSession) refuseCookie();
      return null;
    }
    setAccessToken(access, ACCESS_TOKEN_LIFETIME_SECONDS);
    acceptCookie();
    isOthersCookie = false;
    return access;
  } catch (err) {
    if (signal.aborted) throw new SessionChangedError();
    const status = err?.response?.status;
    if (status === 401) {
      // Backend already cleared the cookie if it was malformed; the
      // user is logged out.
      isOthersCookie = false;
      return null;
    }
    // Network errors / 5xx bubble — these aren't an
    // "unauthenticated" signal, the caller may want to retry.
    throw err;
  } finally {
    clearTimeout(timer);
    signal.removeEventListener('abort', end);
  }
}

/**
 * Log out via the cookie endpoint. Blacklists the refresh token
 * server-side (if the blacklist app is installed) and clears the
 * cookie. Always clears the in-memory access token, even on network
 * failure — the user wanted to log out and that intent is honoured
 * locally regardless of whether the backend round-trip succeeds.
 * Another account's cookie is refused instead, so this tab does not open it next.
 *
 * @returns {Promise<boolean>} whether the server confirmed it
 */
export async function logoutWithCookie() {
  clearAccessToken(); // before the request too: cancels a refresh in flight
  try {
    if (isOthersCookie) {
      refuseCookie();
      return true;
    }
    await withCookieLock(() => axios.post(
      COOKIE_LOGOUT_URL,
      null,
      { withCredentials: true, headers: _commonHeaders, timeout: TIMEOUT_MS },
    ));
    return true;
  } catch {
    return false; // not thrown: local cleanup must always run
  } finally {
    clearAccessToken();
  }
}

/**
 * Re-export for the axios interceptor convenience — keeps the
 * "access token lives here" invariant searchable from one spot.
 */
export { getAccessToken };
