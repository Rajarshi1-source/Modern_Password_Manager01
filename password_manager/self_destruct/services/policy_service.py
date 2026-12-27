"""
PolicyService
=============

Small surface area — callers invoke ``evaluate_access(vault_item, request)``
before every retrieve.

``evaluate_access`` returns one of:

* ``'allow'``     — let the caller proceed.
* ``'ttl_expired'``    — ``expires_at`` has passed.
* ``'use_limit_exceeded'`` — ``access_count >= max_uses``.
* ``'burned'``    — burn-after-reading single-use policy already fired.
* ``'out_of_geofence'`` — geofence configured and caller is outside it.
* ``'revoked'``   — owner revoked the credential.

Any non-``allow`` string is a denial and the HTTP layer converts it to
``410 Gone``. An ``allow`` decision counts as a read: it increments the
counters, flipping burn-after-reading entries to ``expired`` immediately.
"""

from __future__ import annotations

import logging
from typing import Optional

from django.db import transaction
from django.utils import timezone

from ..models import PolicyKind, PolicyStatus, SelfDestructEvent, SelfDestructPolicy
from .geofence import GeofenceEvaluator, extract_coords

logger = logging.getLogger(__name__)


def _policy_for(vault_item, include_inactive: bool = False) -> Optional[SelfDestructPolicy]:
    """
    Resolve the active policy (if any) for a given vault item, and lock it.
    ``vault_item`` may be a model instance with ``.id`` or a UUID string.

    If ``include_inactive`` is True, returns the most recent policy of any
    status. Callers use this to preserve a "burned" / "expired" denial
    reason rather than silently falling through to ``allow``.
    """
    vault_id = getattr(vault_item, 'id', None) or vault_item
    try:
        qs = SelfDestructPolicy.objects.filter(vault_item_id=vault_id)
        # Only the owner's own policy decides about their item.
        if getattr(vault_item, 'user_id', None) is not None:
            qs = qs.filter(user_id=vault_item.user_id)
        if not include_inactive:
            qs = qs.filter(status=PolicyStatus.ACTIVE).select_for_update()
        return qs.order_by('-updated_at').first()
    except (ValueError, TypeError):
        return None


@transaction.atomic
def evaluate_access(vault_item, request=None) -> str:
    """
    Returns a short reason string. ``'allow'`` means the read may proceed, and
    counts it. Any other value is a denial reason.

    The policy stays locked from the decision to the count, so a second read
    cannot pass a single-use policy meanwhile, nor another policy be used up.
    """
    policy = _policy_for(vault_item)
    if policy is None:
        # No active policy. Check for an inactive one whose denial reason
        # should still be enforced (e.g. burn-after-read already fired).
        inactive = _policy_for(vault_item, include_inactive=True)
        if inactive is not None and inactive.status == PolicyStatus.EXPIRED:
            reason = inactive.last_denied_reason or 'burned'
            return reason
        if inactive is not None and inactive.status == PolicyStatus.REVOKED:
            return 'revoked'
        if inactive is not None:
            # Added since the first look: it must be locked, checked and counted too.
            return evaluate_access(vault_item, request)
        return 'allow'  # no policy attached, normal credential.

    if policy.status == PolicyStatus.REVOKED:
        return 'revoked'

    kinds = set(policy.kinds or [])

    if PolicyKind.TTL in kinds and policy.expires_at:
        if policy.expires_at <= timezone.now():
            policy.mark_expired('ttl_expired')
            _log_event(policy, 'deny', 'ttl_expired', request)
            return 'ttl_expired'

    if PolicyKind.USE_LIMIT in kinds and policy.max_uses is not None:
        if policy.access_count >= policy.max_uses:
            policy.mark_expired('use_limit_exceeded')
            _log_event(policy, 'deny', 'use_limit_exceeded', request)
            return 'use_limit_exceeded'

    if PolicyKind.BURN_AFTER_READ in kinds and policy.access_count >= 1:
        policy.mark_expired('burned')
        _log_event(policy, 'deny', 'burned', request)
        return 'burned'

    if PolicyKind.GEOFENCE in kinds and policy.geofence_radius_m:
        evaluator = GeofenceEvaluator(
            center_lat=policy.geofence_lat or 0.0,
            center_lng=policy.geofence_lng or 0.0,
            radius_m=policy.geofence_radius_m,
        )
        lat, lng = extract_coords(request)
        if not evaluator.contains(lat, lng):
            _log_event(policy, 'deny', 'out_of_geofence', request, lat=lat, lng=lng)
            return 'out_of_geofence'

    _record_access(policy)
    return 'allow'


def _record_access(policy) -> None:
    """Increment counters for an allowed read."""
    policy.access_count = (policy.access_count or 0) + 1
    policy.last_accessed_at = timezone.now()
    policy.save(update_fields=['access_count', 'last_accessed_at', 'updated_at'])

    # Burn-after-read: flip to expired the moment we record the first
    # successful access.
    if PolicyKind.BURN_AFTER_READ in set(policy.kinds or []):
        policy.mark_expired('burned')

    # Without the request: the address of an allowed read is not kept.
    _log_event(policy, 'allow', 'ok', None)


def _log_event(policy, decision, reason, request, lat=None, lng=None):
    ip = None
    try:
        from shared.utils import get_client_ip
        ip = get_client_ip(request) if request is not None else None
    except Exception:
        pass

    try:
        # A savepoint: a failure here must not undo the count or the expiry.
        with transaction.atomic():
            SelfDestructEvent.objects.create(
                policy=policy,
                decision=decision,
                reason=reason,
                ip=ip,
                lat=lat,
                lng=lng,
            )
    except Exception as exc:  # pragma: no cover - forensic log is best effort
        logger.warning('Failed to log self-destruct event: %s', exc)
