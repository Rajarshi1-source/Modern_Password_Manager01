import { AxiosError } from 'axios';
import { userIdOf } from '../services/cookieAuthService';
import { getAccessToken } from '../services/tokenStore';
import { isCookieRefused, refuseCookie } from './authStorage';

/**
 * The account this tab belongs to, and views that hold the only copy of something, such
 * as a typed secret or the key from a link.
 *
 * All tabs share the tokens in localStorage, so another tab can replace them with another
 * account's. This tab still shows, and holds the vault key of, the account it signed in
 * to: it sends nothing as the other one, and is left for the sign-in form, which drops the
 * key. While a view is open, neither that nor a request that finds the session ended, also
 * a background one, may leave the page; it is left when the view closes.
 */
let views = 0;
let owner; // the Authorization header of the account the tab belongs to
let over; // the header of its session, once that has ended while a view was open
let signedOut = false; // by the user, in this tab

/** Whether this tab shows the sign-in form instead of the account signed in in another
 *  tab, or after a sign-out here: the stored tokens are not its own, for background
 *  requests either. */
export const ignoresStoredTokens = () => !owner && (signedOut || isCookieRefused());

/** The Authorization header of the session stored now, whichever account it is of. */
export const currentHeader = () => {
  const token = getAccessToken() || (ignoresStoredTokens() ? null
    : localStorage.getItem('accessToken') || localStorage.getItem('token'));
  return token ? `Bearer ${token}` : undefined;
};

/** Called when this tab signs in; without a header it is as newly opened. */
export const bindTab = (authorization) => {
  owner = authorization;
  over = undefined;
  signedOut = false;
};

/** Called when this tab signs out. Until it signs in again or is reloaded, a token
 *  stored from now on is another tab's. */
export const signOutTab = () => {
  bindTab();
  signedOut = true;
};

/** Whether another account than the tab's is signed in, say from another tab. */
export const isOtherAccount = (current = currentHeader()) => Boolean(
  owner && current && current !== owner && userIdOf(current) !== userIdOf(owner),
);

const leave = () => {
  if (isOtherAccount()) {
    // Without this the reloaded page would open the other account.
    try { refuseCookie(); } catch { /* full storage: the key must go all the same */ }
  }
  window.location.href = '/';
};

/** As `isOtherAccount`. If so, the tab is left, unless a view keeps it open for now. */
export const refusesOtherAccount = (current) => {
  if (!isOtherAccount(current)) return false;
  if (!views) leave();
  return true;
};

/** For useEffect: holds the page until the returned function is called. It is left then
 *  if its session is over or another account signed in. */
export const keepPage = () => {
  views += 1;
  if (!owner) owner = currentHeader();
  return () => {
    views -= 1;
    if (views > 0) return;
    const mustLeave = over || isOtherAccount();
    over = undefined;
    if (mustLeave) leave();
  };
};

export const isPageKept = () => views > 0;

/** Whether a 401 must neither reload the page nor end the session stored now: the page is
 *  kept, is left already, or shows the sign-in form. */
export const staysAfter401 = () => isPageKept() || refusesOtherAccount() || ignoresStoredTokens();

/** The header of the tab's account, for comparing accounts, or undefined. */
export const pageOwner = () => owner;

/** The session of the kept page is over.
 *  @param {string} [authorization]  the header it sent; none if the tokens were gone already */
export const leaveWhenReleased = (authorization) => {
  if (views) over = authorization || owner; // no owner: nobody was signed in
};

/** For request interceptors, once the Authorization header is set: the tab goes on as
 *  usual when its account signs in again, and sends nothing as another one that did. */
export const checkAccount = (config) => {
  // authHeader() leaves the header out for another account: that must not go out unsigned.
  const current = config.headers.Authorization || currentHeader();
  if (!current) return;
  if (views && !owner) owner = current;
  if (refusesOtherAccount(current)) {
    config._retry = true; // no refresh: it would be the other account's
    config._noAuthRedirect = true;
    throw new AxiosError('Another account signed in',
      'ERR_BAD_REQUEST', config, null, { status: 401, data: {}, headers: {}, config });
  }
  if (current !== over) over = undefined;
};
