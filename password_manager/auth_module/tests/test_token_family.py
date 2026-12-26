"""
auth_module.token_family: the per-user refresh-token cap.

Concurrent logins used to count and blacklist without a lock, so two
requests could pick the same "oldest" tokens and one get_or_create failed
with an IntegrityError (logged). Enforcement is now one locked transaction
with a single bulk insert.
"""
from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from datetime import timedelta
import threading
from unittest.mock import Mock, patch

from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from auth_module.login_verifier import access_token_revoked, revoke_sessions
from auth_module.token_family import (
    FamilyLimitedTokenObtainPairSerializer,
    RevocationSafeTokenRefreshSerializer,
    SessionRefreshToken,
    aenforce_token_family_limit,
    end_session,
    enforce_token_family_limit,
    issue_sign_in_token,
)


def live_ids(user):
    """The user's non-blacklisted outstanding token ids, oldest first."""
    return list(
        OutstandingToken.objects.filter(user=user, blacklistedtoken__isnull=True)
        .order_by('created_at', 'id').values_list('id', flat=True)
    )


@override_settings(SIMPLE_JWT={'REFRESH_TOKEN_FAMILY_MAX_SIZE': 3})
class TokenFamilyLimitTests(TestCase):
    """Enforcement logic on one connection (the lock itself: see below)."""

    def setUp(self):
        self.user = User.objects.create_user('family', 'family@example.com', 'Family-Pass-1!')

    def _issue(self, n):
        """Mint ``n`` refresh tokens (each records an OutstandingToken)."""
        for _ in range(n):
            RefreshToken.for_user(self.user)

    def test_oldest_tokens_beyond_the_cap_are_blacklisted(self):
        """Exactly the oldest excess tokens are blacklisted, in one pass."""
        self._issue(5)
        before = live_ids(self.user)
        self.assertEqual(enforce_token_family_limit(self.user), 2)
        self.assertEqual(live_ids(self.user), before[2:])
        self.assertEqual(
            set(BlacklistedToken.objects.values_list('token_id', flat=True)), set(before[:2]),
        )

    def test_under_the_cap_is_a_no_op(self):
        """At the cap nothing is blacklisted."""
        self._issue(3)
        self.assertEqual(enforce_token_family_limit(self.user), 0)
        self.assertFalse(BlacklistedToken.objects.exists())

    def test_running_twice_does_not_fail_or_blacklist_more(self):
        """A second pass is a no-op rather than an IntegrityError."""
        # The second pass sees the first pass's blacklist (what concurrent
        # logins now do under the row lock) and has nothing to do.
        self._issue(5)
        enforce_token_family_limit(self.user)
        self.assertEqual(enforce_token_family_limit(self.user), 0)
        self.assertEqual(len(live_ids(self.user)), 3)

    def test_already_blacklisted_tokens_are_not_counted(self):
        """Tokens revoked elsewhere (logout) do not count toward the cap."""
        self._issue(4)
        BlacklistedToken.objects.create(token_id=live_ids(self.user)[-1])
        self.assertEqual(enforce_token_family_limit(self.user), 0)

    def test_other_users_tokens_are_untouched(self):
        """The cap is per user."""
        other = User.objects.create_user('other', 'other@example.com', 'Other-Pass-1!')
        for _ in range(5):
            RefreshToken.for_user(other)
        self._issue(4)
        enforce_token_family_limit(self.user)
        self.assertEqual(len(live_ids(other)), 5)

    def test_async_entry_point(self):
        """The async wrapper enforces the same cap."""
        self._issue(4)
        self.assertEqual(async_to_sync(aenforce_token_family_limit)(self.user), 1)
        self.assertEqual(len(live_ids(self.user)), 3)

    def test_login_serializer_enforces_the_cap(self):
        """Logging in through the serializer keeps the family at the cap."""
        self._issue(3)
        serializer = FamilyLimitedTokenObtainPairSerializer(
            data={'username': 'family', 'password': 'Family-Pass-1!'}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(len(live_ids(self.user)), 3)


@override_settings(SIMPLE_JWT={'REFRESH_TOKEN_FAMILY_MAX_SIZE': 3})
class TokenFamilyLockTests(TransactionTestCase):
    """The user-row lock, with a second real connection.

    ``TokenFamilyLimitTests`` runs on one connection, where a lock never
    blocks, so it cannot tell a missing ``select_for_update()`` from a
    working one. Here a concurrent login holds the lock mid-enforcement and
    the call under test must wait for it and then see its commit.
    """

    def setUp(self):
        """A user already at the cap plus one."""
        self.user = User.objects.create_user('locked', 'locked@example.com', 'Locked-Pass-1!')
        for _ in range(4):
            RefreshToken.for_user(self.user)

    def test_enforcement_waits_for_a_concurrent_login_and_sees_its_commit(self):
        """Without the lock this pass reads the pre-commit family (4 live
        tokens) and blacklists a token the other login already handled,
        returning 1; with it, it waits, sees 3 live tokens and returns 0."""
        if connection.vendor == 'sqlite':
            self.skipTest(
                "select_for_update() row-locking needs real MVCC. SQLite "
                "serializes writers at the file level instead. Runs against "
                "Postgres in CI."
            )

        has_lock = threading.Event()
        may_commit = threading.Event()
        errors = []

        def concurrent_login():
            """Mint a token and blacklist the two oldest under the lock,
            committing only once the main thread's call has been issued."""
            try:
                with transaction.atomic():
                    User.objects.select_for_update().filter(pk=self.user.pk).exists()
                    oldest = live_ids(self.user)[:2]
                    RefreshToken.for_user(self.user)
                    has_lock.set()
                    if not may_commit.wait(timeout=5):
                        raise RuntimeError('main thread never started enforcement')
                    BlacklistedToken.objects.bulk_create(
                        [BlacklistedToken(token_id=token_id) for token_id in oldest]
                    )
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
            finally:
                connections.close_all()

        login = threading.Thread(target=concurrent_login)
        login.start()
        self.assertTrue(has_lock.wait(timeout=5), 'concurrent login never took the lock')
        # Release the other login only after this call has started, so the
        # call's lock acquisition genuinely has to wait.
        threading.Timer(0.3, may_commit.set).start()

        blacklisted = enforce_token_family_limit(self.user)
        login.join(timeout=10)

        self.assertFalse(login.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(blacklisted, 0)
        self.assertEqual(len(live_ids(self.user)), 3)
        self.assertEqual(BlacklistedToken.objects.count(), 2)


class SignInDuringRevocationTests(TransactionTestCase):
    """A sign-in whose password was checked before a revocation committed."""

    def setUp(self):
        self.user = User.objects.create_user('racer', 'racer@example.com', 'Racer-Pass-1!')

    def _sign_in(self):
        """The access token, or None if the sign-in was refused."""
        serializer = FamilyLimitedTokenObtainPairSerializer(
            data={'username': 'racer', 'password': 'Racer-Pass-1!'})
        try:
            serializer.is_valid(raise_exception=True)
        except AuthenticationFailed:
            return None
        return AccessToken(serializer.validated_data['access'])

    def _reset(self):
        user = User.objects.get(pk=self.user.pk)
        user.set_password('Racer-Pass-2!')
        user.save(update_fields=['password'])
        revoke_sessions(user)

    def _replace_key(self):
        revoke_sessions(self.user)

    def _assert_new_session(self, access):
        self.assertIsNotNone(access)
        self.assertFalse(access_token_revoked(self.user, access))
        self.assertEqual(len(live_ids(self.user)), 1)

    def test_the_old_password_gets_no_session_after_a_reset(self):
        """The reset commits while the sign-in waits for the account lock."""
        def reset_first(user_id):
            with transaction.atomic():
                self._reset()

        with patch('auth_module.token_family.lock_sessions', side_effect=reset_first):
            self.assertIsNone(self._sign_in())
        self.assertEqual(live_ids(self.user), [])

    def test_a_replacement_leaves_a_usable_token(self):
        """The replacement commits while the sign-in waits for the lock."""
        def replace_first(user_id):
            with transaction.atomic():
                self._replace_key()

        with patch('auth_module.token_family.lock_sessions', side_effect=replace_first):
            self._assert_new_session(self._sign_in())

    def test_a_revocation_right_after_the_lock_ends_the_access_token(self):
        """It commits once the lock is released, mostly in the token's own second."""
        real = FamilyLimitedTokenObtainPairSerializer.get_token

        def then_revoked(user):
            token = real(user)
            with transaction.atomic():
                revoke_sessions(self.user)
            return token

        with patch.object(FamilyLimitedTokenObtainPairSerializer, 'get_token',
                          side_effect=then_revoked):
            access = self._sign_in()
        self.assertTrue(access_token_revoked(self.user, access))
        self.assertEqual(live_ids(self.user), [])

    def test_every_other_sign_in_waits_for_the_lock_too(self):
        """Sign-ins without a password, whose user was loaded before the change."""
        from auth_module import oauth_views, oidc_views

        def commit_first(change):
            def run(user_id):
                with transaction.atomic():
                    change()
            return patch('auth_module.token_family.lock_sessions', side_effect=run)

        for views in (oauth_views, oidc_views):
            with self.subTest(views.__name__), commit_first(self._replace_key) as lock:
                access = AccessToken(views.get_tokens_for_user(self.user)['access'])
                lock.assert_called_once()
                self.assertFalse(access_token_revoked(self.user, access))
        BlacklistedToken.objects.bulk_create(
            [BlacklistedToken(token_id=pk) for pk in live_ids(self.user)])
        locked = User.objects.filter(pk=self.user.pk)
        for change in (lambda: locked.update(is_active=False),
                       lambda: locked.update(is_active=True, password='replaced')):
            with commit_first(change), self.assertRaises(AuthenticationFailed):
                issue_sign_in_token(self.user)
        self.assertEqual(live_ids(self.user), [])

    def test_a_refused_oauth_or_authy_sign_in_says_so(self):
        from django.contrib.auth.models import AnonymousUser
        from rest_framework.test import APIRequestFactory, force_authenticate
        from auth_module import oauth_views
        User.objects.filter(pk=self.user.pk).update(is_active=False)

        callback = APIRequestFactory().get('/')
        force_authenticate(callback, self.user)
        r = oauth_views.oauth_callback(callback)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.url.endswith('/login?error=auth_failed'))

        verify = APIRequestFactory().post('/', {'token': '123456'}, format='json')
        verify.user = AnonymousUser()
        verify.session = {'authy_id': 'a1', 'pending_user_id': self.user.pk}
        with patch.object(oauth_views.authy_service, 'verify_token', return_value=True):
            r = oauth_views.verify_authy_fallback(verify)
        self.assertEqual(r.status_code, 401)
        self.assertNotIn('tokens', r.data)

        for view in (oauth_views.GoogleLogin, oauth_views.GitHubLogin, oauth_views.AppleLogin):
            with self.subTest(view.__name__), \
                    patch('auth_module.oauth_views.SocialLoginView.post') as provider:
                provider.return_value.status_code = 200
                request = Mock(data={'email': 'a@example.com'})
                r = view(user=self.user).post(request)
                self.assertEqual(r.status_code, 401)
                self.assertNotIn('fallback_available', r.data)

    def test_a_sign_in_on_a_server_with_a_slower_clock_waits_too(self):
        now = timezone.now()
        with patch('auth_module.login_verifier.timezone.now', return_value=now.replace(microsecond=0)), \
                transaction.atomic():
            revoke_sessions(self.user)
        slower = now.replace(microsecond=0) - timedelta(seconds=0.5)
        with patch('auth_module.login_verifier.timezone.now', return_value=slower), \
                patch('auth_module.login_verifier.time.sleep') as sleep:
            issue_sign_in_token(self.user)
        sleep.assert_called_once_with(1.5)

    def _sign_in_while_open(self, change):
        """Sign in while ``change`` has run but not committed; it commits 0.5 s
        later. Without the lock the sign-in would finish before that."""
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        applied = threading.Event()
        may_commit = threading.Event()
        errors = []

        def revocation():
            try:
                with transaction.atomic():
                    change()
                    applied.set()
                    if not may_commit.wait(timeout=10):
                        raise RuntimeError('the sign-in never started')
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
            finally:
                connections.close_all()

        other = threading.Thread(target=revocation)
        other.start()
        self.assertTrue(applied.wait(timeout=10), errors)
        timer = threading.Timer(0.5, may_commit.set)
        timer.start()
        access = self._sign_in()
        other.join(timeout=10)
        self.assertEqual(errors, [])
        return access

    def test_sign_out_waits_for_a_refresh_and_ends_its_new_token(self):
        if connection.vendor == 'sqlite':
            self.skipTest('needs row locks; runs against Postgres in CI')
        raw = str(issue_sign_in_token(self.user))
        rotating, resume = threading.Event(), threading.Event()
        errors = []
        blacklist = SessionRefreshToken.blacklist

        def paused(token):
            rotating.set()  # its own token passed the checks and is not blacklisted yet
            if not resume.wait(timeout=10):
                raise RuntimeError('the sign-out never started')
            return blacklist(token)

        def refresh():
            try:
                RevocationSafeTokenRefreshSerializer(
                    data={'refresh': raw}).is_valid(raise_exception=True)
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
            finally:
                connections.close_all()

        with patch.object(SessionRefreshToken, 'blacklist', paused):
            other = threading.Thread(target=refresh)
            other.start()
            self.assertTrue(rotating.wait(timeout=10), errors)
            threading.Timer(0.5, resume.set).start()
            end_session(raw)
            other.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(OutstandingToken.objects.filter(user=self.user).count(), 2)
        self.assertEqual(live_ids(self.user), [])

    def test_sign_in_waits_for_a_reset_and_is_refused(self):
        self.assertIsNone(self._sign_in_while_open(self._reset))
        self.assertEqual(live_ids(self.user), [])

    def test_sign_in_waits_for_a_replacement_and_works(self):
        self._assert_new_session(self._sign_in_while_open(self._replace_key))
