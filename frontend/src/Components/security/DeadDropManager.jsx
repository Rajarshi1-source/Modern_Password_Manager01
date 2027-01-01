/**
 * Dead Drop Manager Component
 * ============================
 * 
 * Create, list and cancel dead drops. The secret is sealed here and the key goes
 * only into the link the owner sends (services/deadDropCrypto.js).
 */

import React, { useState, useEffect, useCallback, useRef } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import './DeadDropManager.css';
import ApiService, { SESSION_ENDED } from '../../services/api';
import { sealDeadDrop } from '../../services/deadDropCrypto';
import { authHeader } from '../../utils/authHeader';
import { keepPage } from '../../utils/keepPage';
import { copySecret } from '../../utils/secureClipboard';

const API_BASE = '/api/mesh';

const DeadDropManager = () => {
    const [deadDrops, setDeadDrops] = useState([]);
    const [loading, setLoading] = useState(true);
    const [selectedDrop, setSelectedDrop] = useState(null);
    const [showCreateModal, setShowCreateModal] = useState(false);
    const [filter, setFilter] = useState('all');

    // Fetch dead drops
    const fetchDeadDrops = useCallback(async () => {
        try {
            const response = await fetch(`${API_BASE}/deaddrops/`, {
                headers: {
                    ...authHeader()
                }
            });
            const data = await response.json();
            setDeadDrops(data.dead_drops || []);
        } catch (error) {
            console.error('Failed to fetch dead drops:', error);
        } finally {
            setLoading(false);
        }
    }, []);

    useEffect(() => {
        fetchDeadDrops();
    }, [fetchDeadDrops]);

    // Filter dead drops
    const filteredDrops = deadDrops.filter(drop => {
        if (filter === 'all') return true;
        return drop.status === filter;
    });

    // Get status badge color
    const getStatusColor = (status) => {
        const colors = {
            pending: '#ffc107',
            distributed: '#17a2b8',
            active: '#28a745',
            collected: '#6c757d',
            expired: '#dc3545',
            cancelled: '#343a40'
        };
        return colors[status] || '#6c757d';
    };

    // Format time remaining
    const formatTimeRemaining = (seconds) => {
        if (seconds <= 0) return 'Expired';

        const days = Math.floor(seconds / 86400);
        const hours = Math.floor((seconds % 86400) / 3600);

        if (days > 0) return `${days}d ${hours}h`;

        const minutes = Math.floor((seconds % 3600) / 60);
        if (hours > 0) return `${hours}h ${minutes}m`;

        return `${minutes}m`;
    };

    if (loading) {
        return (
            <div className="deaddrop-manager loading">
                <div className="spinner" />
                <p>Loading dead drops...</p>
            </div>
        );
    }

    return (
        <div className="deaddrop-manager">
            {/* Header */}
            <div className="manager-header">
                <div className="header-left">
                    <h1>📡 Dead Drop Manager</h1>
                    <p>Share a secret once, through a link only you can hand out</p>
                </div>
                <button
                    className="create-btn"
                    onClick={() => setShowCreateModal(true)}
                >
                    + Create Dead Drop
                </button>
            </div>

            {/* Filters */}
            <div className="filter-bar">
                {['all', 'active', 'pending', 'collected', 'expired'].map(f => (
                    <button
                        key={f}
                        className={`filter-btn ${filter === f ? 'active' : ''}`}
                        onClick={() => setFilter(f)}
                    >
                        {f.charAt(0).toUpperCase() + f.slice(1)}
                    </button>
                ))}
            </div>

            {/* Dead Drops List */}
            <div className="drops-grid">
                {filteredDrops.length === 0 ? (
                    <div className="empty-state">
                        <span className="empty-icon">📭</span>
                        <h3>No Dead Drops</h3>
                        <p>Create your first dead drop to share passwords securely</p>
                    </div>
                ) : (
                    filteredDrops.map(drop => (
                        <motion.div
                            key={drop.id}
                            className="drop-card"
                            layoutId={drop.id}
                            onClick={() => setSelectedDrop(drop)}
                            whileHover={{ scale: 1.02 }}
                        >
                            <div className="card-header">
                                <span className="drop-icon">📡</span>
                                <span
                                    className="status-badge"
                                    style={{ backgroundColor: getStatusColor(drop.status) }}
                                >
                                    {drop.status.toUpperCase()}
                                </span>
                            </div>

                            <h3 className="drop-title">{drop.title}</h3>

                            <div className="drop-info">
                                <div className="info-item">
                                    <span className="label">⏱️ Expires</span>
                                    <span className="value">
                                        {formatTimeRemaining(drop.time_remaining_seconds)}
                                    </span>
                                </div>
                            </div>

                            {!drop.is_client_sealed && (
                                <p className="location-hint">⚠️ Made before encryption. Change this password.</p>
                            )}
                        </motion.div>
                    ))
                )}
            </div>

            {/* Create Modal */}
            <AnimatePresence>
                {showCreateModal && (
                    <CreateDeadDropModal
                        onClose={() => setShowCreateModal(false)}
                        onCreated={() => {
                            setShowCreateModal(false);
                            fetchDeadDrops();
                        }}
                    />
                )}
            </AnimatePresence>

            {/* Detail Modal */}
            <AnimatePresence>
                {selectedDrop && (
                    <DeadDropDetailModal
                        drop={selectedDrop}
                        onClose={() => setSelectedDrop(null)}
                        onUpdate={fetchDeadDrops}
                    />
                )}
            </AnimatePresence>
        </div>
    );
};

// Create Dead Drop Modal
const CreateDeadDropModal = ({ onClose, onCreated }) => {
    const [creating, setCreating] = useState(false);
    const [error, setError] = useState('');
    const [link, setLink] = useState('');
    const [formData, setFormData] = useState({ title: '', secret: '', place: '', expires_in_hours: 168 });

    // What was sent for the form as it is now. If the answer is lost, the server may have
    // the drop already: trying again sends the same, and gets that drop.
    const sealedForm = useRef({});

    const left = useRef(false);
    useEffect(() => {
        const release = keepPage();
        left.current = false;
        return () => {
            left.current = true;
            release();
        };
    }, []);

    const handleSubmit = async (event) => {
        event.preventDefault();
        setCreating(true);
        setError('');
        try {
            if (sealedForm.current.form !== formData) {
                sealedForm.current = { form: formData, ...await sealDeadDrop(formData) };
            }
            const { linkKey, accessCode, sealedSecret } = sealedForm.current;
            const { data } = await ApiService.mesh.createDeadDrop({
                title: formData.title,
                sealed_secret: sealedSecret,
                access_code: accessCode,
                expires_in_hours: formData.expires_in_hours
            });
            if (left.current) {
                // Say with the browser's Back button. The key went with this window, so
                // nobody could open the drop.
                await ApiService.mesh.cancelDeadDrop(data.dead_drop.id);
                return;
            }
            sealedForm.current = {};
            setFormData({ ...formData, secret: '', place: '' });
            setLink(`${window.location.origin}/security/mesh/collect/${data.dead_drop.id}#${linkKey}`);
        } catch (err) {
            const answer = err.response?.status === 401 ? [SESSION_ENDED] : err.response?.data;
            setError(answer && typeof answer === 'object' ? Object.values(answer).flat().join(' ') : 'Could not create the dead drop. Try again.');
        } finally {
            setCreating(false);
        }
    };

    return (
        <motion.div
            className="modal-overlay"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
        >
            <motion.div
                className="modal-content create-modal"
                initial={{ scale: 0.9, opacity: 0 }}
                animate={{ scale: 1, opacity: 1 }}
                exit={{ scale: 0.9, opacity: 0 }}
            >
                <div className="modal-header">
                    <h2>📡 {link ? 'Send This Link' : 'Create Dead Drop'}</h2>
                    {/* Only this window has the key, so it stays open until the link is shown. */}
                    <button className="close-btn" onClick={link ? onCreated : onClose} disabled={creating}>×</button>
                </div>

                {link ? (
                    <>
                        <div className="modal-body">
                            <div className="form-group">
                                <label htmlFor="deaddrop-link">Link for the recipient</label>
                                <textarea id="deaddrop-link" className="secret-input" readOnly value={link} />
                            </div>
                            <div className="warning-box">
                                ⚠️ Copy it now. We do not have the key in this link and cannot show it again.
                                Anyone who signs in with this link can open the drop, once, so send it
                                through a private channel.
                            </div>
                            {error && <div className="warning-box" role="alert">{error}</div>}
                        </div>
                        <div className="modal-footer">
                            <button
                                className="btn secondary"
                                onClick={() => copySecret(link).catch(
                                    () => setError('Could not copy the link. Copy it by hand.'),
                                )}
                            >
                                📋 Copy Link
                            </button>
                            <button className="btn primary" onClick={onCreated}>Done</button>
                        </div>
                    </>
                ) : (
                    <form onSubmit={handleSubmit}>
                        {/* Success clears the form, so nothing may be typed meanwhile. */}
                        <fieldset className="modal-body" disabled={creating}>
                            <div className="form-group">
                                <label htmlFor="deaddrop-title">Title (not encrypted)</label>
                                <input
                                    id="deaddrop-title"
                                    type="text"
                                    required
                                    maxLength={255}
                                    value={formData.title}
                                    onChange={e => setFormData({ ...formData, title: e.target.value })}
                                    placeholder="e.g., For Sam"
                                />
                            </div>
                            <div className="form-group">
                                <label htmlFor="deaddrop-secret">Secret Data</label>
                                <textarea
                                    id="deaddrop-secret"
                                    className="secret-input"
                                    required
                                    maxLength={10000}
                                    autoComplete="off"
                                    spellCheck={false}
                                    value={formData.secret}
                                    onChange={e => setFormData({ ...formData, secret: e.target.value })}
                                    placeholder="Enter the secret password or data to share..."
                                />
                            </div>
                            <div className="form-group">
                                <label htmlFor="deaddrop-place">Place or note for the recipient (optional)</label>
                                <input
                                    id="deaddrop-place"
                                    type="text"
                                    maxLength={500}
                                    autoComplete="off"
                                    spellCheck={false}
                                    value={formData.place}
                                    onChange={e => setFormData({ ...formData, place: e.target.value })}
                                    placeholder="e.g., Behind the main fountain"
                                />
                            </div>
                            <div className="form-group">
                                <label htmlFor="deaddrop-expiry">Expiration</label>
                                <select
                                    id="deaddrop-expiry"
                                    value={formData.expires_in_hours}
                                    onChange={e => setFormData({ ...formData, expires_in_hours: parseInt(e.target.value) })}
                                >
                                    <option value="24">24 hours</option>
                                    <option value="72">3 days</option>
                                    <option value="168">1 week</option>
                                    <option value="720">30 days</option>
                                </select>
                            </div>
                            <div className="warning-box">
                                The secret and the note are encrypted on this device. The server cannot read them.
                            </div>
                            {error && <div className="warning-box" role="alert">{error}</div>}
                        </fieldset>
                        <div className="modal-footer">
                            <button className="btn primary" type="submit" disabled={creating}>
                                {creating ? 'Creating...' : '🚀 Create Dead Drop'}
                            </button>
                        </div>
                    </form>
                )}
            </motion.div>
        </motion.div>
    );
};

// Dead Drop Detail Modal
const DeadDropDetailModal = ({ drop, onClose, onUpdate }) => {
    const [cancelling, setCancelling] = useState(false);

    const handleCancel = async () => {
        if (!window.confirm('Are you sure you want to cancel this dead drop?')) return;

        setCancelling(true);
        try {
            await ApiService.mesh.cancelDeadDrop(drop.id);
            onUpdate();
            onClose();
        } catch (error) {
            alert('Failed to cancel: ' + error.message);
        } finally {
            setCancelling(false);
        }
    };

    return (
        <motion.div
            className="modal-overlay"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            onClick={onClose}
        >
            <motion.div
                className="modal-content detail-modal"
                initial={{ y: 50, opacity: 0 }}
                animate={{ y: 0, opacity: 1 }}
                exit={{ y: 50, opacity: 0 }}
                onClick={e => e.stopPropagation()}
            >
                <div className="modal-header">
                    <h2>📡 {drop.title}</h2>
                    <button className="close-btn" onClick={onClose}>×</button>
                </div>

                <div className="modal-body">
                    <div className="detail-section">
                        <h4>Status</h4>
                        <span
                            className="status-badge large"
                            style={{ backgroundColor: drop.status === 'active' ? '#28a745' : '#6c757d' }}
                        >
                            {drop.status.toUpperCase()}
                        </span>
                    </div>

                    {!drop.is_client_sealed && (
                        <div className="warning-box">
                            ⚠️ This drop was made before secrets were encrypted on your device, so our server
                            could read it. It can no longer be opened. Change the password it contained.
                            {drop.is_active && ' Then cancel the drop to erase it.'}
                        </div>
                    )}
                </div>

                {drop.is_active && (
                    <div className="modal-footer">
                        <button
                            className="btn danger"
                            onClick={handleCancel}
                            disabled={cancelling}
                        >
                            {cancelling ? 'Cancelling...' : '❌ Cancel Dead Drop'}
                        </button>
                    </div>
                )}
            </motion.div>
        </motion.div>
    );
};

export default DeadDropManager;
