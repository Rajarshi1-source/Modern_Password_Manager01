"""
The outbox of recovery notices (PendingRecoveryNotice): an account change and
the record that its owner is owed a notice commit together, and the notice is
delivered from that record however the first attempt ends.
"""
import base64
import os
import re
import threading
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import DEFAULT, patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import ProgrammingError, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from auth_module import recovery_notice
from auth_module.auth_hash import make_auth_hash_record
from auth_module.models import PendingRecoveryNotice, RecoveryNotice, UserSalt
from auth_module.quantum_recovery_models import PasskeyRecoverySetup, RecoveryAttempt, RecoveryAuditLog
from auth_module.recovery_notice import cancel_from_notice, deliver_pending_notice, notify
from auth_module.tasks import (
    deliver_recovery_notice,
    drain_pending_recovery_notices,
    notify_passkey_recovery_started,
    send_password_reset_email,
    send_recovery_notice,
    start_guardian_recovery,
)

VERIFIER = base64.b64encode(b'v' * 32).decode()
NEW_VERIFIER = base64.b64encode(b'n' * 32).decode()
LOCMEM = 'django.core.mail.backends.locmem.EmailBackend'


class Crash(BaseException):
    """The process dies: no ``except Exception`` gets to handle it."""


def _link_token(message):
    return re.search(r'/recovery/cancel\?notice=([A-Za-z0-9_\-]+)', message.body).group(1)


def _make_due():
    PendingRecoveryNotice.objects.update(next_attempt_at=timezone.now() - timedelta(seconds=1))


@override_settings(EMAIL_BACKEND=LOCMEM)
class CrashAfterCommitTests(TransactionTestCase):
    """Real commits: what is left after a crash is what the database holds."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('owner', 'owner@example.com', VERIFIER)

    def _reset_password(self):
        from auth_module.views import password_reset_token_generator
        UserSalt.objects.create(user=self.user, salt=os.urandom(16),
                                auth_hash=make_auth_hash_record(b'r' * 32))
        return APIClient().post('/api/auth/reset_password/', {
            'uid': urlsafe_base64_encode(force_bytes(self.user.pk)),
            'token': password_reset_token_generator.make_token(self.user),
            'username': 'owner', 'new_auth_hash': base64.b64encode(b'n' * 32).decode(),
            'new_login_verifier': NEW_VERIFIER}, format='json', HTTP_USER_AGENT='Browser/1')

    def test_a_crash_between_commit_and_publish_does_not_lose_the_notice(self):
        with patch.object(deliver_recovery_notice, 'apply_async', side_effect=Crash), \
                self.assertRaises(Crash):
            self._reset_password()
        # The reset is committed and nothing has told the owner.
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NEW_VERIFIER))
        self.assertFalse(RecoveryNotice.objects.exists())
        self.assertEqual(mail.outbox, [])
        pending = PendingRecoveryNotice.objects.get()

        self.assertEqual(drain_pending_recovery_notices(), 1)
        notice = RecoveryNotice.objects.get()
        self.assertEqual(
            (notice.user, notice.event, notice.ip_address, notice.user_agent, notice.occurred_at),
            (self.user, 'reset_completed', '127.0.0.1', 'Browser/1', pending.occurred_at))
        self.assertTrue(notice.email_sent)
        self.assertFalse(PendingRecoveryNotice.objects.exists())
        self.assertEqual(len(mail.outbox), 1)
        # The late link still does what the notice is for.
        self.assertTrue(cancel_from_notice(_link_token(mail.outbox[0])))
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

        self.assertEqual(drain_pending_recovery_notices(), 0)
        self.assertEqual((RecoveryNotice.objects.count(), len(mail.outbox)), (1, 1))

    def test_a_job_neither_the_broker_nor_the_pool_takes_is_delivered_later(self):
        with patch.object(deliver_recovery_notice, 'apply_async', side_effect=OSError('down')), \
                patch('auth_module.recovery_notice._fallback_pool') as pool:
            pool.submit.side_effect = RuntimeError('shutting down')
            self.assertEqual(self._reset_password().status_code, 200)
        self.assertFalse(RecoveryNotice.objects.exists())
        drain_pending_recovery_notices()
        RecoveryNotice.objects.get(event='reset_completed', email_sent=True)

    def test_a_crash_after_the_notice_is_written_still_gets_its_link_emailed(self):
        with patch.object(deliver_recovery_notice, 'apply_async'):
            notify(self.user, 'reset_completed')
        with patch('auth_module.recovery_notice.send_mail', side_effect=Crash), \
                self.assertRaises(Crash):
            drain_pending_recovery_notices()
        written = RecoveryNotice.objects.get()
        self.assertFalse(written.email_sent)
        # Leased to the worker that died, so nobody else sends it meanwhile...
        self.assertEqual(drain_pending_recovery_notices(), 0)
        self.assertEqual(mail.outbox, [])
        # ...until the lease ends. Same notice, same window.
        _make_due()
        self.assertEqual(drain_pending_recovery_notices(), 1)
        notice = RecoveryNotice.objects.get()
        self.assertEqual((notice.pk, notice.cancel_until, notice.email_sent),
                         (written.pk, written.cancel_until, True))
        self.assertTrue(cancel_from_notice(_link_token(mail.outbox[0])))

    def test_a_rolled_back_change_leaves_nothing_to_send(self):
        with patch.object(deliver_recovery_notice, 'apply_async') as queued, \
                self.assertRaises(ValueError), transaction.atomic():
            notify(self.user, 'reset_completed')
            raise ValueError
        queued.assert_not_called()
        self.assertFalse(PendingRecoveryNotice.objects.exists())

    @skipUnless(connection.features.has_select_for_update_skip_locked, 'needs SKIP LOCKED')
    def test_two_workers_at_once_deliver_a_row_once(self):
        with patch.object(deliver_recovery_notice, 'apply_async'):
            notify(self.user, 'reset_completed')
        pending = PendingRecoveryNotice.objects.get()
        holding, release = threading.Event(), threading.Event()
        real_create = recovery_notice.create_notice

        def slow_create(*args, **kwargs):
            holding.set()
            release.wait(10)
            return real_create(*args, **kwargs)

        def first_worker():
            try:
                deliver_pending_notice(pending.pk)
            finally:
                connection.close()

        with patch('auth_module.recovery_notice.create_notice', slow_create):
            worker = threading.Thread(target=first_worker)
            worker.start()
            try:
                self.assertTrue(holding.wait(10))
                # The row is locked and its claim not committed: skipped, not waited for.
                self.assertIsNone(deliver_pending_notice(pending.pk))
            finally:
                release.set()
                worker.join(10)
        self.assertIsNone(deliver_pending_notice(pending.pk))
        self.assertEqual((RecoveryNotice.objects.count(), len(mail.outbox)), (1, 1))

    @skipUnless(connection.features.has_select_for_update_skip_locked, 'needs SKIP LOCKED')
    def test_an_unlock_does_not_go_past_a_notice_a_worker_is_writing(self):
        link = recovery_notice.create_notice(self.user, 'reset_completed').cancel_link
        self.assertTrue(cancel_from_notice(link.split('notice=')[1]))
        pending = PendingRecoveryNotice.objects.create(user=self.user, event='recovery_completed')
        holding, release = threading.Event(), threading.Event()

        def worker_with_the_row():
            try:
                with transaction.atomic():
                    PendingRecoveryNotice.objects.select_for_update().get(pk=pending.pk)
                    holding.set()
                    release.wait(10)
            finally:
                connection.close()

        def unlock():
            call_command('unlock_recovery_locked_account', 'owner', '--operator', 'agent-7',
                         '--reason', 'ticket 42', '--revoke-last-recovery-factor')

        worker = threading.Thread(target=worker_with_the_row)
        worker.start()
        try:
            self.assertTrue(holding.wait(10))
            with self.assertRaisesRegex(CommandError, 'try again'):
                unlock()
        finally:
            release.set()
            worker.join(10)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        with patch.object(deliver_recovery_notice, 'apply_async'):
            unlock()
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)


@override_settings(EMAIL_BACKEND=LOCMEM)
class DeliveryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('owner', 'owner@example.com', VERIFIER)

    def _pending(self, event='reset_completed', **fields):
        return PendingRecoveryNotice.objects.create(user=self.user, event=event, **fields)

    def test_a_job_delivered_twice_and_a_sweep_give_one_notice(self):
        pending = self._pending()
        first = deliver_recovery_notice(str(pending.pk))
        self.assertIsNone(deliver_recovery_notice(str(pending.pk)))
        self.assertEqual(drain_pending_recovery_notices(), 0)
        self.assertEqual(str(RecoveryNotice.objects.get().pk), first)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_mail_outage_is_retried_with_the_same_link(self):
        pending = self._pending()
        with patch('auth_module.recovery_notice.send_mail', return_value=0) as failed:
            drain_pending_recovery_notices()
        first = re.search(r'notice=([A-Za-z0-9_\-]+)', failed.call_args.args[1]).group(1)
        pending.refresh_from_db()
        self.assertGreater(pending.next_attempt_at, timezone.now())
        written = RecoveryNotice.objects.get()  # already shown in the app
        _make_due()
        drain_pending_recovery_notices()
        self.assertEqual(RecoveryNotice.objects.get().pk, written.pk)
        self.assertFalse(PendingRecoveryNotice.objects.exists())
        self.assertEqual(_link_token(mail.outbox[0]), first)
        self.assertTrue(cancel_from_notice(first))

    def test_a_link_that_arrived_works_though_its_retry_fails(self):
        self._pending()
        # The mail server took it, but the worker died before it could note that.
        with patch('auth_module.recovery_notice.send_mail', side_effect=Crash) as accepted, \
                self.assertRaises(Crash):
            drain_pending_recovery_notices()
        arrived = re.search(r'notice=([A-Za-z0-9_\-]+)', accepted.call_args.args[1]).group(1)
        _make_due()
        with patch('auth_module.recovery_notice.send_mail', return_value=0) as retry:
            drain_pending_recovery_notices()
        retry.assert_called_once()
        self.assertTrue(cancel_from_notice(arrived))

    def test_after_the_secret_key_changed_the_link_is_replaced_only_once_sent(self):
        for sent in (False, True):
            with self.subTest(replacement_sent=sent), transaction.atomic():
                self._pending()
                with patch('auth_module.recovery_notice.send_mail', return_value=0) as send:
                    drain_pending_recovery_notices()
                    first = re.search(r'notice=([A-Za-z0-9_\-]+)', send.call_args.args[1]).group(1)
                    _make_due()
                    send.return_value = int(sent)
                    with override_settings(SECRET_KEY='another-key-for-this-test'):
                        drain_pending_recovery_notices()
                    second = re.search(r'notice=([A-Za-z0-9_\-]+)', send.call_args.args[1]).group(1)
                self.assertNotEqual(first, second)
                works, does_not = (second, first) if sent else (first, second)
                self.assertFalse(cancel_from_notice(does_not))
                self.assertTrue(cancel_from_notice(works))
                transaction.set_rollback(True)

    def test_an_email_too_late_for_a_link_leaves_the_earlier_one_working(self):
        self._pending()
        with patch('auth_module.recovery_notice.send_mail', return_value=0) as send:
            drain_pending_recovery_notices()
            first = re.search(r'notice=([A-Za-z0-9_\-]+)', send.call_args.args[1]).group(1)
            RecoveryNotice.objects.update(cancel_until=timezone.now() + timedelta(seconds=45))
            _make_due()
            send.return_value = 1
            with override_settings(SECRET_KEY='another-key-for-this-test'):
                drain_pending_recovery_notices()
        self.assertNotIn('/recovery/cancel', send.call_args.args[1])
        self.assertTrue(RecoveryNotice.objects.get().email_sent)
        self.assertTrue(cancel_from_notice(first))

    def test_the_email_is_retried_until_the_link_would_have_closed(self):
        self._pending(attempts=50)  # failures before the notice existed do not count
        with patch('auth_module.recovery_notice.send_mail', return_value=0) as send:
            for _ in range(12):
                _make_due()
                drain_pending_recovery_notices()
            self.assertEqual(send.call_count, 12)
            self.assertTrue(PendingRecoveryNotice.objects.exists())
            RecoveryNotice.objects.update(cancel_until=timezone.now() - timedelta(minutes=1))
            _make_due()
            drain_pending_recovery_notices()
        self.assertNotIn('/recovery/cancel', send.call_args.args[1])
        self.assertFalse(PendingRecoveryNotice.objects.exists())
        self.assertFalse(RecoveryNotice.objects.get().email_sent)

    def test_a_send_that_outlived_its_lease_counts_and_is_not_repeated(self):
        self._pending()

        def slow_send(*args, **kwargs):
            # The lease ends, and another worker takes the row but cannot send it.
            _make_due()
            with patch('auth_module.recovery_notice.send_mail', return_value=0) as second:
                drain_pending_recovery_notices()
            second.assert_called_once()
            return 1

        with patch('auth_module.recovery_notice.send_mail', side_effect=slow_send) as first:
            drain_pending_recovery_notices()
        sent = re.search(r'notice=([A-Za-z0-9_\-]+)', first.call_args.args[1]).group(1)
        self.assertTrue(RecoveryNotice.objects.get().email_sent)
        _make_due()
        drain_pending_recovery_notices()
        self.assertFalse(PendingRecoveryNotice.objects.exists())
        self.assertEqual(mail.outbox, [])
        self.assertTrue(cancel_from_notice(sent))

    def test_an_email_that_raises_is_retried_and_given_up_on_like_one_not_sent(self):
        from celery.exceptions import SoftTimeLimitExceeded
        pending = self._pending()
        with patch('auth_module.recovery_notice.send_mail', side_effect=ValueError('bad address')):
            drain_pending_recovery_notices()
            pending.refresh_from_db()
            self.assertGreater(pending.next_attempt_at, timezone.now())
            self.assertLess(pending.next_attempt_at, timezone.now() + timedelta(minutes=2))
        RecoveryNotice.objects.update(cancel_until=timezone.now() - timedelta(minutes=1))
        _make_due()
        # The time limit still stops the sweep.
        with patch('auth_module.recovery_notice.send_mail', side_effect=SoftTimeLimitExceeded), \
                self.assertRaises(SoftTimeLimitExceeded):
            drain_pending_recovery_notices()
        self.assertFalse(PendingRecoveryNotice.objects.exists())

    def test_a_link_with_under_an_hour_left_is_still_sent(self):
        for left, within in ((timedelta(minutes=30, seconds=30), 'within 30 minutes:'),
                             (timedelta(minutes=90, seconds=30), 'within 90 minutes:'),
                             (timedelta(hours=5), 'within 5 hours:')):
            with self.subTest(within):
                mail.outbox.clear()
                RecoveryNotice.objects.all().delete()
                self._pending()
                with patch('auth_module.recovery_notice.send_mail', return_value=0):
                    drain_pending_recovery_notices()
                RecoveryNotice.objects.update(cancel_until=timezone.now() + left)
                _make_due()
                drain_pending_recovery_notices()
                self.assertIn(within, mail.outbox[0].body)
                self.assertTrue(cancel_from_notice(_link_token(mail.outbox[0])))
                User.objects.filter(pk=self.user.pk).update(is_active=True)

    def test_an_account_without_an_email_gets_the_notice_in_the_app(self):
        User.objects.filter(pk=self.user.pk).update(email='')
        self._pending()
        drain_pending_recovery_notices()
        RecoveryNotice.objects.get(email_sent=False)
        self.assertFalse(PendingRecoveryNotice.objects.exists())

    def test_a_row_that_fails_waits_and_does_not_hold_up_the_others(self):
        bad = self._pending('recovery_completed', next_attempt_at=timezone.now() - timedelta(hours=1))
        self._pending()
        real_create = recovery_notice.create_notice

        def create(user, event, *args, **kwargs):
            if event == 'recovery_completed':
                raise OSError('no')
            return real_create(user, event, *args, **kwargs)

        with patch('auth_module.recovery_notice.create_notice', create):
            self.assertEqual(drain_pending_recovery_notices(), 1)
        RecoveryNotice.objects.get(event='reset_completed')
        bad.refresh_from_db()
        self.assertEqual((bad.attempts, bad.notice), (1, None))
        self.assertGreater(bad.next_attempt_at, timezone.now())
        _make_due()
        drain_pending_recovery_notices()
        RecoveryNotice.objects.get(event='recovery_completed')

    def test_a_link_of_an_event_support_has_since_undone_is_spent(self):
        self._pending(occurred_at=timezone.now() - timedelta(hours=2))
        RecoveryAuditLog.objects.create(user=self.user, event_type='account_unlocked', event_data={})
        drain_pending_recovery_notices()
        notice = RecoveryNotice.objects.get()
        self.assertEqual(notice.cancel_until, notice.created_at)
        self.assertNotIn('/recovery/cancel', mail.outbox[0].body)
        self.assertIn('contact support', mail.outbox[0].body)

    def test_an_unlock_between_the_notice_and_its_email_ends_the_link_too(self):
        self._pending(occurred_at=timezone.now() - timedelta(minutes=1))
        with patch('auth_module.recovery_notice.send_mail', return_value=0):
            drain_pending_recovery_notices()
        RecoveryAuditLog.objects.create(user=self.user, event_type='account_unlocked', event_data={})
        RecoveryNotice.objects.update(cancel_until=timezone.now())
        _make_due()
        drain_pending_recovery_notices()
        self.assertNotIn('/recovery/cancel', mail.outbox[0].body)
        self.assertLessEqual(RecoveryNotice.objects.get().cancel_until, timezone.now())

    def test_the_email_of_an_event_support_has_undone_is_retried_as_long_as_any(self):
        self._pending(occurred_at=timezone.now() - timedelta(hours=2))
        RecoveryAuditLog.objects.create(user=self.user, event_type='account_unlocked', event_data={})
        with patch('auth_module.recovery_notice.send_mail', return_value=0):
            drain_pending_recovery_notices()
        _make_due()
        drain_pending_recovery_notices()
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn('/recovery/cancel', mail.outbox[0].body)

        mail.outbox.clear()
        self._pending(occurred_at=timezone.now() - timedelta(hours=2))
        with patch('auth_module.recovery_notice.send_mail', return_value=0):
            drain_pending_recovery_notices()
            self.assertTrue(PendingRecoveryNotice.objects.exists())
            RecoveryNotice.objects.update(created_at=timezone.now() - timedelta(hours=73))
            _make_due()
            drain_pending_recovery_notices()
        self.assertFalse(PendingRecoveryNotice.objects.exists())

    def test_an_address_the_database_refuses_does_not_undo_the_change(self):
        from types import SimpleNamespace
        for address in ('unix:', 'fe80::1%eth0', '', None):
            with self.subTest(address):
                notify(self.user, 'reset_completed', SimpleNamespace(
                    META={'REMOTE_ADDR': address, 'HTTP_USER_AGENT': 'x\x00' * 600}))
                pending = PendingRecoveryNotice.objects.latest('occurred_at')
                self.assertIsNone(pending.ip_address)
                self.assertNotIn('\x00', pending.user_agent)

    def test_starting_a_recovery_anonymously_writes_no_row_for_any_account(self):
        # A row, and the time it takes, only for real accounts would tell them apart.
        from auth_module.passkey_primary_recovery_models import PasskeyRecoveryBackup
        PasskeyRecoveryBackup.objects.create(
            user=self.user, passkey_credential_id=b'cred', encrypted_credential_data=b'x',
            recovery_key_hash='0' * 64, kyber_public_key=b'k', encryption_metadata={}, is_active=True)
        anon = APIClient()
        for who in ('owner', 'nobody'):
            with patch.object(notify_passkey_recovery_started, 'apply_async') as passkey, \
                    patch.object(send_password_reset_email, 'apply_async') as reset, \
                    self.captureOnCommitCallbacks(execute=True):
                anon.post('/api/auth/passkey-recovery/initiate/', {'username_or_email': who}, format='json')
                anon.post('/api/auth/request_password_reset/',
                          {'email': f'{who}@example.com'}, format='json')
            self.assertEqual((passkey.call_count, reset.call_count), (1, 1), who)
            self.assertFalse(PendingRecoveryNotice.objects.exists())


@override_settings(EMAIL_BACKEND=LOCMEM)
class RolloutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('owner', 'owner@example.com', VERIFIER)

    def test_a_worker_from_before_the_outbox_cannot_send_the_notice_twice(self):
        # It has no such task, so it drops the job; the row waits for a new worker.
        with patch.object(deliver_recovery_notice, 'apply_async') as dropped, \
                self.captureOnCommitCallbacks(execute=True):
            notify(self.user, 'reset_completed')
        self.assertNotEqual(deliver_recovery_notice.name, 'auth_module.tasks.send_recovery_notice')
        self.assertEqual(dropped.call_args.args[0], (str(PendingRecoveryNotice.objects.get().pk),))
        self.assertEqual(drain_pending_recovery_notices(), 1)
        RecoveryNotice.objects.get()

    def test_a_job_from_before_the_outbox_survives_a_worker_ahead_of_the_migration(self):
        # Its notice has no row to be sent from again.
        happened = timezone.now() - timedelta(hours=2)
        with patch('auth_module.recovery_notice.create_notice', wraps=recovery_notice.create_notice,
                   side_effect=[ProgrammingError('no column occurred_at'), DEFAULT]) as attempts:
            send_recovery_notice.apply(args=[self.user.pk, 'reset_completed'],
                                       headers={'occurred_at': happened.isoformat()})
        self.assertEqual(attempts.call_count, 2)
        self.assertEqual(RecoveryNotice.objects.get().occurred_at, happened)
        self.assertEqual(len(mail.outbox), 1)

    def test_the_other_recovery_emails_survive_it_too(self):
        PasskeyRecoverySetup.objects.create(
            user=self.user, total_shards=5, threshold_shards=3, is_active=True, secret_check=b'k' * 48)
        key = base64.b64encode(b'p' * 1216).decode()
        token_hash = base64.b64encode(b't' * 32).decode()
        for task, args in (
                (send_password_reset_email, (self.user.email, '203.0.113.9', 'Browser/1')),
                (notify_passkey_recovery_started, (self.user.pk,)),
                (start_guardian_recovery,
                 (self.user.email, key, 'device', '203.0.113.9', 'Browser/1', token_hash))):
            with self.subTest(task.name):
                mail.outbox.clear()
                RecoveryNotice.objects.all().delete()
                with patch('auth_module.recovery_notice.create_notice', wraps=recovery_notice.create_notice,
                           side_effect=[ProgrammingError('no column occurred_at'), DEFAULT]):
                    task.apply(args=args)
                self.assertEqual(len(mail.outbox), 1)
                self.assertTrue(RecoveryNotice.objects.get().email_sent)
        self.assertEqual(RecoveryAttempt.objects.count(), 1)

    def test_the_sweep_is_scheduled(self):
        from password_manager.celery import app
        entries = [e for e in app.conf.beat_schedule.values()
                   if e['task'] == drain_pending_recovery_notices.name]
        self.assertEqual(len(entries), 1)
