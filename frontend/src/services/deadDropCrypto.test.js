import { describe, expect, it } from 'vitest';
import { accessCodeFor, openDeadDrop, sealDeadDrop } from './deadDropCrypto';

const DROP = { secret: 'pässwörd "x"\nline 2 ', place: 'Behind the fountain' };
const flip = (text, at) => text.slice(0, at) + (text[at] === 'A' ? 'B' : 'A') + text.slice(at + 1);

describe('dead drop crypto', () => {
  it('opens with the key from the link', async () => {
    const { linkKey, sealedSecret } = await sealDeadDrop(DROP);
    expect(linkKey).toMatch(/^[A-Za-z0-9_-]{43}$/); // what linkToken.js accepts
    expect(await openDeadDrop(linkKey, sealedSecret)).toEqual(DROP);
  });

  it('gives the server a code that is not the key and does not open the drop', async () => {
    const { linkKey, accessCode, sealedSecret } = await sealDeadDrop(DROP);
    expect(accessCode).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(accessCode).not.toBe(linkKey);
    expect(await accessCodeFor(linkKey)).toBe(accessCode);
    await expect(openDeadDrop(accessCode, sealedSecret)).rejects.toThrow();
  });

  it('uses a new key each time', async () => {
    const [a, b] = [await sealDeadDrop(DROP), await sealDeadDrop(DROP)];
    expect(a.linkKey).not.toBe(b.linkKey);
    expect(a.sealedSecret).not.toBe(b.sealedSecret);
  });

  it('refuses a changed ciphertext', async () => {
    const { linkKey, sealedSecret } = await sealDeadDrop(DROP);
    for (const at of [0, 5, 40, sealedSecret.length - 3]) {
      await expect(openDeadDrop(linkKey, flip(sealedSecret, at))).rejects.toThrow();
    }
  });

  it('hides the length of the secret', async () => {
    const size = async (secret) => (await sealDeadDrop({ secret, place: '' })).sealedSecret.length;
    expect(await size('a')).toBe(await size('a'.repeat(200)));
  });

  it('takes the longest secret the form allows', async () => {
    const long = { secret: '\u20ac'.repeat(10000), place: '' };
    const { linkKey, sealedSecret } = await sealDeadDrop(long);
    expect(sealedSecret.length).toBeLessThan(96 * 1024); // the server's limit
    expect(await openDeadDrop(linkKey, sealedSecret)).toEqual(long);
  });
});
