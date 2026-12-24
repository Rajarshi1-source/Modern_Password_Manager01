/**
 * Tier-3 (Self-Time-Locked) ENROLLMENT page.
 *
 * Flow:
 *   1. Re-prompt for master password.
 *   2. Generate `time_seed` (32 random bytes) in the browser.
 *   3. Wrap the DEK under a KEK derived from `time_seed` and POST
 *      it as a `time_locked` recovery factor.
 *   4. Split `time_seed` Shamir 2-of-2; download halfA as a `.dlrec`
 *      JSON file the user keeps offline; POST halfB to the server.
 *   5. The user must confirm they downloaded the file before we
 *      consider enrollment complete.
 *
 * ZK invariant: `time_seed` is generated client-side, used as the
 * Argon2 secret, and split before we send anything. The server never
 * sees `time_seed` itself, only the wrapped DEK and an opaque half.
 */
import React, { useRef, useState } from 'react';
import sessionVaultCryptoV3 from '../../../services/sessionVaultCryptoV3';
import recoveryFactorService from '../../../services/recoveryFactorService';
import { split2of2, _b64 } from '../../../services/shamir2of2';

const DLREC_VERSION = 'dlrec-1';

/**
 * Render a `Uint8Array` as a lowercase hex string. Used to format the
 * recovery seed before passing it to the Argon2id KDF, which expects
 * a string secret rather than raw bytes.
 *
 * @param {Uint8Array} bytes
 * @returns {string}
 */
function bytesToHex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

/**
 * Trigger a browser download of the user-facing `.dlrec` recovery
 * file containing the user's Shamir half. Generated entirely in the
 * browser; never uploaded.
 *
 * @param {object} args
 * @param {string} args.username  - Account the file is bound to.
 * @param {Uint8Array} args.halfA - The user's share of the recovery seed.
 * @param {string} args.fileId    - Random id the server also stores: it tells this
 *   enrollment's file from an earlier one, and reveals nothing about the seed.
 */
function downloadDlrecFile({ username, halfA, fileId }) {
  const payload = {
    v: DLREC_VERSION,
    username,
    halfA: _b64.encode(halfA),
    fileId,
    createdAt: new Date().toISOString(),
    warning:
      'Keep this file offline. Combined with your account it is the only way ' +
      'to self-recover after the time-lock delay. If anyone else has both this ' +
      'file and access to your account email, they can recover your vault.',
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `vault-recovery-${username}-${new Date().toISOString().slice(0, 10)}.dlrec`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  // Defer revocation to the next macrotask. Synchronous
  // URL.revokeObjectURL() right after a.click() is documented to
  // suppress the download in Firefox (Mozilla bug 1282407): the
  // browser hasn't fetched the blob yet, the URL is invalidated,
  // and the download silently fails. setTimeout(..., 0) lets the
  // browser pick up the blob first. The .dlrec file is the user's
  // ONLY offline share of the recovery seed for this enrollment —
  // we cannot afford a silent download failure here.
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

/**
 * Tier-3 recovery enrollment page. The component is a small state
 * machine across three phases:
 *
 *   await-password → user re-prompts for the master password (we need
 *                    it to extract the DEK from the master-wrapped row
 *                    before we can re-wrap it under the new seed).
 *   downloaded     → server half stored, factor row created, `.dlrec`
 *                    file downloaded — user must confirm they moved
 *                    the file offline before we consider enrollment
 *                    done.
 *   done           → terminal success state.
 *
 * @param {object} props
 * @param {string} props.username         - Authenticated user's username.
 * @param {() => void} [props.onSuccess]  - Optional callback for navigation.
 */
export default function TimeLockedEnroll({ username, onSuccess }) {
  const [masterPassword, setMasterPassword] = useState('');
  const [phase, setPhase] = useState('await-password'); // -> 'downloaded' -> 'done'
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  // Persist the user's local Shamir half across renders so the
  // 'downloaded' screen can offer a "Download again" affordance.
  // Browsers commonly block programmatic downloads triggered without
  // an explicit user gesture; if the first download was suppressed,
  // without a re-download path the user would have to re-run the full
  // enrollment (which produces a NEW factor row and orphans the
  // first). Held in a ref because there is nothing render-dependent
  // here — and refs avoid the React-warning about storing
  // non-serialisable objects in state.
  const fileRef = useRef(null);

  /**
   * Run the full enroll sequence: split a fresh seed, persist the
   * server half, wrap the DEK under a KEK from the seed, download
   * the `.dlrec` file. See the inline numbered comments for the
   * order-of-operations rationale (orphan-row avoidance on partial
   * failure).
   */
  async function handleEnroll() {
    if (!masterPassword) {
      setError('Master password required.');
      return;
    }
    if (!username) {
      setError('Username unknown — sign in first.');
      return;
    }
    setBusy(true);
    setError('');
    const fileId = bytesToHex(window.crypto.getRandomValues(new Uint8Array(16)));
    try {
      const timeSeed = window.crypto.getRandomValues(new Uint8Array(32));
      const seedHex = bytesToHex(timeSeed);

      // (a) Split the seed locally before any server call. Both shares
      //     come into existence in this scope; halfA never leaves the
      //     browser other than via the downloaded `.dlrec` file.
      const { halfA, halfB } = split2of2(timeSeed);

      // (b) Build the wdek envelope LOCALLY. This requires the master
      //     password (to unwrap the master-wrapped DEK and re-wrap
      //     under the seed-derived KEK) but does not write anything
      //     server-side yet — `buildRecoveryFactorEnvelope` returns
      //     the envelope and the user's current dek_id without
      //     POSTing. If the master password is wrong, we fail HERE,
      //     before any destructive server-side write, so a user with
      //     a previously-enrolled time-lock keeps it intact.
      const { blob, dekId, authHash } = await sessionVaultCryptoV3.buildRecoveryFactorEnvelope({
        secret: seedHex,
        masterPassword,
      });

      // (c) Atomic single call — server writes both the new server
      //     half AND the new wdek factor row in one transaction, and
      //     atomically revokes any prior ACTIVE time-locked rows.
      //     Either both writes commit (user has a fresh, complete
      //     enrollment) or neither does (user keeps their prior
      //     state untouched). Replaces the previous two-call flow
      //     (enrollTimeLock → enrollRecoveryFactor) which left users
      //     worse off than they started in the failure cases.
      //     authHash is the proof-of-secret-knowledge the rotation
      //     endpoint will require later.
      await recoveryFactorService.enrollTimeLockBundle({
        serverHalf: _b64.encode(halfB),
        halfMetadata: { v: DLREC_VERSION, file_id: fileId },
        dekId,
        blob,
        factorMeta: { v: DLREC_VERSION },
        authHash,
      });
      fileRef.current = { username, halfA, fileId };
    } catch (err) {
      setError(err?.message || 'Enrollment failed.');
      setBusy(false);
      return;
    }

    // (d) Download halfA. We stash it in a ref so the "Download
    //     again" button on the next phase can re-trigger the
    //     download without reissuing the bundle call (which would
    //     be destructive of the just-written rows).
    //
    //     CRITICAL: at this point the bundle has already committed
    //     server-side. If the download itself throws (Blob/anchor
    //     manipulation, browser policy, etc.), we MUST still
    //     transition to the 'downloaded' phase so the "Download
    //     again" button is reachable; otherwise the user lands
    //     back at await-password with no way to retrieve the share
    //     they just generated, even though the server has already
    //     enrolled the matching wdek + server-half pair. Wrap the
    //     download in its own try/catch and surface the failure on
    //     the next phase rather than the previous one.
    let downloadError = null;
    try {
      downloadDlrecFile(fileRef.current);
    } catch (err) {
      downloadError = err?.message
        || 'Download did not start automatically. Use "Download again".';
    }

    // Zero the master password out of React state now that we're
    // past the point where we needed it. React still keeps a
    // reference to the previous value in its update history during
    // the same render — that's unavoidable — but at least the
    // controlled input no longer holds it on the next render.
    setMasterPassword('');
    setError(downloadError || '');
    setPhase('downloaded');
    setBusy(false);
  }

  if (phase === 'await-password') {
    return (
      <section data-testid="time-locked-enroll">
        <h1>Set up Self-Recovery (Time-Locked)</h1>
        <p>
          Time-locked recovery lets you regain access to your vault after a delay
          (typically 7 days) without recovery keys or guardians. We will give you a small
          recovery file to keep offline. Combined with your account it can recover your
          vault — but only after the delay window, during which you will get warning
          emails so you can cancel an unauthorized attempt.
        </p>
        <label>
          Master password
          <input
            type="password"
            name="masterPassword"
            value={masterPassword}
            onChange={(e) => setMasterPassword(e.target.value)}
            data-testid="tl-enroll-master-password"
          />
        </label>
        {error ? <p role="alert">{error}</p> : null}
        <button
          type="button"
          onClick={handleEnroll}
          disabled={busy}
          data-testid="tl-enroll-generate"
        >
          {busy ? 'Generating…' : 'Generate Recovery File'}
        </button>
      </section>
    );
  }

  if (phase === 'downloaded') {
    return (
      <section data-testid="time-locked-enroll">
        <h1>Recovery file generated</h1>
        <p>
          Your <code>.dlrec</code> file should have downloaded just now. Move it to a
          location only you can reach (USB drive, encrypted backup, etc.) — not your
          regular synced documents folder. Delete any older <code>.dlrec</code> file: it
          no longer works.
        </p>
        <p>
          If your browser blocked the download, use <em>Download again</em> below — this
          re-triggers the same file (no new enrollment, no new factor row).
        </p>
        <div>
          <button
            type="button"
            onClick={() => {
              if (fileRef.current) {
                downloadDlrecFile(fileRef.current);
              }
            }}
            data-testid="tl-enroll-redownload"
            disabled={!fileRef.current}
          >
            Download again
          </button>
          <button
            type="button"
            onClick={() => {
              setPhase('done');
              if (onSuccess) onSuccess();
            }}
            data-testid="tl-enroll-confirm"
          >
            I have moved the file offline
          </button>
        </div>
      </section>
    );
  }

  return (
    <section data-testid="time-locked-enroll">
      <h1>Time-locked recovery enabled</h1>
      <p data-testid="tl-enroll-success">
        You can now self-recover after the time-lock delay using the file you saved.
      </p>
    </section>
  );
}
