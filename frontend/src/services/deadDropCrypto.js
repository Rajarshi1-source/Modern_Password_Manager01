/**
 * Dead drops sealed in the browser.
 *
 *   linkKey     32 random bytes, only in the link's fragment, which browsers do
 *               not send to any server
 *   key         HKDF-SHA256(linkKey, info = "pwm-dead-drop-v1|key")
 *   accessCode  HKDF-SHA256(linkKey, info = "pwm-dead-drop-v1|access")
 *   sealed      0x01 || nonce (12) || AES-256-GCM(key, padded JSON)
 *
 * The server stores `sealed` and a hash of `accessCode`. The code proves that the
 * caller has the link and says nothing about the key. The meeting place is sealed
 * too, and padding hides how long the secret is.
 */
import { arrayBufferToBase64url, base64urlToArrayBuffer } from '../utils/webauthnBase64';

const VERSION = 1;
const NONCE_SIZE = 12;
const PAD_TO = 256;
const LABEL = 'pwm-dead-drop-v1';

const encode = (text) => new TextEncoder().encode(text);

const hkdf = (part) => ({
  name: 'HKDF', hash: 'SHA-256', salt: new Uint8Array(0), info: encode(`${LABEL}|${part}`),
});

const importLinkKey = (linkKey) => crypto.subtle.importKey(
  'raw', base64urlToArrayBuffer(linkKey), 'HKDF', false, ['deriveKey', 'deriveBits']);

const deriveKey = async (linkKey, usage) => crypto.subtle.deriveKey(
  hkdf('key'), await importLinkKey(linkKey), { name: 'AES-GCM', length: 256 }, false, [usage]);

/** The code that lets the holder of a link collect the drop. */
export async function accessCodeFor(linkKey) {
  return arrayBufferToBase64url(await crypto.subtle.deriveBits(hkdf('access'), await importLinkKey(linkKey), 256));
}

/** Seal `{ secret, place }`. `linkKey` must go only into the link. */
export async function sealDeadDrop({ secret, place }) {
  const linkKey = arrayBufferToBase64url(crypto.getRandomValues(new Uint8Array(32)));
  const json = encode(JSON.stringify({ secret, place }));
  // JSON.parse skips trailing spaces, so they need no length field.
  const padded = new Uint8Array(Math.ceil(json.length / PAD_TO) * PAD_TO).fill(0x20);
  padded.set(json);

  const iv = crypto.getRandomValues(new Uint8Array(NONCE_SIZE));
  const ciphertext = await crypto.subtle.encrypt(
    { name: 'AES-GCM', iv, additionalData: encode(LABEL) }, await deriveKey(linkKey, 'encrypt'), padded);
  const sealed = new Uint8Array(1 + NONCE_SIZE + ciphertext.byteLength);
  sealed[0] = VERSION;
  sealed.set(iv, 1);
  sealed.set(new Uint8Array(ciphertext), 1 + NONCE_SIZE);

  return { linkKey, accessCode: await accessCodeFor(linkKey), sealedSecret: arrayBufferToBase64url(sealed) };
}

/** Open a sealed drop. Rejects if the key is wrong or anything was changed. */
export async function openDeadDrop(linkKey, sealedSecret) {
  const sealed = new Uint8Array(base64urlToArrayBuffer(sealedSecret));
  if (sealed[0] !== VERSION) throw new Error('Unknown dead drop format');
  const plain = await crypto.subtle.decrypt(
    { name: 'AES-GCM', iv: sealed.subarray(1, 1 + NONCE_SIZE), additionalData: encode(LABEL) },
    await deriveKey(linkKey, 'decrypt'),
    sealed.subarray(1 + NONCE_SIZE),
  );
  return JSON.parse(new TextDecoder().decode(plain));
}
