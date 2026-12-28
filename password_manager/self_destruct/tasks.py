"""Celery tasks for self-destructing passwords."""

from __future__ import annotations

import logging

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import PolicyKind, PolicyStatus, SelfDestructPolicy

logger = logging.getLogger(__name__)


def limit_reached(policy, now):
    """The reason this policy's deadline or use limit is over, or None."""
    kinds = set(policy.kinds or [])
    if PolicyKind.TTL in kinds and policy.expires_at and policy.expires_at <= now:
        return 'ttl_expired'
    if PolicyKind.USE_LIMIT in kinds and policy.max_uses is not None \
            and policy.access_count >= policy.max_uses:
        return 'use_limit_exceeded'
    return None


def extended_since(policy, now):
    """True if this policy expired by a limit that its owner has since moved."""
    return (policy.status == PolicyStatus.EXPIRED
            and policy.last_denied_reason in ('ttl_expired', 'use_limit_exceeded')
            and not limit_reached(policy, now))


# Not named self_destruct.tasks.expire_stale_policies, as it was: a worker from before
# mark_expired checked for changes knows that name, and would undo a revocation or an
# extension made meanwhile. It drops this one.
@shared_task(name='self_destruct.tasks.expire_reached_policies')
def expire_stale_policies() -> int:
    """
    Sweep active policies and flip anything whose deadline has passed
    to ``expired``. Runs periodically (see celery.py beat schedule).

    Returns the number of rows flipped, primarily for test observability.
    """
    now = timezone.now()
    flipped = 0

    qs = SelfDestructPolicy.objects.filter(status=PolicyStatus.ACTIVE)
    for policy in qs.iterator():
        reason = limit_reached(policy, now)
        if reason and policy.mark_expired(reason):
            flipped += 1

    if flipped:
        logger.info('expire_stale_policies: flipped %s policies', flipped)
    return flipped


# Not named self_destruct.tasks.purge_expired_ciphertext, as it was: a worker from
# before the checks below knows that name and would delete without them. It drops this one.
@shared_task(name='self_destruct.tasks.purge_owner_expired_items')
def purge_expired_ciphertext() -> int:
    """
    Hard-delete vault items whose policy has expired. This is
    the truly destructive step; we run it less frequently than the
    flip above so users have time to see the "gone" UI message before
    the row is gone.

    It cannot be undone, so it takes only the policy owner's own items, and
    only while the policy that decides access (policy_service) is an expired
    one: not an item with an active policy, nor one whose latest policy the
    owner revoked. That item stays locked, for them to delete.

    Turned off, the feature refuses no read, so nothing is deleted either.
    """
    if not getattr(settings, 'SELF_DESTRUCT_PASSWORDS_ENABLED', True):
        return 0
    try:
        from vault.models import DeletedItem, UserSalt
        from vault.models.vault_models import EncryptedVaultItem
    except Exception:
        return 0

    cutoff = timezone.now() - timezone.timedelta(hours=1)
    # Each item once, however many old policies it has; none whose item is already gone.
    candidates = SelfDestructPolicy.objects.filter(
        status=PolicyStatus.EXPIRED, updated_at__lte=cutoff,
        vault_item_id__in=EncryptedVaultItem.objects.values('id'),
    ).order_by().values_list('user_id', 'vault_item_id').distinct()

    deleted = 0
    for user_id, item_id in candidates.iterator():
        try:
            with transaction.atomic():
                # The lock of a sync (vault crud_views), first as there: one running now
                # would miss the deletion and still tell its client it is up to date.
                UserSalt.objects.select_for_update().filter(user=user_id).first()
                # The lock a policy is changed under (views.py): a change made
                # meanwhile is either seen here or refused, its item gone.
                item = EncryptedVaultItem.objects.select_for_update().filter(
                    id=item_id, user=user_id).first()
                # Locked too, as a read or the admin changes one without that lock. Not
                # waited for, since the API holds its policy while it waits for the item:
                # an item whose policy is being changed is left for the next run.
                # Sorted here, as the database sorts before it has the locks.
                policies = sorted(
                    SelfDestructPolicy.objects.select_for_update(nowait=True).filter(
                        user=user_id, vault_item_id=item_id),
                    key=lambda policy: policy.updated_at, reverse=True)
                if (item is None or not policies or policies[0].status != PolicyStatus.EXPIRED
                        or policies[0].updated_at > cutoff
                        or any(p.status == PolicyStatus.ACTIVE for p in policies)):
                    continue
                # Its owner extended it while a worker from before mark_expired checked
                # for that was expiring it: locked, but kept until the grace period
                # after the new limit is over too.
                if extended_since(policies[0], cutoff):
                    continue
                # As when its owner deletes it (vault crud_views), or a sync would leave
                # it in their other clients.
                DeletedItem.objects.create(user_id=user_id, item_id=item.item_id, deleted_at=timezone.now())
                item.delete()
                deleted += 1
        except Exception as exc:  # pragma: no cover
            logger.warning('Failed to purge vault item %s: %s', item_id, exc)

    if deleted:
        logger.info('purge_expired_ciphertext: deleted %s items', deleted)
    return deleted
