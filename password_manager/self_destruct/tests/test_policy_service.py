"""Tests for the self-destruct policy engine."""

from __future__ import annotations

import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from self_destruct.models import (
    PolicyKind,
    PolicyStatus,
    SelfDestructPolicy,
)
from self_destruct.services import policy_service
from self_destruct.services.geofence import GeofenceEvaluator, haversine_m
from self_destruct.tasks import expire_stale_policies, purge_expired_ciphertext
from vault.models.vault_models import EncryptedVaultItem

User = get_user_model()


class _FakeRequest:
    def __init__(self, meta=None):
        self.META = meta or {}
        self.data = {}


class _StubVault:
    def __init__(self, pk):
        self.id = pk


@override_settings(SELF_DESTRUCT_PASSWORDS_ENABLED=True)
class TTLPolicyTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='bob@example.com', password='p' * 12)
        self.vault = _StubVault(uuid.uuid4())

    def _policy(self, **kwargs):
        return SelfDestructPolicy.objects.create(
            user=self.user,
            vault_item_id=self.vault.id,
            **kwargs,
        )

    def test_ttl_expired_flips_status(self):
        self._policy(kinds=[PolicyKind.TTL], expires_at=timezone.now() - timedelta(minutes=1))
        reason = policy_service.evaluate_access(self.vault, _FakeRequest())
        self.assertEqual(reason, 'ttl_expired')
        stored = SelfDestructPolicy.objects.get(vault_item_id=self.vault.id)
        self.assertEqual(stored.status, PolicyStatus.EXPIRED)

    def test_ttl_future_allows(self):
        self._policy(kinds=[PolicyKind.TTL], expires_at=timezone.now() + timedelta(hours=1))
        self.assertEqual(policy_service.evaluate_access(self.vault, _FakeRequest()), 'allow')

    def test_burn_after_read_single_use(self):
        self._policy(kinds=[PolicyKind.BURN_AFTER_READ])
        self.assertEqual(policy_service.evaluate_access(self.vault, _FakeRequest()), 'allow')
        policy_service.record_access(self.vault, _FakeRequest())
        # Second read must be denied.
        self.assertEqual(policy_service.evaluate_access(self.vault, _FakeRequest()), 'burned')

    def test_use_limit_enforced(self):
        self._policy(kinds=[PolicyKind.USE_LIMIT], max_uses=2)
        req = _FakeRequest()
        for _ in range(2):
            self.assertEqual(policy_service.evaluate_access(self.vault, req), 'allow')
            policy_service.record_access(self.vault, req)
        self.assertEqual(policy_service.evaluate_access(self.vault, req), 'use_limit_exceeded')

    def test_expire_stale_policies_task_flips_rows(self):
        self._policy(kinds=[PolicyKind.TTL], expires_at=timezone.now() - timedelta(minutes=5))
        flipped = expire_stale_policies()
        self.assertEqual(flipped, 1)


class PurgeTest(TestCase):
    """The purge cannot be undone, so it takes only what its owner let expire."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='p' * 12)
        self.item = EncryptedVaultItem.objects.create(
            user=self.owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')

    def _policy(self, status, user=None):
        policy = SelfDestructPolicy.objects.create(
            user=user or self.owner, vault_item_id=self.item.id,
            kinds=[PolicyKind.BURN_AFTER_READ], status=status)
        SelfDestructPolicy.objects.filter(pk=policy.pk).update(
            updated_at=timezone.now() - timedelta(hours=2))

    def _purged(self):
        count = purge_expired_ciphertext()
        gone = not EncryptedVaultItem.objects.filter(pk=self.item.pk).exists()
        self.assertEqual(count, int(gone))
        return gone

    def test_an_expired_item_is_deleted(self):
        self._policy(PolicyStatus.EXPIRED)
        self.assertTrue(self._purged())

    def test_another_users_policy_does_not_delete_the_item(self):
        self._policy(PolicyStatus.EXPIRED, User.objects.create_user(username='other', password='p' * 12))
        self.assertFalse(self._purged())

    def test_an_item_with_a_newer_active_policy_is_kept(self):
        self._policy(PolicyStatus.EXPIRED)
        self._policy(PolicyStatus.ACTIVE)
        self.assertFalse(self._purged())

    def test_revoking_a_policy_does_not_delete_the_item(self):
        self._policy(PolicyStatus.REVOKED)
        self.assertFalse(self._purged())


class GeofenceTest(TestCase):
    def test_haversine_roughly_correct(self):
        # London <-> Paris is ~344 km.
        dist = haversine_m(51.5074, -0.1278, 48.8566, 2.3522)
        self.assertGreater(dist, 300_000)
        self.assertLess(dist, 400_000)

    def test_evaluator_inside_radius(self):
        ev = GeofenceEvaluator(51.5074, -0.1278, 1_000_000)  # 1000 km
        self.assertTrue(ev.contains(48.8566, 2.3522))

    def test_evaluator_outside_radius(self):
        ev = GeofenceEvaluator(51.5074, -0.1278, 10_000)  # 10 km
        self.assertFalse(ev.contains(48.8566, 2.3522))

    def test_missing_coords_fails_closed(self):
        ev = GeofenceEvaluator(51.5074, -0.1278, 10_000)
        self.assertFalse(ev.contains(None, 2.3522))
        self.assertFalse(ev.contains(48.8566, None))
