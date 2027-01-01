"""
Dead drops sealed in the browser: the server takes, keeps and returns ciphertext
only, once, to someone who has the link.
"""

import base64
import json
import os
import threading
import time
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from mesh_deaddrop.models import DeadDrop, DeadDropAccess, DeadDropFragment
from mesh_deaddrop.tasks.deaddrop_tasks import check_expired_deaddrops
from password_manager.throttling import DeadDropCollectThrottle

LIST = '/api/mesh/deaddrops/'
PLAIN = 'correct horse battery staple'


def b64url(data):
    return base64.urlsafe_b64encode(data).decode().rstrip('=')


class SealedDropMixin:
    def setUp(self):
        self.owner = User.objects.create_user('owner', password='x')  # noqa: S106
        self.recipient = User.objects.create_user('recipient', password='x')  # noqa: S106
        self.client = self.api(self.owner)
        self.sealed = b'\x01' + os.urandom(12 + 256 + 16)
        self.code = b64url(os.urandom(32))
        throttle = patch.object(DeadDropCollectThrottle, 'allow_request', return_value=True)
        throttle.start()
        self.addCleanup(throttle.stop)

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def body(self, **changes):
        return {
            'title': 'For Sam', 'sealed_secret': b64url(self.sealed),
            'access_code': self.code, 'expires_in_hours': 24, **changes,
        }

    def create(self, **changes):
        return self.client.post(LIST, self.body(**changes), format='json')

    def new_drop(self):
        response = self.create()
        self.assertEqual(response.status_code, 201, response.data)
        return DeadDrop.objects.get(id=response.data['dead_drop']['id'])

    def collect(self, drop, code=None, user=None):
        return self.api(user or self.recipient).post(
            f'{LIST}{drop.id}/collect/', {'access_code': code or self.code}, format='json')

    def old_drop(self, **changes):
        drop = DeadDrop.objects.create(**{
            'owner': self.owner, 'title': 'Old', 'latitude': 1, 'longitude': 1,
            'encrypted_secret': b'old', 'secret_hash': 'hash-of-secret', 'status': 'active',
            'expires_at': timezone.now() + timedelta(days=1), **changes,
        })
        for index in range(1, 4):
            DeadDropFragment.objects.create(
                dead_drop=drop, fragment_index=index, encrypted_fragment=b'share', fragment_hash='h')
        return drop

    def assertErased(self, drop):
        drop.refresh_from_db()
        self.assertFalse(drop.is_active)
        self.assertEqual(bytes(drop.encrypted_secret), b'')
        self.assertEqual(drop.secret_hash, '')
        for fragment in drop.fragments.all():
            self.assertEqual((bytes(fragment.encrypted_fragment), fragment.fragment_hash), (b'', ''))


class SealedDropTestCase(SealedDropMixin, TestCase):
    pass


class CreateTests(SealedDropTestCase):
    def test_stores_only_the_ciphertext(self):
        drop = self.new_drop()
        self.assertTrue(drop.is_client_sealed)
        self.assertEqual(drop.status, 'active')
        self.assertEqual(bytes(drop.encrypted_secret), self.sealed)
        self.assertNotIn(self.code, drop.access_code_hash)
        self.assertEqual((drop.secret_hash, drop.latitude, drop.fragments.count()), ('', None, 0))

    def test_sent_again_gives_the_same_drop(self):
        drop = self.new_drop()
        self.assertEqual(self.new_drop(), drop)
        self.assertEqual(DeadDrop.objects.count(), 1)

        # Only for the same owner and content, and only while it can be opened.
        other = self.api(self.recipient).post(LIST, self.body(), format='json')
        self.assertNotEqual(other.data['dead_drop']['id'], str(drop.id))
        changed = self.create(sealed_secret=b64url(b'\x01' + os.urandom(60)))
        self.assertNotEqual(changed.data['dead_drop']['id'], str(drop.id))
        drop.close('cancelled')
        self.assertNotEqual(self.new_drop(), drop)

    def test_refuses_a_plain_secret(self):
        old_page = {
            'title': 'T', 'secret': PLAIN, 'latitude': '1', 'longitude': '1',
            'required_fragments': 3, 'total_fragments': 5, 'expires_in_hours': 24,
        }
        bodies = {
            'the old page': old_page,
            'next to a sealed one': self.body(secret=PLAIN),
            'in the sealed field': self.body(sealed_secret=PLAIN),
            'encoded in the sealed field': self.body(sealed_secret=b64url(PLAIN.encode() * 3)),
        }
        for name, body in bodies.items():
            with self.subTest(name):
                response = self.client.post(LIST, body, format='json')
                self.assertEqual(response.status_code, 400)
                self.assertNotIn(PLAIN, json.dumps(response.data))
        self.assertFalse(DeadDrop.objects.exists())

    def test_refuses_malformed_values(self):
        for change in (
            {'sealed_secret': b64url(b'\x01' + os.urandom(28))},  # no room for any content
            {'sealed_secret': b64url(b'\x02' + os.urandom(60))},  # unknown version
            {'sealed_secret': 'A' * (96 * 1024 + 1)},
            {'access_code': '1234'},
            {'access_code': self.code[:-1] + '+'},
            {'expires_in_hours': 0},
        ):
            with self.subTest(list(change)):
                self.assertEqual(self.create(**change).status_code, 400)

    def test_does_not_keep_position_or_recipient(self):
        response = self.create(
            latitude='40.7', longitude='-74.0', location_hint='fountain', recipient_email='sam@example.com')
        drop = DeadDrop.objects.get(id=response.data['dead_drop']['id'])
        self.assertEqual(
            (drop.latitude, drop.longitude, drop.location_hint, drop.recipient_email), (None, None, '', None))


class CollectTests(SealedDropTestCase):
    def test_link_holder_gets_the_ciphertext_once(self):
        drop = self.new_drop()
        response = self.collect(drop)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {'title', 'sealed_secret'})
        self.assertEqual(base64.urlsafe_b64decode(response.data['sealed_secret']), self.sealed)
        self.assertErased(drop)
        self.assertEqual(drop.status, 'collected')
        self.assertEqual(self.collect(drop).status_code, 410)

    def test_wrong_code_gets_nothing_and_leaves_the_drop(self):
        drop = self.new_drop()
        response = self.collect(drop, code=b64url(os.urandom(32)))
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('sealed_secret', response.data)
        self.assertEqual(self.collect(drop).status_code, 200)

    def test_needs_a_code_and_an_account(self):
        drop = self.new_drop()
        url = f'{LIST}{drop.id}/collect/'
        self.assertEqual(self.api(self.recipient).post(url, {}, format='json').status_code, 400)
        self.assertEqual(APIClient().post(url, {'access_code': self.code}, format='json').status_code, 401)

    def test_expired_and_cancelled_drops_stay_shut(self):
        expired = self.new_drop()
        DeadDrop.objects.filter(id=expired.id).update(expires_at=timezone.now() - timedelta(seconds=1))
        cancelled = self.new_drop()
        self.assertNotEqual(cancelled, expired)
        self.assertEqual(self.client.post(f'{LIST}{cancelled.id}/cancel/').status_code, 200)
        for drop in (expired, cancelled):
            self.assertEqual(self.collect(drop).status_code, 410)
        expired.refresh_from_db()
        self.assertTrue(expired.is_active)  # refused for its date, not because it was closed

    def test_log_says_who_but_not_where_from(self):
        drop = self.new_drop()
        self.collect(drop, code=b64url(os.urandom(32)))
        self.collect(drop)
        logs = DeadDropAccess.objects.order_by('access_time')
        self.assertEqual([log.result for log in logs], ['access_code_wrong', 'success'])
        for log in logs:
            self.assertEqual(log.accessor, self.recipient)
            self.assertEqual(
                (log.claimed_latitude, log.claimed_longitude, log.access_ip, log.user_agent), (None, None, None, ''))


class ConcurrentRequestTests(SealedDropMixin, TransactionTestCase):
    def test_only_one_of_two_simultaneous_requests_gets_the_secret(self):
        if connection.vendor == 'sqlite':
            self.skipTest('SQLite has no row locks. Runs against PostgreSQL in CI.')
        drop = self.new_drop()
        both_checked = threading.Barrier(2)
        statuses = []
        real_collected = DeadDrop.mark_collected

        def mark_collected(self, user=None):
            # Without the row lock both requests get here before either closes the drop.
            try:
                both_checked.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
            real_collected(self, user)

        def request():
            try:
                statuses.append(self.collect(drop).status_code)
            finally:
                connections.close_all()

        with patch.object(DeadDrop, 'mark_collected', mark_collected):
            threads = [threading.Thread(target=request) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertEqual(sorted(statuses), [200, 410])
        self.assertEqual(DeadDropAccess.objects.filter(dead_drop=drop, result='success').count(), 1)

    def test_a_retry_that_overlaps_the_first_request_gets_the_same_drop(self):
        if connection.vendor == 'sqlite':
            self.skipTest('SQLite has no row locks. Runs against PostgreSQL in CI.')
        both_checked = threading.Barrier(2)
        ids = []
        real_save = DeadDrop.save

        def save(self, *args, **kwargs):
            # Without the lock both requests get here before either has saved a drop.
            try:
                both_checked.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
            real_save(self, *args, **kwargs)

        def request():
            try:
                response = self.api(self.owner).post(LIST, self.body(), format='json')
                ids.append(response.data['dead_drop']['id'])
            finally:
                connections.close_all()

        with patch.object(DeadDrop, 'save', save):
            threads = [threading.Thread(target=request) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertEqual(len(ids), 2)
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(DeadDrop.objects.count(), 1)

    def test_a_cancellation_and_the_wipe_command_do_not_deadlock(self):
        if connection.vendor == 'sqlite':
            self.skipTest('SQLite has no row locks. Runs against PostgreSQL in CI.')
        drop = self.old_drop(status='expired', is_active=False)
        statuses = []
        threads = []

        def cancel():
            try:
                statuses.append(self.client.post(f'{LIST}{drop.id}/cancel/').status_code)
            finally:
                connections.close_all()

        def cancel_before_drops_are_updated(execute, sql, params, many, context):
            if sql.startswith(f'UPDATE "{DeadDrop._meta.db_table}" ') and not threads:
                threads.append(threading.Thread(target=cancel))
                threads[0].start()
                for _ in range(100):  # until the cancellation waits for this transaction
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT count(*) FROM pg_locks WHERE NOT granted')
                        if cursor.fetchone()[0]:
                            break
                    time.sleep(0.05)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(cancel_before_drops_are_updated):
            call_command('wipe_legacy_deaddrops', '--confirm', stdout=StringIO())
        threads[0].join(timeout=20)

        self.assertEqual(statuses, [200])
        self.assertErased(drop)
        self.assertEqual(drop.status, 'cancelled')


class EraseTests(SealedDropTestCase):
    def test_cancel_and_delete_erase(self):
        for drop in (self.new_drop(), self.old_drop()):
            self.client.post(f'{LIST}{drop.id}/cancel/')
            self.assertErased(drop)
        drop = self.new_drop()
        self.client.delete(f'{LIST}{drop.id}/')
        self.assertErased(drop)

    def test_cannot_cancel_someone_elses_drop(self):
        drop = self.new_drop()
        self.assertEqual(self.api(self.recipient).post(f'{LIST}{drop.id}/cancel/').status_code, 404)
        self.assertEqual(self.collect(drop).status_code, 200)

    @patch('mesh_deaddrop.tasks.deaddrop_tasks.notify_owner_deaddrop_expired.delay')
    def test_expiry_erases(self, _notify):
        drops = [self.new_drop(), self.old_drop()]
        DeadDrop.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        check_expired_deaddrops()
        for drop in drops:
            self.assertErased(drop)
            self.assertEqual(drop.status, 'expired')

    @patch('mesh_deaddrop.tasks.deaddrop_tasks.notify_owner_deaddrop_expired.delay', side_effect=OSError)
    @patch('mesh_deaddrop.tasks.deaddrop_tasks.EXPIRE_BATCH_SIZE', 1)
    def test_expiry_erases_all_when_the_notice_cannot_be_queued(self, _notify):
        drops = [self.new_drop(), self.old_drop(), self.new_drop()]
        DeadDrop.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        still_open = self.new_drop()
        check_expired_deaddrops()
        still_open.refresh_from_db()
        self.assertEqual(bytes(still_open.encrypted_secret), self.sealed)
        for drop in drops:
            drop.refresh_from_db()
            self.assertEqual((bytes(drop.encrypted_secret), drop.secret_hash), (b'', ''))
            self.assertFalse(drop.fragments.exclude(encrypted_fragment=b'').exists())
            self.assertEqual((drop.status, drop.is_active), ('active', True))  # the notice is retried


class OldDropTests(SealedDropTestCase):
    def test_cannot_be_collected(self):
        self.assertEqual(self.collect(self.old_drop()).status_code, 403)

    def test_owner_can_tell_them_apart_and_sees_no_hash(self):
        self.old_drop()
        self.new_drop()
        listed = {d['title']: d['is_client_sealed'] for d in self.client.get(LIST).data['dead_drops']}
        self.assertEqual(listed, {'Old': False, 'For Sam': True})
        detail = self.client.get(f"{LIST}{DeadDrop.objects.get(title='Old').id}/").data
        self.assertNotIn('hash-of-secret', str(detail))

    def test_wipe_command(self):
        open_old, sealed = self.old_drop(), self.new_drop()
        closed_old = self.old_drop(status='expired', is_active=False)

        out = StringIO()
        call_command('wipe_legacy_deaddrops', stdout=out)
        closed_old.refresh_from_db()
        self.assertIn('still holding a secret: 1', out.getvalue())
        self.assertEqual(closed_old.secret_hash, 'hash-of-secret')

        # Its owner cancels it while the command runs.
        def cancel_before_first_update(execute, sql, params, many, context):
            if sql.startswith('UPDATE') and not cancelled:
                cancelled.append(True)
                DeadDrop.objects.filter(pk=closed_old.pk).update(status='cancelled')
            return execute(sql, params, many, context)
        cancelled = []
        out = StringIO()
        with connection.execute_wrapper(cancel_before_first_update):
            call_command('wipe_legacy_deaddrops', '--confirm', stdout=out)
        self.assertIn('Erased 1.', out.getvalue())
        self.assertErased(closed_old)
        self.assertEqual(closed_old.status, 'cancelled')
        for drop, secret in ((open_old, b'old'), (sealed, self.sealed)):
            drop.refresh_from_db()
            self.assertTrue(drop.is_active)
            self.assertEqual(bytes(drop.encrypted_secret), secret)
