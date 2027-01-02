import axios from 'axios';
import DeviceFingerprint from '../utils/deviceFingerprint';
import { attachGeolocationInterceptor } from './geolocation';
import { authHeader } from '../utils/authHeader';
import { clearTokensOfEndedSession } from '../utils/authStorage';
import { checkAccount, ignoresStoredTokens, isPageKept, refusesOtherAccount } from '../utils/keepPage';

// `x || '30000'` alone has a real gap: the STRING '0' is truthy, so
// VITE_API_TIMEOUT=0 would survive that fallback and parse to the number 0 --
// which axios treats as "no timeout", silently defeating the point of
// configuring one. Validate the parsed value instead of the raw string.
const _parsedApiTimeout = Number(import.meta.env.VITE_API_TIMEOUT);
const API_TIMEOUT_MS =
  Number.isSafeInteger(_parsedApiTimeout) && _parsedApiTimeout > 0
    ? _parsedApiTimeout
    : 30000;

// Create API instance with enforced HTTPS
const createSecureApiInstance = (baseURL) => {
  // Force HTTPS in production
  if (import.meta.env.PROD && baseURL.startsWith('http://')) {
    baseURL = baseURL.replace('http://', 'https://');
  }

  const instance = axios.create({
    baseURL,
    headers: {
      'Content-Type': 'application/json',
    },
    withCredentials: false, // Set to true if using cookie-based sessions
    timeout: API_TIMEOUT_MS,
  });
  
  // Add interceptor to enforce HTTPS
  instance.interceptors.request.use(config => {
    // Redirect to HTTPS if HTTP is used in production
    if (import.meta.env.PROD && config.url.startsWith('http://')) {
      config.url = config.url.replace('http://', 'https://');
    }
    return config;
  });
  
  return instance;
};

// Use environment variable for API base URL
// In development, use empty string to leverage Vite proxy
// In production, use the configured API URL
const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 
  (import.meta.env.PROD ? 'https://api.securevault.com' : '');
const api = createSecureApiInstance(API_BASE_URL);

// Attach browser geolocation to vault requests so the server can
// evaluate geofenced self-destruct policies. Safe no-op when the
// browser denies the Geolocation API.
attachGeolocationInterceptor(api);

// Add auth token and device fingerprint to requests if available
api.interceptors.request.use(async (config) => {
  // Resolve the Bearer JWT via the shared authHeader() so this client stays in
  // sync with every auth flow (in-memory tokenStore for cookie sessions, then
  // localStorage accessToken, then token). This is a separate axios instance
  // from useAuth's global interceptor, so there is no double-header interaction.
  const auth = authHeader();
  checkAccount(config);

  if (auth.Authorization) {
    // Add authentication token
    config.headers.Authorization = auth.Authorization;

    // Add device fingerprint for security tracking
    try {
      const deviceFingerprint = await DeviceFingerprint.generate();
      config.headers['X-Device-Fingerprint'] = deviceFingerprint;
    } catch (error) {
      console.warn('Failed to generate device fingerprint:', error);
      // Continue with request even if fingerprint generation fails
    }
  }
  
  return config;
});

// On a forced logout (401), clear every auth source authHeader() reads — the
// in-memory tokenStore, plus localStorage accessToken / token / refreshToken —
// and the device fingerprint, so a stale credential can't be reused after the
// redirect. The 401 is about the session that sent the request: the stored tokens
// of a newer sign-in, made in another tab, stay.
const clearAuthState = (error) => {
  if (!ignoresStoredTokens()) clearTokensOfEndedSession(error.config?.headers?.Authorization);
  DeviceFingerprint.clear();
};

// Response interceptor for handling auth errors and device tracking
api.interceptors.response.use(
  (response) => {
    // Handle successful responses
    return response;
  },
  (error) => {
    // Handle authentication errors. Anonymous recovery calls opt out
    // (`_noAuthRedirect`): their 401 means "wrong recovery key", not an
    // expired session, and the page shows it. An open view that must not be lost
    // (utils/keepPage.js) stays; its next own request refreshes the token.
    if (error.response && error.response.status === 401 && !error.config?._noAuthRedirect) {
      if (isPageKept() || refusesOtherAccount()) return Promise.reject(error);
      clearAuthState(error);

      // Redirect to login if not already there
      if (!window.location.pathname.includes('/login')) {
        window.location.href = '/login';
      }
    }
    
    return Promise.reject(error);
  }
);

// For pages holding what a reload would lose. `api` reloads on any 401; the global
// axios instance refreshes an expired token first and retries (hooks/useAuth.jsx),
// and with `_noAuthRedirect` it leaves a session it cannot refresh to the page.
const postKeepingPage = (url, data) => axios.post(url, data, {
  baseURL: api.defaults.baseURL,
  timeout: API_TIMEOUT_MS,
  headers: authHeader(),
  _noAuthRedirect: true,
});
export const SESSION_ENDED = 'Your session has ended. Keep this page open, sign in to the same account again in another tab, then try again here.';

// API endpoints
const ApiService = {
  // Initialize device fingerprint (call this on app startup)
  async initializeDeviceFingerprint() {
    try {
      const fingerprint = await DeviceFingerprint.generate();
      console.log('Device fingerprint initialized:', fingerprint.substring(0, 8) + '...');
      return fingerprint;
    } catch (error) {
      console.error('Failed to initialize device fingerprint:', error);
      return null;
    }
  },
  
  // Clear device fingerprint (call this on logout)
  clearDeviceFingerprint() {
    DeviceFingerprint.clear();
  },
  
  // Auth endpoints
  auth: {
    register: (userData) => api.post('/auth/register/', userData),
    login: (credentials) => api.post('/auth/login/', credentials),
    logout: () => {
      // Clear device fingerprint on logout
      DeviceFingerprint.clear();
      return api.post('/auth/logout/');
    },
    verifyMaster: (authHash) => api.post('/auth/verify_master/', { auth_hash: authHash }),
    changeMaster: (data) => api.post('/auth/change_master/', data),
    setupTwoFactor: (data) => api.post('/auth/two_factor_auth/', data),
    verifyTwoFactor: (data) => api.post('/auth/two_factor_auth/', data),
    requestPasswordReset: (email) => api.post('/auth/request_password_reset/', { email }),
    resetPassword: (data) => api.post('/auth/reset_password/', data),
    // Passkey endpoints
    registerPasskeyBegin: () => api.post('/auth/passkey/register/begin/'),
    registerPasskeyComplete: (data) => api.post('/auth/passkey/register/complete/', data),
    authenticatePasskeyBegin: () => api.post('/auth/passkey/authenticate/begin/'),
    authenticatePasskeyComplete: (data) => api.post('/auth/passkey/authenticate/complete/', data),
    // Passkey management endpoints
    listPasskeys: () => api.get('/auth/passkeys/'),
    deletePasskey: (id) => api.delete(`/auth/passkeys/${id}/`),
    getPasskeyStatus: () => api.get('/auth/passkeys/status/'),
    renamePasskey: (id, name) => api.put(`/auth/passkeys/${id}/rename/`, { name }),
  },
  
  // Primary Passkey Recovery endpoints (with fallback to Social Mesh Recovery)
  passkeyPrimaryRecovery: {
    // Setup primary recovery backup
    setupRecovery: (data) => api.post('/auth/passkey-recovery/setup/', data),
    // List user's recovery backups
    listBackups: () => api.get('/auth/passkey-recovery/backups/'),
    // Initiate recovery (step 1: identify user)
    initiateRecovery: (data) => api.post('/auth/passkey-recovery/initiate/', data),
    // Complete recovery (step 2: prove the recovery key; starts a new-passkey
    // registration). It and the two registration calls carry cookies: the
    // server session holds the recovery grant between them.
    completeRecovery: (data) => api.post('/auth/passkey-recovery/complete/', data, { withCredentials: true, _noAuthRedirect: true }),
    // Restart the new-passkey registration while the recovery grant is valid
    beginRegistration: () => api.post('/auth/passkey-recovery/register/begin/', {}, { withCredentials: true, _noAuthRedirect: true }),
    // Finish registering the new passkey (WebAuthn attestation)
    completeRegistration: (data) => api.post('/auth/passkey-recovery/register/complete/', data, { withCredentials: true, _noAuthRedirect: true }),
    // Fallback to social mesh recovery if primary fails
    fallbackToSocialMesh: (data) => api.post('/auth/passkey-recovery/fallback/', data),
    // Revoke a recovery backup
    revokeBackup: (backupId, data) => api.post(`/auth/passkey-recovery/backups/${backupId}/revoke/`, data),
    // Get overall recovery status
    getRecoveryStatus: () => api.get('/auth/passkey-recovery/status/'),
  },
  
  // Recovery notices: the in-app list and the "this wasn't me" link from
  // their emails (auth_module/recovery_notice.py)
  recoveryNotices: {
    list: () => api.get('/auth/recovery-notices/'),
    // `exposedSince`: the warning shown, so a newer unlock is not acknowledged with it.
    // `loginVerifier`: needed while the key has not been replaced for it.
    acknowledgeExposure: (exposedSince, loginVerifier) => api.post(
      '/auth/recovery-notices/acknowledge-exposure/',
      { exposed_since: exposedSince, login_verifier: loginVerifier }),
    cancel: (token) => api.post('/auth/recovery-notices/cancel/', { token }, { _noAuthRedirect: true }),
    cancelTimeLock: (token) => api.post('/auth/vault/time-locked/canary-ack/', { token }, { _noAuthRedirect: true }),
  },

  // Quantum Recovery (Social Mesh) endpoints
  // (the routes in auth_module/urls.py; guardian listing, invitation and
  // revocation have no backend route, so they have no client call)
  quantumRecovery: {
    setupRecovery: (data) => api.post('/auth/quantum-recovery/setup_recovery/', data),
    getRecoveryStatus: () => api.get('/auth/quantum-recovery/get_recovery_status/'),
    // The same { message } for every email; the attempt link goes to the account's email.
    initiateRecovery: (data) => api.post('/auth/quantum-recovery/initiate_recovery/', data),
    submitChallengeResponse: (data) => api.post('/auth/quantum-recovery/respond_to_challenge/', data),
    // These three take { attempt_id, requester_token } (sealedShareRecovery.js).
    confirmRecovery: (data) => api.post('/auth/quantum-recovery/confirm_recovery/', data),
    recoveryProgress: (data) => api.post('/auth/quantum-recovery/recovery_progress/', data),
    completeRecovery: (data) => api.post('/auth/quantum-recovery/complete_recovery/', data),
    approveRecovery: (data) => api.post('/auth/quantum-recovery/approve_recovery/', data),
    // Guardian side: fetch the sealed share for an invitation or approval,
    // then accept with the share proof (sealedShareRecovery.js).
    getGuardianInvitation: (invitationToken) =>
      api.post('/auth/quantum-recovery/guardian-invitation/', { invitation_token: invitationToken }),
    acceptGuardianInvitation: (data) =>
      api.post('/auth/quantum-recovery/accept-guardian-invitation/', data),
    getGuardianShare: (approvalToken) =>
      api.post('/auth/quantum-recovery/guardian_share/', { approval_token: approvalToken }),
  },
  
  // Vault endpoints
  vault: {
    list: (params) => api.get('/vault/', { params }),
    get: (id) => api.get(`/vault/${id}/`),
    create: (data) => api.post('/vault/', data),
    update: (id, data) => api.put(`/vault/${id}/`, data),
    delete: (id) => api.delete(`/vault/${id}/`),
    favorite: (id, isFavorite) => api.post(`/vault/${id}/favorite/`, { favorite: isFavorite }),
    getSalt: () => api.get('/vault/get_salt/'),
    sync: (data) => api.post('/vault/sync/', data),
  },
  
  // Security endpoints
  security: {
    checkBreached: (hashPrefixes) => api.post('/security/check_breached/', { hash_prefixes: hashPrefixes }),
    passwordHealth: () => api.get('/security/password_health/'),
    auditLog: () => api.get('/security/audit_log/'),
  },

  // Social Proof-Based Recovery (Shamir circle + guardian attestations)
  socialRecovery: {
    listCircles: () => api.get('/api/social-recovery/circles/'),
    createCircle: (data) => api.post('/api/social-recovery/circles/', data),
    getCircle: (circleId) => api.get(`/api/social-recovery/circles/${circleId}/`),
    getVoucherInvitation: (invitationToken) =>
      api.get(`/api/social-recovery/vouchers/${invitationToken}/accept/`),
    acceptVoucher: (invitationToken, data) =>
      api.post(`/api/social-recovery/vouchers/${invitationToken}/accept/`, data),
    initiateRequest: (data) => api.post('/api/social-recovery/requests/', data),
    getRequest: (requestId) => api.get(`/api/social-recovery/requests/${requestId}/`),
    submitAttestation: (requestId, data) =>
      api.post(`/api/social-recovery/requests/${requestId}/attest/`, data),
    completeRequest: (requestId) =>
      api.post(`/api/social-recovery/requests/${requestId}/complete/`, {}),
    abandonRequest: (requestId, data) =>
      api.post(`/api/social-recovery/requests/${requestId}/abandon/`, data),
    cancelRequest: (requestId, data) =>
      api.post(`/api/social-recovery/requests/${requestId}/cancel/`, data || {}),
    auditLog: () => api.get('/api/social-recovery/audit/'),
  },

  // Dead Drop Mesh (BLE mesh + Shamir fragments + location verification)
  mesh: {
    listDeadDrops: () => api.get('/api/mesh/deaddrops/'),
    createDeadDrop: (data) => postKeepingPage('/api/mesh/deaddrops/', data),
    getDeadDrop: (dropId) => api.get(`/api/mesh/deaddrops/${dropId}/`),
    distribute: (dropId, data) => api.post(`/api/mesh/deaddrops/${dropId}/distribute/`, data || {}),
    collect: (dropId, data) => postKeepingPage(`/api/mesh/deaddrops/${dropId}/collect/`, data),
    rebalance: (dropId) => api.post(`/api/mesh/deaddrops/${dropId}/rebalance/`),
    health: (dropId) => api.get(`/api/mesh/deaddrops/${dropId}/health/`),
    cancelDeadDrop: (dropId) => api.post(`/api/mesh/deaddrops/${dropId}/cancel/`),
    listNodes: () => api.get('/api/mesh/nodes/'),
    registerNode: (data) => api.post('/api/mesh/nodes/', data),
    getNode: (nodeId) => api.get(`/api/mesh/nodes/${nodeId}/`),
    updateNode: (nodeId, data) => api.patch(`/api/mesh/nodes/${nodeId}/`, data),
    pingNode: (nodeId, data) => api.post(`/api/mesh/nodes/${nodeId}/ping/`, data || {}),
    getNodeTrust: (nodeId) => api.get(`/api/mesh/nodes/${nodeId}/trust/`),
    recomputeNodeTrust: (nodeId) => api.post(`/api/mesh/nodes/${nodeId}/trust/`),
    nearbyNodes: (params) => api.get('/api/mesh/nodes/nearby/', { params }),
    nfcChallenge: (data) => api.post('/api/mesh/nfc/challenge/', data),
    nfcVerify: (data) => api.post('/api/mesh/nfc/verify/', data),
  },

  // Personality-Based Security Questions (adaptive profile + challenges)
  personality: {
    getProfile: () => api.get('/api/personality/profile/'),
    optIn: (optedIn) => api.post('/api/personality/opt-in/', { opted_in: optedIn }),
    inferProfile: (data) => api.post('/api/personality/infer/', data || {}),
    generateQuestions: () => api.post('/api/personality/questions/generate/'),
    startChallenge: (data) => api.post('/api/personality/challenges/start/', data || {}),
    getChallenge: (challengeId) => api.get(`/api/personality/challenges/${challengeId}/`),
    submitAnswer: (challengeId, data) =>
      api.post(`/api/personality/challenges/${challengeId}/submit/`, data),
    abandonChallenge: (challengeId) =>
      api.post(`/api/personality/challenges/${challengeId}/abandon/`),
    auditLog: () => api.get('/api/personality/audit/'),
  },
  
  // Error handler helper
  handleError: (error) => {
    // Not a request failure: holderKeyStore writes this message for the user.
    if (error?.name === 'KeyStorageError') return { error: error.message };

    // Never the error object: its config carries the request body, which can
    // hold a login verifier, and console errors are reported (errorTracker).
    console.error('API Error:', error?.config?.method?.toUpperCase(), error?.config?.url,
      error?.message);
    
    if (error.response) {
      // The request was made and the server responded with an error status
      console.error('Response data:', error.response.data);
      console.error('Status:', error.response.status);
      
      // Handle authentication errors
      if (error.response.status === 401 && !error.config?._noAuthRedirect
        && !isPageKept() && !refusesOtherAccount()) {
        clearAuthState(error);
        window.location.href = '/login';
      }
      
      return error.response.data;
    } else if (error.request) {
      // The request was made but no response was received
      console.error('No response received.');
      return { error: 'No response from server. Please check your connection.' };
    } else {
      // Something happened in setting up the request
      console.error('Request setup error:', error.message);
      return { error: 'Failed to send request: ' + error.message };
    }
  }
};

export { api };
export default ApiService;
