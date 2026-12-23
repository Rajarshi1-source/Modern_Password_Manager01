"""
Recovery notices (auth_module/recovery_notice.py).

GET  /api/auth/recovery-notices/          the account's recent notices (in-app)
POST /api/auth/recovery-notices/cancel/   {"token": ...} "this wasn't me"
POST /api/auth/recovery-notices/acknowledge-exposure/   ends the warning after an unlock
"""

from django.db import transaction
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from .recovery_models_v2 import VaultWrappedDEK
from .login_verifier import is_login_verifier
from .recovery_throttling import ExposureAcknowledgeThrottle, RecoveryNoticeCancelThrottle

from .models import RecoveryNotice

from .recovery_notice import (
    acknowledge_exposure, cancel_from_notice, parse_exposed_since, unacknowledged_exposure,
)

CANCEL_ANSWER = (
    'If that link was valid and not expired, the recovery it reported has been stopped. '
    'Nothing else changes if it was not.'
)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_recovery_notices(request):
    notices = RecoveryNotice.objects.filter(user=request.user)[:50]
    wrapped = VaultWrappedDEK.objects.filter(user=request.user).first()
    return Response({'vault_exposed_since': unacknowledged_exposure(request.user),
                     'vault_key_replaced_at': wrapped.key_replaced_at if wrapped else None,
                     'username': request.user.username,
                     'notices': [{
        'id': str(n.id),
        'event': n.event,
        'description': n.get_event_display(),
        'created_at': n.created_at,
        'cancel_until': n.cancel_until,
        'cancelled_at': n.cancelled_at,
        'ip_address': n.ip_address,
        'user_agent': n.user_agent,
    } for n in notices]})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([ExposureAcknowledgeThrottle])
def acknowledge_vault_exposure(request):
    """``{exposed_since, login_verifier}``. The verifier is needed while the
    key has not been replaced since the unlock: acknowledging then also ends
    the chance to replace it, which a stolen session alone must not decide."""
    # Required: an acknowledgement is for the warning the owner was shown.
    seen = parse_exposed_since(request.data.get('exposed_since'))
    if seen is None:
        return Response({'error': 'invalid exposed_since'}, status=400)
    verifier = request.data.get('login_verifier')

    def proves_password(user):
        return user.is_active and is_login_verifier(verifier) and user.check_password(verifier)

    result = acknowledge_exposure(request.user, seen, check=proves_password)
    if result == 'refused':
        return Response({'error': 'Incorrect master password.'}, status=status.HTTP_403_FORBIDDEN)
    if result == 'stale':
        # A newer unlock replaced the one the owner was shown: show it instead.
        # In a transaction, so it is read from the primary (shared.db_router).
        with transaction.atomic():
            current = unacknowledged_exposure(request.user)
        return Response({'error': 'Support unlocked your account again. Review the new warning.',
                         'vault_exposed_since': current},
                        status=status.HTTP_409_CONFLICT)
    return Response({'vault_exposed_since': None})


@api_view(['POST'])
@permission_classes([AllowAny])
@authentication_classes([])  # a stale bearer token must not turn the cancel into a 401
@throttle_classes([RecoveryNoticeCancelThrottle])
def cancel_recovery_notice(request):
    """The same answer whether or not the token was valid, so the endpoint
    cannot be used to test tokens."""
    cancel_from_notice(request.data.get('token'))
    return Response({'message': CANCEL_ANSWER}, status=status.HTTP_200_OK)
