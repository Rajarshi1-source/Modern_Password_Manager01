from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework.reverse import reverse
from . import views
from rest_framework_simplejwt.views import (
    TokenBlacklistView,
    TokenObtainPairView,
    TokenRefreshView,
    TokenVerifyView,
)
# Import the passkey views
from . import passkey_views
# Import OAuth views
from . import oauth_views
# Import OpenID Connect (OIDC) views
from . import oidc_views
# Import MFA views
from . import mfa_views
# Import HttpOnly-cookie refresh-token views
from . import cookie_auth_view
# Current-user endpoint (GET /api/auth/me/). Originally landed in
# PR #245 (CodeQL #1048 follow-up). Used by both the legacy
# AuthContext bootstrap and the cookie-flow bootstrap to hydrate
# the user profile without persisting it to localStorage.
from . import current_user_view
# Import Primary Passkey Recovery views
from . import passkey_primary_recovery_views
# Import Kyber (Post-Quantum) views
from . import kyber_views
# Import Quantum Recovery views
from . import quantum_recovery_views
# Import Layered Recovery Mesh views (Unit 4)
from .wrapped_dek_view import (
    VaultKeyReplaceView,
    VaultStaleItemsView,
    VaultWrappedDEKView,
    WrappedDEKRecoveryRotateView,
)
# Import Layered Recovery Mesh views (Unit 5)
from .recovery_factor_view import (
    RecoveryFactorListCreateView,
    RecoveryFactorLookupView,
    RecoveryFactorMetaUpdateView,
)
# Import Layered Recovery Mesh views (Unit 6)
from .time_locked_view import (
    TimeLockedEnrollBundleView,
    TimeLockedInitiateView,
    TimeLockedReleaseView,
    TimeLockedCanaryAckView,
)
# WebSocket auth ticket endpoint (keeps the long-lived token out of ws:// URLs)
from . import ws_ticket_view
from . import recovery_notice_views

@api_view(['GET'])
def auth_root(request, format=None):
    """Entry point for auth endpoints"""
    return Response({
        'register': reverse('auth-list', request=request, format=format),
        'login': reverse('auth-list', request=request, format=format),
        'token': reverse('token_obtain_pair', request=request, format=format),
        'passkeys': reverse('list_passkeys', request=request, format=format),
        'recovery': reverse('setup-recovery-key', request=request, format=format),
    })

router = DefaultRouter()
router.register(r'', views.AuthViewSet, basename='auth')

urlpatterns = [
    path('', auth_root, name='auth-root'),
    path('', include(router.urls)),
    # Add explicit paths for new endpoints
    path('complete-login/', views.AuthViewSet.as_view({'post': 'complete_login'}), name='complete-login'),
    path('push-auth/initiate/', views.AuthViewSet.as_view({'post': 'initiate_push_authentication'}), name='initiate-push-auth'),
    path('push-auth/check/', views.AuthViewSet.as_view({'post': 'check_push_authentication'}), name='check-push-auth'),
    path('push-auth/respond/', views.AuthViewSet.as_view({'post': 'respond_to_push'}), name='respond-to-push'),
    # Add JWT endpoints
    path('token/', TokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    # Sign-out: the refresh token stops working on the server too.
    path('token/blacklist/', TokenBlacklistView.as_view(), name='token_blacklist'),
    # Short-lived, single-use WebSocket auth ticket: keeps the long-lived token
    # out of ws:// URLs / access logs (see auth_module/ws_ticket_view.py).
    path('ws-ticket/', ws_ticket_view.ws_ticket_view, name='ws-ticket'),
    path('token/verify/', TokenVerifyView.as_view(), name='token_verify'),
    # HttpOnly-cookie refresh-token endpoints (foundation for the
    # localStorage -> cookie migration). These coexist with the legacy
    # /token/ + /token/refresh/ paths above — new clients opt in via the
    # frontend feature flag, existing logged-in users keep their session.
    # See auth_module/cookie_auth_view.py for the threat-model rationale.
    path(
        'cookie/token/',
        cookie_auth_view.CookieTokenObtainView.as_view(),
        name='cookie_token_obtain',
    ),
    path(
        'cookie/token/refresh/',
        cookie_auth_view.CookieTokenRefreshView.as_view(),
        name='cookie_token_refresh',
    ),
    path(
        'cookie/token/logout/',
        cookie_auth_view.CookieTokenLogoutView.as_view(),
        name='cookie_token_logout',
    ),
    # Current-user endpoint used by the SPA bootstrap (both legacy
    # AuthContext and cookie flow) to hydrate the user profile after
    # page reload. We no longer persist the user object to localStorage;
    # see CodeQL #1048 + the SPA's utils/userStorage.js.
    path(
        'me/',
        current_user_view.CurrentUserView.as_view(),
        name='current_user',
    ),
    # Recovery key endpoints
    path('setup-recovery-key/', views.AuthViewSet.as_view({'post': 'setup_recovery_key'}), name='setup-recovery-key'),
    path('update-recovery-status/', views.AuthViewSet.as_view({'post': 'update_recovery_status'}), name='update-recovery-status'),
    path('validate-recovery-key/', views.AuthViewSet.as_view({'post': 'validate_recovery_key'}), name='validate-recovery-key'),
    path('get-encrypted-vault/', views.AuthViewSet.as_view({'post': 'get_encrypted_vault'}), name='get-encrypted-vault'),
    path('reset-with-recovery-key/', views.AuthViewSet.as_view({'post': 'reset_with_recovery_key'}), name='reset-with-recovery-key'),
    # Email verification endpoint
    path('verify-email-exists/', views.AuthViewSet.as_view({'post': 'verify_email_exists'}), name='verify-email-exists'),
    # Add these new passkey URL patterns with corrected function names
    path('passkey/register/begin/', passkey_views.webauthn_begin_registration, name='register_passkey_begin'),
    path('passkey/register/complete/', passkey_views.webauthn_complete_registration, name='register_passkey_complete'),
    path('passkey/authenticate/begin/', passkey_views.webauthn_begin_authentication, name='authenticate_passkey_begin'),
    path('passkey/authenticate/complete/', passkey_views.webauthn_complete_authentication, name='authenticate_passkey_complete'),
    # Passkey management URLs
    path('passkeys/', passkey_views.list_passkeys, name='list_passkeys'),
    path('passkeys/<int:passkey_id>/', passkey_views.delete_passkey, name='delete_passkey'),
    path('passkeys/status/', passkey_views.get_passkey_status, name='passkey_status'),
    path('passkeys/<int:passkey_id>/rename/', passkey_views.rename_passkey, name='rename_passkey'),
    # OAuth URLs
    path('oauth/providers/', oauth_views.oauth_providers, name='oauth_providers'),
    path('oauth/login-url/', oauth_views.oauth_login_url, name='oauth_login_url'),
    path('oauth/google/', oauth_views.GoogleLogin.as_view(), name='google_login'),
    path('oauth/github/', oauth_views.GitHubLogin.as_view(), name='github_login'),
    path('oauth/apple/', oauth_views.AppleLogin.as_view(), name='apple_login'),
    path('oauth/callback/', oauth_views.oauth_callback, name='oauth_callback'),
    # OAuth Authy Fallback URLs
    path('oauth/fallback/authy/', oauth_views.oauth_fallback_authy, name='oauth_fallback_authy'),
    path('oauth/fallback/authy/verify/', oauth_views.verify_authy_fallback, name='verify_authy_fallback'),
    
    # ==================== OpenID Connect (OIDC) Endpoints ====================
    # OIDC Discovery & JWKS
    path('oidc/.well-known/openid-configuration', oidc_views.oidc_discovery, name='oidc_discovery'),
    path('oidc/.well-known/jwks.json', oidc_views.oidc_jwks, name='oidc_jwks'),
    # OIDC Provider Management
    path('oidc/providers/', oidc_views.oidc_providers, name='oidc_providers'),
    # OIDC Authorization Flow
    path('oidc/authorize/', oidc_views.oidc_authorize, name='oidc_authorize'),
    path('oidc/callback/', oidc_views.oidc_callback, name='oidc_callback'),
    path('oidc/token/', oidc_views.oidc_token, name='oidc_token'),
    # OIDC UserInfo & Token Validation
    path('oidc/userinfo/', oidc_views.oidc_userinfo, name='oidc_userinfo'),
    path('oidc/validate-token/', oidc_views.oidc_validate_token, name='oidc_validate_token'),
    
    # ==================== MFA Endpoints ====================
    # Biometric Registration
    path('mfa/biometric/face/register/', mfa_views.register_face, name='register_face'),
    path('mfa/biometric/voice/register/', mfa_views.register_voice, name='register_voice'),
    
    # Biometric Authentication
    path('mfa/biometric/authenticate/', mfa_views.authenticate_biometric, name='authenticate_biometric'),
    
    # Continuous Authentication
    path('mfa/continuous-auth/start/', mfa_views.start_continuous_auth, name='start_continuous_auth'),
    path('mfa/continuous-auth/update/', mfa_views.update_continuous_auth, name='update_continuous_auth'),
    
    # Adaptive MFA
    path('mfa/assess-risk/', mfa_views.assess_mfa_risk, name='assess_mfa_risk'),
    path('mfa/factors/', mfa_views.get_mfa_factors, name='get_mfa_factors'),
    path('mfa/policy/', mfa_views.mfa_policy, name='mfa_policy'),
    
    # Authentication History
    path('mfa/auth-attempts/', mfa_views.auth_attempts_history, name='auth_attempts_history'),
    
    # Integrated MFA + 2FA Verification
    path('mfa/verify/', mfa_views.verify_integrated_mfa, name='verify_integrated_mfa'),
    path('mfa/requirements/', mfa_views.get_mfa_requirements, name='get_mfa_requirements'),
    
    # ==================== Primary Passkey Recovery Endpoints ====================
    # Setup primary passkey recovery backup
    path('passkey-recovery/setup/', passkey_primary_recovery_views.setup_primary_passkey_recovery, name='setup_primary_passkey_recovery'),
    # List user's recovery backups
    path('passkey-recovery/backups/', passkey_primary_recovery_views.list_passkey_recovery_backups, name='list_passkey_recovery_backups'),
    # Initiate recovery (step 1: identify user)
    path('passkey-recovery/initiate/', passkey_primary_recovery_views.initiate_primary_passkey_recovery, name='initiate_primary_passkey_recovery'),
    # Complete recovery (step 2: decrypt with recovery key)
    path('passkey-recovery/complete/', passkey_primary_recovery_views.complete_primary_passkey_recovery, name='complete_primary_passkey_recovery'),
    # Register the replacement passkey after a successful recovery
    path('passkey-recovery/register/begin/', passkey_primary_recovery_views.begin_recovery_passkey_registration, name='begin_recovery_passkey_registration'),
    path('passkey-recovery/register/complete/', passkey_primary_recovery_views.complete_recovery_passkey_registration, name='complete_recovery_passkey_registration'),
    # Fallback to social mesh recovery if primary fails
    path('passkey-recovery/fallback/', passkey_primary_recovery_views.fallback_to_social_mesh_recovery, name='fallback_to_social_mesh_recovery'),
    # Revoke a recovery backup
    path('passkey-recovery/backups/<int:backup_id>/revoke/', passkey_primary_recovery_views.revoke_recovery_backup, name='revoke_recovery_backup'),
    # Get overall recovery status
    path('passkey-recovery/status/', passkey_primary_recovery_views.get_recovery_status, name='get_passkey_recovery_status'),

    # Recovery notices: in-app list and the "this wasn't me" link
    path('recovery-notices/', recovery_notice_views.list_recovery_notices, name='recovery-notices'),
    path('recovery-notices/cancel/', recovery_notice_views.cancel_recovery_notice, name='recovery-notice-cancel'),
    path('recovery-notices/acknowledge-exposure/', recovery_notice_views.acknowledge_vault_exposure, name='recovery-notice-acknowledge-exposure'),
    
    # ==================== Quantum Recovery Endpoints ====================
    path('quantum-recovery/setup_recovery/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'setup_recovery'}), name='quantum-recovery-setup'),
    path('quantum-recovery/get_recovery_status/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'get': 'get_recovery_status'}), name='quantum-recovery-get-status'),
    path('quantum-recovery/initiate_recovery/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'initiate_recovery'}), name='quantum-recovery-initiate'),
    path('quantum-recovery/respond_to_challenge/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'respond_to_challenge'}), name='quantum-recovery-respond'),
    path('quantum-recovery/cancel_recovery/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'cancel_recovery'}), name='quantum-recovery-cancel'),
    path('quantum-recovery/approve_recovery/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'approve_recovery'}), name='quantum-recovery-approve'),
    path('quantum-recovery/enable_travel_lock/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'enable_travel_lock'}), name='quantum-recovery-travel-lock'),
    path('quantum-recovery/confirm_recovery/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'confirm_recovery'}), name='quantum-recovery-confirm'),
    path('quantum-recovery/recovery_progress/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'recovery_progress'}), name='quantum-recovery-progress'),
    path('quantum-recovery/complete_recovery/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'complete_recovery'}), name='quantum-recovery-complete'),
    path('quantum-recovery/guardian_share/', quantum_recovery_views.QuantumRecoveryViewSet.as_view({'post': 'guardian_share'}), name='quantum-recovery-guardian-share'),
    path('quantum-recovery/guardian-invitation/', quantum_recovery_views.guardian_invitation, name='quantum-recovery-guardian-invitation'),
    path('quantum-recovery/accept-guardian-invitation/', quantum_recovery_views.accept_guardian_invitation, name='quantum-recovery-accept-invitation'),

    # ==================== Layered Recovery Mesh Endpoints ====================
    # Unit 4 — wrapped DEK (master-password KEK over the user's vault DEK).
    # Server stores ciphertext only; never decrypts the blob.
    path('vault/wrapped-dek/', VaultWrappedDEKView.as_view(), name='vault-wrapped-dek'),
    # Anonymous post-recovery rotation. Used by the recovery pages
    # which run while the user is not yet authenticated; ties the
    # rotation to (username, factor_type, dek_id) so only a caller
    # who has hit lookup with a real combination can rotate.
    path('vault/wrapped-dek/recover-rotate/', WrappedDEKRecoveryRotateView.as_view(), name='vault-wrapped-dek-recover-rotate'),
    # New vault key after a recovery compromise, and the rows still sealed under an old one.
    path('vault/wrapped-dek/replace-key/', VaultKeyReplaceView.as_view(), name='vault-wrapped-dek-replace-key'),
    path('vault/wrapped-dek/stale-items/', VaultStaleItemsView.as_view(), name='vault-wrapped-dek-stale-items'),
    # Unit 5 — list/enroll wrapped-DEK recovery factors (recovery key,
    # social mesh, time-locked, passkey). Server stores ciphertext only.
    path('vault/recovery-factors/', RecoveryFactorListCreateView.as_view(), name='vault-recovery-factors'),
    # Anonymous lookup of a wrapped factor by (username, factor_type).
    # Used by the unauthenticated recovery pages to fetch the blob they
    # need to unwrap with the user's recovery secret. Returns a decoy
    # blob for unknown usernames so account existence is not leaked.
    path('vault/recovery-factors/lookup/', RecoveryFactorLookupView.as_view(), name='vault-recovery-factor-lookup'),
    # Authenticated PATCH of factor_meta. Used by the tier-2 social-
    # mesh enrollment flow to write back recovery_setup_id after
    # CircleSetup commits the guardian circle server-side.
    path('vault/recovery-factors/meta/', RecoveryFactorMetaUpdateView.as_view(), name='vault-recovery-factor-meta'),
    # Unit 6 — self-time-locked recovery. Server holds one Shamir 2-of-2
    # share; release gated by configurable delay + canary-cancellation.
    #
    # NOTE: the standalone ``vault/time-locked/enroll/`` route has been
    # retired. Stale clients calling that endpoint could replace
    # ``TimeLockedRecovery.server_half`` without rotating the matching
    # ``RecoveryWrappedDEK`` row, which would silently break any
    # previously-issued ``.dlrec`` file. All time-locked enrollments
    # MUST go through the atomic bundle endpoint below. The view class
    # is kept in ``time_locked_view.py`` for tests and is no longer
    # routable from any URL.
    path('vault/time-locked/enroll-bundle/', TimeLockedEnrollBundleView.as_view(), name='vault-time-locked-enroll-bundle'),
    path('vault/time-locked/initiate/', TimeLockedInitiateView.as_view(), name='vault-time-locked-initiate'),
    path('vault/time-locked/release/', TimeLockedReleaseView.as_view(), name='vault-time-locked-release'),
    path('vault/time-locked/canary-ack/', TimeLockedCanaryAckView.as_view(), name='vault-time-locked-canary-ack'),

    # ==================== Kyber Post-Quantum Cryptography Endpoints ====================
    # Server-side keygen/encrypt/decrypt are retired (410): they kept users'
    # private keys and plaintext on the server. See kyber_views.server_side_kem_retired.
    path('kyber/keypair/', kyber_views.server_side_kem_retired, name='kyber_generate_keypair'),
    path('kyber/keypair/batch/', kyber_views.server_side_kem_retired, name='kyber_batch_keygen'),
    path('kyber/public-key/', kyber_views.get_user_public_key, name='kyber_get_public_key'),
    path('kyber/keypair/invalidate/', kyber_views.invalidate_keypair, name='kyber_invalidate_keypair'),
    path('kyber/encrypt/', kyber_views.server_side_kem_retired, name='kyber_encrypt'),
    path('kyber/decrypt/', kyber_views.server_side_kem_retired, name='kyber_decrypt'),
    path('kyber/batch/encrypt/', kyber_views.server_side_kem_retired, name='kyber_batch_encrypt'),
    
    # Status and Metrics
    path('kyber/status/', kyber_views.get_kyber_status, name='kyber_status'),
    path('kyber/metrics/', kyber_views.get_kyber_metrics, name='kyber_metrics'),
    path('kyber/metrics/reset/', kyber_views.reset_kyber_metrics, name='kyber_reset_metrics'),
]
