"""Tests for the self-destruct policy engine."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.db.models import F
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from self_destruct.models import (
    PolicyKind,
    PolicyStatus,
    SelfDestructPolicy,
)
from self_destruct.services import policy_service
from self_destruct.services.geofence import GeofenceEvaluator, haversine_m
from self_destruct.tasks import expire_stale_policies, purge_expired_ciphertext
from self_destruct.views import SelfDestructPolicyViewSet
from vault.models import DeletedItem, UserSalt as VaultSalt
from vault.models.vault_models import EncryptedVaultItem

User = get_user_model()


class _FakeRequest:
    def __init__(self, meta=None):
        self.META = meta or {}
        self.data = {}


def _waits_for_a_lock(*workers):
    """Each of these threads' requests is at a lock another transaction holds."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and all(worker.is_alive() for worker in workers):
        with connection.cursor() as cursor:
            cursor.execute('SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted')
            if cursor.fetchone()[0] >= len(workers):
                return True
        time.sleep(0.05)
    return False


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
        # Second read must be denied.
        self.assertEqual(policy_service.evaluate_access(self.vault, _FakeRequest()), 'burned')

    def test_a_read_allowed_by_a_policy_added_meanwhile_is_counted(self):
        added = []

        def add_after_the_first_look(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if 'FROM "self_destruct_policies"' in sql and not added:
                added.append(None)
                added[0] = self._policy(kinds=[PolicyKind.BURN_AFTER_READ])
            return result

        with connection.execute_wrapper(add_after_the_first_look):
            self.assertEqual(policy_service.evaluate_access(self.vault, _FakeRequest()), 'allow')
        self.assertEqual(policy_service.evaluate_access(self.vault, _FakeRequest()), 'burned')

    def test_use_limit_enforced(self):
        self._policy(kinds=[PolicyKind.USE_LIMIT], max_uses=2)
        req = _FakeRequest()
        for _ in range(2):
            self.assertEqual(policy_service.evaluate_access(self.vault, req), 'allow')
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

    def _policy(self, status, user=None, age=timedelta(hours=2)):
        policy = SelfDestructPolicy.objects.create(
            user=user or self.owner, vault_item_id=self.item.id,
            kinds=[PolicyKind.BURN_AFTER_READ], status=status)
        SelfDestructPolicy.objects.filter(pk=policy.pk).update(
            updated_at=timezone.now() - age)

    def _purged(self):
        count = purge_expired_ciphertext()
        gone = not EncryptedVaultItem.objects.filter(pk=self.item.pk).exists()
        self.assertEqual(count, int(gone))
        return gone

    def test_an_expired_item_is_deleted(self):
        self._policy(PolicyStatus.EXPIRED)
        self.assertTrue(self._purged())

    def test_a_deleted_item_leaves_the_owners_other_clients_too(self):
        VaultSalt.objects.create(user=self.owner, salt=b's' * 16, auth_hash=b'h' * 32)
        client = APIClient()
        client.force_authenticate(self.owner)

        def synced(last_sync):
            return client.post('/api/vault/sync/', {'last_sync': last_sync}, format='json').json()

        before = synced((timezone.now() - timedelta(minutes=1)).isoformat())
        self.assertEqual(before['deleted_items'], [])
        self._policy(PolicyStatus.EXPIRED)
        self.assertTrue(self._purged())
        self.assertEqual(synced(before['sync_time'])['deleted_items'], [self.item.item_id])

    def test_a_client_that_missed_the_deletion_does_not_bring_the_item_back(self):
        VaultSalt.objects.create(user=self.owner, salt=b's' * 16, auth_hash=b'h' * 32)
        client = APIClient()
        client.force_authenticate(self.owner)
        last_sync = (timezone.now() - timedelta(minutes=1)).isoformat()
        self._policy(PolicyStatus.EXPIRED)
        self.assertTrue(self._purged())

        new_id = str(uuid.uuid4())
        answer = client.post('/api/vault/sync/', {'last_sync': last_sync, 'items': [
            {'item_id': item_id, 'item_type': 'password', 'encrypted_data': 'edited'}
            for item_id in (self.item.item_id, new_id)]}, format='json').json()
        self.assertEqual(answer['deleted_items'], [self.item.item_id])
        self.assertEqual(
            list(EncryptedVaultItem.objects.values_list('item_id', flat=True)), [new_id])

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

    def test_revoking_a_replacement_policy_does_not_delete_the_item(self):
        self._policy(PolicyStatus.EXPIRED, age=timedelta(hours=3))
        self._policy(PolicyStatus.REVOKED)
        self.assertFalse(self._purged())

    def test_an_item_the_api_still_serves_is_kept(self):
        # An active policy decides access whatever its age.
        self._policy(PolicyStatus.ACTIVE, age=timedelta(hours=3))
        self._policy(PolicyStatus.EXPIRED)
        self.assertFalse(self._purged())
        self.assertEqual(policy_service.evaluate_access(self.item, _FakeRequest()), 'allow')

    def test_a_replacement_that_just_expired_gets_its_own_grace_period(self):
        self._policy(PolicyStatus.EXPIRED)
        self._policy(PolicyStatus.EXPIRED, age=timedelta(minutes=5))
        self.assertFalse(self._purged())

    def test_a_policy_expiring_during_the_purge_gets_its_grace_period(self):
        self._policy(PolicyStatus.ACTIVE, age=timedelta(hours=3))
        self._policy(PolicyStatus.EXPIRED)
        active = SelfDestructPolicy.objects.get(status=PolicyStatus.ACTIVE)
        expired = []

        def expire_after_the_read(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if '"self_destruct_policies"."vault_item_id" = ' in sql and not expired:
                expired.append(None)
                expired[0] = active.mark_expired('ttl_expired')
            return result

        with connection.execute_wrapper(expire_after_the_read):
            self.assertFalse(self._purged())
        self.assertEqual(expired, [True])

    def test_an_items_policies_are_read_once_and_not_after_it_is_gone(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                purge_expired_ciphertext()
            return len(captured)

        self._policy(PolicyStatus.EXPIRED, age=timedelta(minutes=5))
        self._policy(PolicyStatus.EXPIRED)
        one = queries()
        for _ in range(3):
            self._policy(PolicyStatus.EXPIRED)
        self.assertEqual(queries(), one)
        self.item.delete()
        self.assertEqual(queries(), 1)

    def test_an_extended_deadline_gets_its_own_grace_period(self):
        # Marked expired by an old worker while its owner extended it.
        self._policy(PolicyStatus.EXPIRED)
        for minutes, purged in ((30, False), (90, True)):
            SelfDestructPolicy.objects.update(
                kinds=[PolicyKind.TTL], last_denied_reason='ttl_expired',
                expires_at=timezone.now() - timedelta(minutes=minutes))
            self.assertEqual(self._purged(), purged)

    @override_settings(SELF_DESTRUCT_PASSWORDS_ENABLED=False)
    def test_nothing_is_deleted_while_the_feature_is_off(self):
        self._policy(PolicyStatus.EXPIRED)
        self.assertFalse(self._purged())

    def test_an_expiry_does_not_undo_a_revocation_made_meanwhile(self):
        self._policy(PolicyStatus.ACTIVE)
        stale = SelfDestructPolicy.objects.get()
        SelfDestructPolicy.objects.update(status=PolicyStatus.REVOKED)
        self.assertFalse(stale.mark_expired('ttl_expired'))
        self.assertEqual(SelfDestructPolicy.objects.get().status, PolicyStatus.REVOKED)


class PurgeLockTest(TransactionTestCase):
    def test_the_purge_waits_for_a_running_sync(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        owner = User.objects.create_user(username='owner', password='p' * 12)
        VaultSalt.objects.create(user=owner, salt=b's' * 16, auth_hash=b'h' * 32)
        item = EncryptedVaultItem.objects.create(
            user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        SelfDestructPolicy.objects.create(
            user=owner, vault_item_id=item.id, kinds=[PolicyKind.BURN_AFTER_READ], status=PolicyStatus.EXPIRED)
        SelfDestructPolicy.objects.update(updated_at=timezone.now() - timedelta(hours=2))

        def purge():
            try:
                purge_expired_ciphertext()
            finally:
                connections.close_all()

        worker = threading.Thread(target=purge)
        with transaction.atomic():
            VaultSalt.objects.select_for_update().get(user=owner)  # as a sync does
            worker.start()
            self.assertTrue(_waits_for_a_lock(worker), 'the purge did not wait for the sync')
            sync_time = timezone.now()
        worker.join(timeout=10)
        self.assertGreater(DeletedItem.objects.get(item_id=item.item_id).deleted_at, sync_time)

    def test_an_edit_during_the_deletion_does_not_bring_the_item_back(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        owner = User.objects.create_user(username='owner', password='p' * 12)
        item = EncryptedVaultItem.objects.create(
            user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        answers = []

        def edit():
            try:
                client = APIClient(raise_request_exception=False)
                client.force_authenticate(owner)
                answers.append(client.patch(
                    f'/api/vault/{item.id}/', {'encrypted_data': 'edited'}, format='json').status_code)
            finally:
                connections.close_all()

        worker = threading.Thread(target=edit)
        with transaction.atomic():
            EncryptedVaultItem.objects.filter(pk=item.pk).delete()
            worker.start()
            self.assertTrue(_waits_for_a_lock(worker), 'the edit did not wait for the deletion')
        worker.join(timeout=10)
        self.assertEqual(answers, [404])
        self.assertFalse(EncryptedVaultItem.objects.exists())

    def test_changes_to_two_policies_of_one_item_do_not_deadlock(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        owner = User.objects.create_user(username='owner', password='p' * 12)
        item = EncryptedVaultItem.objects.create(
            user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        active, expired = (SelfDestructPolicy.objects.create(
            user=owner, vault_item_id=item.id, kinds=[PolicyKind.BURN_AFTER_READ], status=status)
            for status in (PolicyStatus.ACTIVE, PolicyStatus.EXPIRED))
        answers = {}

        def request(method, path):
            try:
                client = APIClient(raise_request_exception=False)
                client.force_authenticate(owner)
                answers[method] = getattr(client, method)(f'/api/self-destruct/policies/{path}').status_code
            finally:
                connections.close_all()

        workers = [threading.Thread(target=request, args=args) for args in (
            ('delete', f'{active.id}/'), ('post', f'{expired.id}/revoke/'))]
        with transaction.atomic():
            EncryptedVaultItem.objects.select_for_update().get(pk=item.pk)
            for started, worker in enumerate(workers, 1):
                worker.start()
                self.assertTrue(_waits_for_a_lock(*workers[:started]))
        for worker in workers:
            worker.join(timeout=10)
        self.assertEqual(answers, {'delete': 204, 'post': 200})

    def test_only_one_of_two_simultaneous_reads_passes_a_single_use_policy(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        owner = User.objects.create_user(username='owner', password='p' * 12)
        item = EncryptedVaultItem.objects.create(
            user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        SelfDestructPolicy.objects.create(
            user=owner, vault_item_id=item.id, kinds=[PolicyKind.BURN_AFTER_READ])
        answers = []

        def read():
            try:
                client = APIClient()
                client.force_authenticate(owner)
                answers.append(client.get(f'/api/vault/{item.id}/').status_code)
            finally:
                connections.close_all()

        worker = threading.Thread(target=read)
        with transaction.atomic():
            self.assertEqual(policy_service.evaluate_access(item, _FakeRequest()), 'allow')
            worker.start()
            self.assertTrue(_waits_for_a_lock(worker), 'the second read did not wait for the first')
        worker.join(timeout=10)
        self.assertEqual(answers, [410])

    def test_a_policy_moved_during_its_revocation_is_revoked_under_its_new_items_lock(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        owner = User.objects.create_user(username='owner', password='p' * 12)
        old, new = (EncryptedVaultItem.objects.create(
            user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
            for _ in range(2))
        policy = SelfDestructPolicy.objects.create(
            user=owner, vault_item_id=old.id, kinds=[PolicyKind.BURN_AFTER_READ],
            status=PolicyStatus.EXPIRED)
        client = APIClient()
        client.force_authenticate(owner)
        lock_items = SelfDestructPolicyViewSet._lock_items
        locked, answers = [], []

        def record(view, *item_ids):
            locked.extend(lock_items(view, *item_ids))
            return set(locked)

        def revoke():
            try:
                answers.append(client.post(f'/api/self-destruct/policies/{policy.id}/revoke/').status_code)
            finally:
                connections.close_all()

        worker = threading.Thread(target=revoke)
        with patch.object(SelfDestructPolicyViewSet, '_lock_items', record):
            with transaction.atomic():
                # As the API moves one: the policy locked, then both items.
                SelfDestructPolicy.objects.select_for_update().get(pk=policy.pk)
                list(EncryptedVaultItem.objects.select_for_update().order_by('id'))
                worker.start()
                self.assertTrue(_waits_for_a_lock(worker), 'the revocation did not wait for the move')
                SelfDestructPolicy.objects.filter(pk=policy.pk).update(vault_item_id=new.id)
            worker.join(timeout=10)
        self.assertEqual((answers, locked), ([200], [new.id]))

    def test_a_policy_saved_while_the_purge_runs_keeps_the_item(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        owner = User.objects.create_user(username='owner', password='p' * 12)
        item = EncryptedVaultItem.objects.create(
            user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        policy = {'user': owner, 'vault_item_id': item.id, 'kinds': [PolicyKind.BURN_AFTER_READ]}
        SelfDestructPolicy.objects.create(**policy, status=PolicyStatus.EXPIRED)
        SelfDestructPolicy.objects.update(updated_at=timezone.now() - timedelta(hours=2))
        deleted = []

        def purge():
            try:
                deleted.append(purge_expired_ciphertext())
            finally:
                connections.close_all()

        worker = threading.Thread(target=purge)
        with transaction.atomic():
            # As the API saves one: the item locked, then the policy.
            EncryptedVaultItem.objects.select_for_update().get(pk=item.pk)
            SelfDestructPolicy.objects.create(**policy)
            worker.start()
            self.assertTrue(_waits_for_a_lock(worker), 'the purge did not wait for the policy')
        worker.join(timeout=10)
        self.assertEqual(deleted, [0])
        self.assertTrue(EncryptedVaultItem.objects.filter(pk=item.pk).exists())

    def test_a_change_made_without_the_items_lock_is_not_overlooked(self):
        # As the admin saves one, before the purge reads it and just before it deletes.
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        owner = User.objects.create_user(username='owner', password='p' * 12)
        item = EncryptedVaultItem.objects.create(
            user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        policy = SelfDestructPolicy.objects.create(
            user=owner, vault_item_id=item.id, kinds=[PolicyKind.BURN_AFTER_READ],
            status=PolicyStatus.EXPIRED)
        SelfDestructPolicy.objects.update(updated_at=timezone.now() - timedelta(hours=2))
        deleted, waited = [], []

        def in_thread(work):
            def run():
                try:
                    work()
                finally:
                    connections.close_all()
            return threading.Thread(target=run)

        def revoke():
            SelfDestructPolicy.objects.filter(pk=policy.pk).update(status=PolicyStatus.REVOKED)

        purge = in_thread(lambda: deleted.append(purge_expired_ciphertext()))
        with transaction.atomic():
            revoke()
            purge.start()
            purge.join(timeout=10)
            self.assertEqual(deleted, [0])
            transaction.set_rollback(True)

        late = in_thread(revoke)
        delete = EncryptedVaultItem.delete

        def delete_during_a_change(item):
            late.start()
            waited.append(_waits_for_a_lock(late))
            return delete(item)

        with patch.object(EncryptedVaultItem, 'delete', delete_during_a_change):
            self.assertEqual(purge_expired_ciphertext(), 1)
        late.join(timeout=10)
        self.assertEqual(waited, [True])

    def test_policy_changes_wait_for_the_purge(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        owner = User.objects.create_user(username='owner', password='p' * 12)
        client = APIClient()
        client.force_authenticate(owner)

        def move(url):
            spare = EncryptedVaultItem.objects.create(
                user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
            return client.patch(url, {'vault_item_id': str(spare.id)}, format='json')

        for change, expected, status in (
                (lambda url: client.post(f'{url}revoke/'), 400, PolicyStatus.EXPIRED),
                (lambda url: client.patch(url, {'max_uses': 3}, format='json'), 400, PolicyStatus.EXPIRED),
                (move, 200, PolicyStatus.ACTIVE),
                (client.delete, 204, PolicyStatus.EXPIRED)):
            item = EncryptedVaultItem.objects.create(
                user=owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
            policy = SelfDestructPolicy.objects.create(
                user=owner, vault_item_id=item.id, kinds=[PolicyKind.BURN_AFTER_READ],
                status=status)
            answers = []

            def request(change=change, policy=policy, answers=answers):
                try:
                    answers.append(change(f'/api/self-destruct/policies/{policy.id}/').status_code)
                finally:
                    connections.close_all()

            worker = threading.Thread(target=request)
            with self.subTest(expected=expected), transaction.atomic():
                # As the purge does: the item locked, then deleted.
                EncryptedVaultItem.objects.select_for_update().get(pk=item.pk)
                worker.start()
                self.assertTrue(_waits_for_a_lock(worker), 'the change did not wait for the purge')
                item.delete()
            worker.join(timeout=10)
            self.assertEqual(answers, [expected])


class PolicyOwnershipTest(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='p' * 12)
        self.other = User.objects.create_user(username='other', password='p' * 12)
        self.item, self.others_item = (
            EncryptedVaultItem.objects.create(
                user=user, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
            for user in (self.owner, self.other))
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def _create(self, item_id):
        return self.client.post('/api/self-destruct/policies/', {
            'vault_item_id': str(item_id), 'kinds': ['burn']}, format='json')

    def test_a_policy_needs_an_item_of_the_callers_own(self):
        self.assertEqual(self._create(self.item.id).status_code, 201)
        foreign, unknown = self._create(self.others_item.id), self._create(uuid.uuid4())
        self.assertEqual((foreign.status_code, unknown.status_code), (400, 400))
        self.assertEqual(foreign.json(), unknown.json())
        self.assertEqual(SelfDestructPolicy.objects.count(), 1)

    def test_a_policy_cannot_be_moved_to_another_users_item(self):
        url = f"/api/self-destruct/policies/{self._create(self.item.id).json()['id']}/"
        moved = self.client.patch(url, {'vault_item_id': str(self.others_item.id)}, format='json')
        self.assertEqual(moved.status_code, 400)
        self.assertEqual(SelfDestructPolicy.objects.get().vault_item_id, self.item.id)
        self.assertEqual(self.client.patch(url, {'max_uses': 3}, format='json').status_code, 200)

    def test_a_policy_that_ended_cannot_be_moved_to_another_item(self):
        spare = EncryptedVaultItem.objects.create(
            user=self.owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        # The active one ended too, but the sweep has not marked it yet.
        for status in PolicyStatus.values:
            with self.subTest(status):
                policy = SelfDestructPolicy.objects.create(
                    user=self.owner, vault_item_id=self.item.id, kinds=[PolicyKind.TTL],
                    expires_at=timezone.now() - timedelta(minutes=1), status=status)
                moved = self.client.patch(f'/api/self-destruct/policies/{policy.id}/', {
                    'vault_item_id': str(spare.id)}, format='json')
                self.assertEqual(moved.status_code, 400)
        self.assertEqual(self.client.get(f'/api/vault/{spare.id}/').status_code, 200)

    def test_reads_of_the_old_item_do_not_use_up_the_one_a_policy_is_moved_to(self):
        spare = EncryptedVaultItem.objects.create(
            user=self.owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        policy = SelfDestructPolicy.objects.create(
            user=self.owner, vault_item_id=self.item.id, kinds=[PolicyKind.USE_LIMIT],
            max_uses=5, access_count=3)
        url = f'/api/self-destruct/policies/{policy.id}/'
        # On the same item, the reads count toward a lower limit.
        self.assertEqual(self.client.patch(url, {'max_uses': 4}, format='json').json()['access_count'], 3)
        moved = self.client.patch(url, {'vault_item_id': str(spare.id), 'max_uses': 2}, format='json')
        self.assertEqual(moved.status_code, 200)
        self.assertEqual([self.client.get(f'/api/vault/{spare.id}/').status_code for _ in range(3)],
                         [200, 200, 410])

    def test_the_admin_revokes_a_policy_but_puts_none_on_an_item(self):
        staff = User.objects.create_superuser(username='staff', email='staff@example.com', password='p' * 12)
        policy = SelfDestructPolicy.objects.create(
            user=self.owner, vault_item_id=self.item.id, kinds=[PolicyKind.BURN_AFTER_READ])
        request = RequestFactory().post('/')
        request.user = staff
        model_admin = admin.site.get_model_admin(SelfDestructPolicy)
        self.assertFalse(model_admin.has_add_permission(request))
        form = model_admin.get_form(request, policy, change=True)({
            'user': self.other.pk, 'vault_item_id': str(self.others_item.id), 'kinds': '["burn"]',
            'status': PolicyStatus.REVOKED}, instance=policy)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        policy.refresh_from_db()
        self.assertEqual((policy.user, policy.vault_item_id, policy.status),
                         (self.owner, self.item.id, PolicyStatus.REVOKED))

    def test_a_deadline_extended_during_the_sweep_is_not_expired(self):
        policy = SelfDestructPolicy.objects.create(
            user=self.owner, vault_item_id=self.item.id, kinds=[PolicyKind.TTL],
            expires_at=timezone.now() - timedelta(minutes=1))
        mark_expired = SelfDestructPolicy.mark_expired

        def extend_first(stale, reason):
            extended = self.client.patch(f'/api/self-destruct/policies/{policy.id}/', {
                'expires_at': (timezone.now() + timedelta(days=1)).isoformat()}, format='json')
            self.assertEqual(extended.status_code, 200)
            return mark_expired(stale, reason)

        with patch.object(SelfDestructPolicy, 'mark_expired', extend_first):
            self.assertEqual(expire_stale_policies(), 0)
        policy.refresh_from_db()
        self.assertEqual(policy.status, PolicyStatus.ACTIVE)

    def test_an_older_expired_policy_does_not_delete_the_item_once_a_newer_one_goes(self):
        spare = EncryptedVaultItem.objects.create(
            user=self.owner, item_id=str(uuid.uuid4()), item_type='password', encrypted_data='x')
        for change in ('delete', 'revoke then delete', 'move', 'revoke then edit the old one'):
            with self.subTest(change), transaction.atomic():
                old = SelfDestructPolicy.objects.create(
                    user=self.owner, vault_item_id=self.item.id, kinds=[PolicyKind.BURN_AFTER_READ],
                    status=PolicyStatus.EXPIRED)
                new = f"/api/self-destruct/policies/{self._create(self.item.id).json()['id']}/"
                if 'revoke' in change:
                    self.client.post(f'{new}revoke/')
                if 'edit' in change:
                    self.client.patch(f'/api/self-destruct/policies/{old.id}/', {'max_uses': 3}, format='json')
                elif 'move' in change:
                    self.client.patch(new, {'vault_item_id': str(spare.id)}, format='json')
                else:
                    self.client.delete(new)
                SelfDestructPolicy.objects.update(updated_at=F('updated_at') - timedelta(hours=2))
                self.assertEqual(purge_expired_ciphertext(), 0)
                self.assertEqual(self.client.get(f'/api/vault/{self.item.id}/').status_code, 410)
                transaction.set_rollback(True)

    def test_removing_an_overridden_policy_does_not_cancel_the_deciding_one(self):
        old, deciding = (SelfDestructPolicy.objects.create(
            user=self.owner, vault_item_id=self.item.id, kinds=[PolicyKind.BURN_AFTER_READ],
            status=PolicyStatus.EXPIRED) for _ in range(2))
        SelfDestructPolicy.objects.filter(pk=old.pk).update(updated_at=timezone.now() - timedelta(hours=3))
        SelfDestructPolicy.objects.filter(pk=deciding.pk).update(updated_at=timezone.now() - timedelta(hours=2))
        url = f'/api/self-destruct/policies/{old.id}/'
        for change, method, path, expected in (
                ('revoke', self.client.post, f'{url}revoke/', 200), ('delete', self.client.delete, url, 204)):
            with self.subTest(change), transaction.atomic():
                self.assertEqual(method(path).status_code, expected)
                self.assertEqual(purge_expired_ciphertext(), 1)
                transaction.set_rollback(True)

    def test_changing_a_policy_between_two_others_leaves_the_newest_deciding(self):
        policies = [SelfDestructPolicy.objects.create(
            user=self.owner, vault_item_id=self.item.id, kinds=[PolicyKind.BURN_AFTER_READ],
            status=PolicyStatus.EXPIRED) for _ in range(3)]
        for policy, age in zip(policies, (4, 3, 2)):
            SelfDestructPolicy.objects.filter(pk=policy.pk).update(
                updated_at=timezone.now() - timedelta(hours=age))
        url = f'/api/self-destruct/policies/{policies[1].id}/'
        for name, change in (
                ('delete', lambda: self.client.delete(url)),
                ('revoke', lambda: self.client.post(f'{url}revoke/'))):
            with self.subTest(name), transaction.atomic():
                self.assertLess(change().status_code, 300)
                self.assertEqual(purge_expired_ciphertext(), 1)
                self.assertFalse(EncryptedVaultItem.objects.filter(pk=self.item.pk).exists())
                transaction.set_rollback(True)

    def test_revoking_the_deciding_policy_keeps_the_item(self):
        for age in (3, 2):
            deciding = SelfDestructPolicy.objects.create(
                user=self.owner, vault_item_id=self.item.id, kinds=[PolicyKind.BURN_AFTER_READ],
                status=PolicyStatus.EXPIRED)
            SelfDestructPolicy.objects.filter(pk=deciding.pk).update(
                updated_at=timezone.now() - timedelta(hours=age))
        self.client.post(f'/api/self-destruct/policies/{deciding.id}/revoke/')
        self.assertEqual(purge_expired_ciphertext(), 0)

    def test_an_expired_policy_extended_since_opens_and_does_not_delete_the_item(self):
        now = timezone.now()
        for reason, limit, extended in (
                ('ttl_expired', {'kinds': ['ttl'], 'expires_at': now - timedelta(hours=3)},
                 {'expires_at': (now + timedelta(days=1)).isoformat()}),
                ('use_limit_exceeded', {'kinds': ['use_limit'], 'max_uses': 1, 'access_count': 1},
                 {'max_uses': 5})):
            for change, deleted in ((extended, 0), ({}, 1)):
                with self.subTest(reason, deleted=deleted), transaction.atomic():
                    policy = SelfDestructPolicy.objects.create(
                        user=self.owner, vault_item_id=self.item.id, status=PolicyStatus.EXPIRED,
                        last_denied_reason=reason, **limit)
                    response = self.client.patch(
                        f'/api/self-destruct/policies/{policy.id}/', change, format='json')
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()['status'], 'expired' if deleted else 'active')
                    self.assertEqual(
                        self.client.get(f'/api/vault/{self.item.id}/').status_code, 410 if deleted else 200)
                    # As if a worker from before mark_expired checked for the change expired it.
                    SelfDestructPolicy.objects.update(
                        status=PolicyStatus.EXPIRED, last_denied_reason=reason,
                        updated_at=now - timedelta(hours=2))
                    self.assertEqual(purge_expired_ciphertext(), deleted)
                    transaction.set_rollback(True)

    def test_a_burned_policy_cannot_be_extended_only_revoked(self):
        url = f"/api/self-destruct/policies/{self._create(self.item.id).json()['id']}/"
        self.assertEqual(self.client.get(f'/api/vault/{self.item.id}/').status_code, 200)
        extended = self.client.patch(url, {
            'kinds': ['burn', 'ttl'], 'expires_at': (timezone.now() + timedelta(days=1)).isoformat(),
        }, format='json')
        self.assertEqual(extended.status_code, 400)
        self.assertEqual(SelfDestructPolicy.objects.get().kinds, ['burn'])
        self.assertEqual(self.client.post(f'{url}revoke/').status_code, 200)
        SelfDestructPolicy.objects.update(updated_at=timezone.now() - timedelta(hours=2))
        self.assertEqual(purge_expired_ciphertext(), 0)

    def test_a_honeypot_is_not_given_away(self):
        from honeypot_credentials.services import HoneypotService
        honeypot = HoneypotService().create(self.owner, 'Backup admin')
        created = self._create(honeypot.id)
        self.assertEqual(created.status_code, 201)
        url = f"/api/self-destruct/policies/{created.json()['id']}/"
        self.assertEqual(self.client.post(f'{url}revoke/').json()['status'], 'revoked')
        self.assertEqual(self.client.delete(url).status_code, 204)

    def test_a_policy_whose_item_is_gone_can_only_be_deleted(self):
        url = f"/api/self-destruct/policies/{self._create(self.item.id).json()['id']}/"
        self.item.delete()
        self.assertEqual(self.client.post(f'{url}revoke/').status_code, 400)
        self.assertEqual(SelfDestructPolicy.objects.get().status, PolicyStatus.ACTIVE)
        self.assertEqual(self.client.delete(url).status_code, 204)

    def test_a_stored_policy_of_another_user_does_not_lock_the_item(self):
        SelfDestructPolicy.objects.create(
            user=self.other, vault_item_id=self.item.id, kinds=[PolicyKind.BURN_AFTER_READ],
            status=PolicyStatus.EXPIRED)
        self.assertEqual(self.client.get(f'/api/vault/{self.item.id}/').status_code, 200)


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
