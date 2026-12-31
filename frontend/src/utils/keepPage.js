/**
 * Views that hold the only copy of something, such as a typed secret or the key from
 * a link. While one is open, a request that finds the session ended, also a background
 * one, must not leave the page.
 */
let views = 0;
let leave = null;

/** For useEffect: holds the page until the returned function is called. */
export const keepPage = () => {
  views += 1;
  return () => {
    views -= 1;
    if (views > 0 || !leave) return;
    const run = leave;
    leave = null;
    run();
  };
};

export const isPageKept = () => views > 0;

/** The session ended while the page is kept: leaves it once nothing holds it any more.
 *  Until then it has the vault key of that account, and another one may sign in. */
export const leaveWhenReleased = (run) => { leave = run; };
