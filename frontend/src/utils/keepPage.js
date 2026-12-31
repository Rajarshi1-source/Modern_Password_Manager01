/**
 * Views that hold the only copy of something, such as a typed secret or the key from
 * a link. While one is open, a request that finds the session ended, also a background
 * one, must not leave the page.
 */
let views = 0;

/** For useEffect: holds the page until the returned function is called. */
export const keepPage = () => {
  views += 1;
  return () => { views -= 1; };
};

export const isPageKept = () => views > 0;
