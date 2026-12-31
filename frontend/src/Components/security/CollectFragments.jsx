/**
 * Collect a dead drop from its link (/security/mesh/collect/<id>#key).
 *
 * The server hands over ciphertext once, so nothing is collected until the
 * person presses the button. It is opened here with the key from the link.
 */

import React, { useEffect, useState } from 'react';
import './CollectFragments.css';
import ApiService, { SESSION_ENDED } from '../../services/api';
import { accessCodeFor, openDeadDrop } from '../../services/deadDropCrypto';
import { linkToken } from '../../services/recovery/linkToken';
import { keepPage } from '../../utils/keepPage';
import { copySecret } from '../../utils/secureClipboard';

const CollectFragments = ({ deadDropId, onCancel }) => {
    const [linkKey] = useState(linkToken);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState('');
    const [opened, setOpened] = useState(null);

    useEffect(() => (linkKey ? keepPage() : undefined), [linkKey]);

    const collect = async () => {
        setBusy(true);
        setError('');
        try {
            const { data } = await ApiService.mesh.collect(deadDropId, {
                access_code: await accessCodeFor(linkKey),
            });
            try {
                setOpened({ title: data.title, ...await openDeadDrop(linkKey, data.sealed_secret) });
            } catch {
                setError('This dead drop is damaged and cannot be opened. Ask the sender for a new one.');
            }
        } catch (err) {
            setError((err.response?.status === 401 && SESSION_ENDED) || err.response?.data?.error || err.response?.data?.detail
                || 'Could not open the dead drop. Check your connection and try again. If it was already opened by then, the answer was lost: ask the sender for a new one.');
        } finally {
            setBusy(false);
        }
    };

    return (
        <div className="collect-fragments">
            <div className="collect-header">
                {/* The answer comes once, so the page must still be here to show it. */}
                <button className="back-btn" onClick={onCancel} disabled={busy}>← Back</button>
                <h2>📥 Open Dead Drop</h2>
            </div>

            {opened ? (
                <div className="collect-step success">
                    <h3>{opened.title}</h3>
                    {opened.place && (
                        <div className="location-hint-card">
                            <span className="hint-icon">📍</span>
                            <p>{opened.place}</p>
                        </div>
                    )}
                    <div className="secret-reveal">
                        <label>Secret</label>
                        <div className="secret-box" data-testid="deaddrop-secret" style={{ whiteSpace: 'pre-wrap' }}>
                            {opened.secret}
                        </div>
                        <button
                            className="copy-btn"
                            onClick={() => copySecret(opened.secret).catch(
                                () => setError('Could not copy the secret. Copy it by hand.'),
                            )}
                        >
                            📋 Copy to Clipboard
                        </button>
                    </div>
                    <p className="collect-info">
                        Save it now. The server has erased its copy and this link no longer works.
                    </p>
                    <button className="action-btn secondary" onClick={onCancel}>Done</button>
                </div>
            ) : (
                <div className="collect-step">
                    <p className="collect-info">
                        {linkKey
                            ? 'This dead drop can be opened once. It is decrypted on this device.'
                            : 'Open the full link you were sent again. For your safety the page does not keep it.'}
                    </p>
                    <button className="action-btn primary large" onClick={collect} disabled={busy || !linkKey}>
                        {busy ? 'Opening...' : '🔓 Open Dead Drop'}
                    </button>
                </div>
            )}

            {error && <div className="inline-error" role="alert">{error}</div>}
        </div>
    );
};

export default CollectFragments;
