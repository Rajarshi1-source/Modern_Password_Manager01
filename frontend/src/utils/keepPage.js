import { AxiosError } from 'axios';
import { userIdOf } from '../services/cookieAuthService';
import { authHeader } from './authHeader';

/**
 * Views that hold the only copy of something, such as a typed secret or the key from
 * a link. While one is open, a request that finds the session ended, also a background
 * one, must not leave the page.
 */
let views = 0;
let ended = null; // the session a request failed for meanwhile: { authorization, isOver }

/** For useEffect: holds the page until the returned function is called. */
export const keepPage = () => {
  views += 1;
  return () => {
    views -= 1;
    if (views > 0 || !ended) return;
    const { authorization, isOver } = ended;
    ended = null;
    if (isOver || userIdOf(authHeader().Authorization) !== userIdOf(authorization)) {
      window.location.href = '/';
    }
  };
};

export const isPageKept = () => views > 0;

/** A request of the kept page got a 401. The page has the vault key of that account, and
 *  another one may sign in: it is left once nothing holds it any more, if the session is
 *  over or another account signed in by then.
 *  @param {string} [authorization]  the header it sent; none if nobody was signed in
 *  @param {boolean} isOver  false if the session may only need a refresh */
export const leaveWhenReleased = (authorization, isOver) => {
  if (!views || !authorization) return;
  ended = {
    authorization: ended?.authorization ?? authorization,
    isOver: isOver || Boolean(ended?.isOver),
  };
};

/** The header of that session, for comparing accounts, or undefined. */
export const endedSession = () => ended?.authorization;

/** For request interceptors, once the Authorization header is set: the page goes on as
 *  usual when its account signs in again, and sends nothing as another one that did. */
export const checkAccount = (config) => {
  const current = config.headers.Authorization;
  if (!ended || !current || current === ended.authorization) return;
  if (userIdOf(current) !== userIdOf(ended.authorization)) {
    config._retry = true; // no refresh: it would be the other account's
    config._noAuthRedirect = true;
    throw new AxiosError('Another account signed in',
      'ERR_BAD_REQUEST', config, null, { status: 401, data: {}, headers: {}, config });
  }
  ended = null;
};
