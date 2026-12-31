/**
 * Views that hold the only copy of something, such as a typed secret or the key from
 * a link. While one is open, a request that finds the session ended, also a background
 * one, must not leave the page.
 */
let views = 0;
let ended = null; // the session that ended meanwhile: { authorization, leave }

/** For useEffect: holds the page until the returned function is called. */
export const keepPage = () => {
  views += 1;
  return () => {
    views -= 1;
    if (views > 0 || !ended) return;
    const { leave } = ended;
    ended = null;
    leave();
  };
};

export const isPageKept = () => views > 0;

/** The session ended while the page is kept: leaves it once nothing holds it any more.
 *  Until then it has the vault key of that account, and another one may sign in.
 *  @param {string} authorization  the header that session sent */
export const leaveWhenReleased = (authorization, leave) => { ended = { authorization, leave }; };

/** The header of that session, for comparing accounts, or undefined. */
export const endedSession = () => ended?.authorization;

/** The same account signed in again: the page goes on as usual. */
export const resumeSession = () => { ended = null; };
