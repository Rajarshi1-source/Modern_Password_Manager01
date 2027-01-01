import { AxiosError } from 'axios';
import { userIdOf } from '../services/cookieAuthService';
import { authHeader } from './authHeader';

/**
 * Views that hold the only copy of something, such as a typed secret or the key from
 * a link. While one is open, a request that finds the session ended, also a background
 * one, must not leave the page.
 */
let views = 0;
let owner; // the Authorization header of the account the page belongs to
let over; // the header of its session, once that has ended

/** Whether another account than the kept page's is signed in, say from another tab. */
export const isOtherAccount = (current = authHeader().Authorization) => Boolean(
  owner && current && current !== owner && userIdOf(current) !== userIdOf(owner),
);

/** For useEffect: holds the page, for the account signed in now, until the returned
 *  function is called. The page has the vault key of that account, so it is left then
 *  if its session is over or another account signed in. */
export const keepPage = () => {
  views += 1;
  if (!owner) owner = authHeader().Authorization;
  return () => {
    views -= 1;
    if (views > 0) return;
    const leave = over || isOtherAccount();
    owner = undefined;
    over = undefined;
    if (leave) window.location.href = '/';
  };
};

export const isPageKept = () => views > 0;

/** The header of the kept page's account, for comparing accounts, or undefined. */
export const pageOwner = () => owner;

/** The session of the kept page is over.
 *  @param {string} [authorization]  the header it sent; none if the tokens were gone already */
export const leaveWhenReleased = (authorization) => {
  if (views) over = authorization || owner; // no owner: nobody was signed in
};

/** For request interceptors, once the Authorization header is set: a kept page goes on as
 *  usual when its account signs in again, and sends nothing as another one that did. */
export const checkAccount = (config) => {
  const current = config.headers.Authorization;
  if (!views || !current) return;
  if (!owner) owner = current;
  if (isOtherAccount(current)) {
    config._retry = true; // no refresh: it would be the other account's
    config._noAuthRedirect = true;
    throw new AxiosError('Another account signed in',
      'ERR_BAD_REQUEST', config, null, { status: 401, data: {}, headers: {}, config });
  }
  if (current !== over) over = undefined;
};
