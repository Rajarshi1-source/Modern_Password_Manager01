"""Replacing the vault key after a recovery compromise (VaultKeyReplaceView) and
moving rows off a replaced key (VaultStaleItemsView). The server only stores and
compares ciphertext, so the values here are placeholders of the right shape; the
browser side is in sessionVaultCryptoV3.replaceKey.test.js."""
import base64
import json
import uuid
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from auth_module.login_verifier import access_token_revoked, revoke_sessions
from auth_module.models import LoginVerifierState
from auth_module.quantum_recovery_models import RecoveryAuditLog
from auth_module.recovery_models_v2 import RecoveryWrappedDEK, VaultWrappedDEK, replaced_key_proof
from auth_module.recovery_notice import acknowledge_exposure, create_notice
from auth_module.time_locked_models import TimeLockedRecovery
from shared.tests import sealed_share_fixtures as fx
from vault.models.vault_models import EncryptedVaultItem

REPLACE_URL = '/api/auth/vault/wrapped-dek/replace-key/'
STALE_URL = '/api/auth/vault/wrapped-dek/stale-items/'
WRAPPED_URL = '/api/auth/vault/wrapped-dek/'
VERIFIER = base64.b64encode(b'v' * 32).decode()
OLD_BLOB = {'v': 'wdek-1', 'kdf': 'argon2id', 'kdf_params': {}, 'salt': 'old', 'iv': 'old', 'wrapped': 'old'}
NEW_BLOB = {**OLD_BLOB, 'salt': 'new', 'iv': 'new', 'wrapped': 'new'}

RETIRED_ID = str(uuid.uuid4())


def envelope(dek_id):
    return json.dumps({'v': 'svc-gcm-2', 'iv': 'aXY=', 'ct': 'Y3Q=', 'dek_id': str(dek_id)},
                      separators=(',', ':'))


def retired(dek_id):
    return {'v': 'rdek-1', 'dek_id': str(dek_id), 'iv': 'aXY=', 'wrapped': 'd3JhcHBlZA=='}


@pytest.fixture(autouse=True)
def clear_throttles():
    cache.clear()


@pytest.fixture
def user(db):
    return User.objects.create_user(username='alice', password=VERIFIER)


@pytest.fixture
def client(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def wrapped(user):
    return VaultWrappedDEK.objects.create(user=user, blob=OLD_BLOB)


@pytest.fixture
def exposed(user):
    # What support's unlock writes: its audit entry, then (later) its notice.
    RecoveryAuditLog.objects.create(user=user, event_type='account_unlocked', event_data={})
    return create_notice(user, 'account_unlocked', send_email=False)


def shown(user):
    """The warning the owner sees (any date when there is none)."""
    from auth_module.recovery_notice import unacknowledged_exposure
    return (unacknowledged_exposure(user) or timezone.now()).isoformat()


def body(row, **overrides):
    return {'dek_id': str(row.dek_id), 'blob': NEW_BLOB, 'retired_key': retired(row.dek_id),
            'login_verifier': VERIFIER, 'exposed_since': shown(row.user), **overrides}


@pytest.mark.django_db
class TestReplaceKey:
    def test_swaps_the_key_and_keeps_the_old_one_sealed(self, client, wrapped, exposed):
        old_id = wrapped.dek_id
        r = client.post(REPLACE_URL, body(wrapped), format='json')
        assert r.status_code == 200
        wrapped.refresh_from_db()
        assert wrapped.dek_id != old_id
        assert str(wrapped.dek_id) == r.json()['dek_id']
        assert wrapped.blob == {**NEW_BLOB, 'v': 'wdek-2'}
        assert wrapped.retired_keys == [retired(old_id)]
        assert wrapped.key_replaced_at is not None

    def test_revokes_factors_and_time_lock_and_ends_sessions(self, client, user, wrapped, exposed):
        factor = RecoveryWrappedDEK.objects.create(
            user=user, factor_type='recovery_key', dek_id=wrapped.dek_id, blob=OLD_BLOB)
        half = TimeLockedRecovery.objects.create(user=user, server_half=b'x', is_active=True)
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        factor.refresh_from_db()
        half.refresh_from_db()
        assert factor.status == RecoveryWrappedDEK.Status.REVOKED
        assert half.is_active is False
        assert LoginVerifierState.objects.get(user=user).sessions_revoked_at is not None

    def test_enrollment_that_a_replacement_overtakes_is_refused(self, client, user, wrapped):
        # The replacement commits between enrollment's first check and its write.
        old_id = wrapped.dek_id

        def replaced_meanwhile(blob):
            VaultWrappedDEK.objects.filter(user=user).update(dek_id=uuid.uuid4())
            return True

        with patch('auth_module.recovery_factor_view._valid_envelope', replaced_meanwhile):
            r = client.post('/api/auth/vault/recovery-factors/', {
                'dek_id': str(old_id), 'factor_type': 'recovery_key',
                'blob': OLD_BLOB, 'auth_hash': 'a' * 64,
            }, format='json')
        assert r.status_code == 409
        assert not RecoveryWrappedDEK.objects.filter(user=user).exists()

    def test_a_later_read_returns_the_chain(self, client, wrapped, exposed):
        old_id = wrapped.dek_id
        client.post(REPLACE_URL, body(wrapped), format='json')
        cache.clear()
        assert client.get(WRAPPED_URL, {'retired_keys': 1}).json()['retired_keys'] == [retired(old_id)]

    def test_a_browser_that_cannot_read_retired_keys_gets_no_key(self, client, wrapped, exposed):
        assert client.get(WRAPPED_URL).json()['enrolled'] is True  # nothing replaced yet
        client.post(REPLACE_URL, body(wrapped), format='json')
        cache.clear()
        r = client.get(WRAPPED_URL)
        assert r.status_code == 409
        # Not "not enrolled" either: that browser would then enroll a key of its own.
        assert set(r.json()) == {'error'}

    def test_refused_without_an_open_exposure_warning(self, client, user, wrapped):
        # Before support's unlock, whoever completed the recovery may hold the
        # master password, and this would cut the owner's factors off for good.
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 403
        wrapped.refresh_from_db()
        assert wrapped.blob == OLD_BLOB

    def test_refused_after_the_warning_is_acknowledged(self, client, user, wrapped, exposed):
        acknowledge_exposure(user)
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 403

    def test_a_notice_delivered_again_does_not_reopen_it(self, client, user, wrapped, exposed):
        # A worker that wrote the notice and died before acknowledging its job
        # writes it again: the unlock it reports is still the same one.
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        acknowledge_exposure(user)
        create_notice(user, 'account_unlocked', send_email=False)
        wrapped.refresh_from_db()
        cache.clear()
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 403

    def test_the_unlock_opens_it_even_if_its_notice_never_comes(self, client, user, wrapped):
        from auth_module.recovery_notice import unacknowledged_exposure
        RecoveryAuditLog.objects.create(user=user, event_type='account_unlocked', event_data={})
        assert unacknowledged_exposure(user) is not None
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        acknowledge_exposure(user)  # with no notice to mark, it records one
        assert unacknowledged_exposure(user) is None

    def test_ends_django_sessions(self, client, user, wrapped, exposed):
        # A passkey sign-in keeps a server-side session; the replacement leaves
        # the password, and so that session's auth hash, unchanged.
        from django.contrib.sessions.models import Session
        other = User.objects.create_user(username='bob', password='x')
        mine, theirs = APIClient(), APIClient()
        mine.force_login(user)
        theirs.force_login(other)
        assert Session.objects.count() == 2
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        assert [s.get_decoded()['_auth_user_id'] for s in Session.objects.all()] == [str(other.pk)]

    def test_an_acknowledgement_covers_only_the_unlock_it_saw(self, client, user, wrapped, exposed):
        from auth_module.recovery_notice import unacknowledged_exposure
        shown = client.get('/api/auth/recovery-notices/').json()['vault_exposed_since']
        later = RecoveryAuditLog.objects.create(
            user=user, event_type='account_unlocked', event_data={})
        ack = '/api/auth/recovery-notices/acknowledge-exposure/'
        r = client.post(ack, {'exposed_since': shown, 'login_verifier': VERIFIER}, format='json')
        assert r.status_code == 409
        assert unacknowledged_exposure(user) == later.timestamp
        current = r.json()['vault_exposed_since']
        assert client.post(ack, {'exposed_since': current, 'login_verifier': VERIFIER},
                           format='json').status_code == 200
        assert unacknowledged_exposure(user) is None

    @pytest.mark.parametrize('bad', ['soon', '2026-02-30T00:00:00Z'])
    def test_an_acknowledgement_with_a_bad_timestamp_is_refused(self, client, user, exposed, bad):
        ack = '/api/auth/recovery-notices/acknowledge-exposure/'
        assert client.post(ack, {'exposed_since': bad}, format='json').status_code == 400

    def test_a_stolen_session_alone_cannot_close_the_chance_to_replace(self, client, user, wrapped, exposed):
        from auth_module.recovery_notice import unacknowledged_exposure
        ack = '/api/auth/recovery-notices/acknowledge-exposure/'
        wrong = base64.b64encode(b'w' * 32).decode()
        seen = shown(user)
        assert client.post(ack, {'login_verifier': VERIFIER}, format='json').status_code == 400
        assert client.post(ack, {'exposed_since': seen}, format='json').status_code == 403
        assert client.post(ack, {'exposed_since': seen, 'login_verifier': wrong},
                           format='json').status_code == 403
        assert unacknowledged_exposure(user) is not None
        assert client.post(ack, {'exposed_since': seen, 'login_verifier': VERIFIER},
                           format='json').status_code == 200
        assert unacknowledged_exposure(user) is None

    def test_after_the_replacement_closing_the_warning_needs_no_password(self, client, user, wrapped, exposed):
        from auth_module.recovery_notice import unacknowledged_exposure
        seen = shown(user)
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        r = client.post('/api/auth/recovery-notices/acknowledge-exposure/',
                        {'exposed_since': seen}, format='json')
        assert r.status_code == 200
        assert unacknowledged_exposure(user) is None

    def test_needs_the_warning_it_answers(self, client, wrapped, exposed):
        r = client.post(REPLACE_URL, body(wrapped, exposed_since=None), format='json')
        assert r.status_code == 400

    def test_cannot_act_on_a_later_unlock(self, client, user, wrapped, exposed):
        # Sent for one warning, arriving after support unlocked the account again.
        seen = shown(user)
        RecoveryAuditLog.objects.create(user=user, event_type='account_unlocked', event_data={})
        r = client.post(REPLACE_URL, body(wrapped, exposed_since=seen), format='json')
        assert r.status_code == 409
        wrapped.refresh_from_db()
        assert wrapped.blob == OLD_BLOB

    def test_a_recovery_after_the_unlock_does_not_inherit_it(self, client, user, wrapped, exposed):
        # Whoever recovered with a factor since holds the password now: replacing
        # the key would let them remove the owner's remaining factors.
        RecoveryAuditLog.objects.create(user=user, event_type='setup_updated', event_data={
            'subsystem': 'wrapped_dek', 'action': 'recovery_rotation'})
        r = client.post(REPLACE_URL, body(wrapped), format='json')
        assert r.status_code == 403
        wrapped.refresh_from_db()
        assert wrapped.blob == OLD_BLOB

    def test_refused_twice_for_one_exposure(self, client, wrapped, exposed):
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        wrapped.refresh_from_db()
        cache.clear()
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 409

    def test_a_stolen_session_alone_cannot_do_it(self, client, wrapped, exposed):
        wrong = base64.b64encode(b'w' * 32).decode()
        r = client.post(REPLACE_URL, body(wrapped, login_verifier=wrong), format='json')
        assert r.status_code == 403
        wrapped.refresh_from_db()
        assert wrapped.blob == OLD_BLOB

    @pytest.mark.parametrize('change', ['password', 'lock'])
    def test_refused_if_the_account_changed_after_sign_in(self, user, wrapped, exposed, change):
        # request.user was read before a recovery or a lock committed.
        stale = User.objects.get(pk=user.pk)
        if change == 'password':
            user.set_password(base64.b64encode(b'n' * 32).decode())
        else:
            user.is_active = False
        user.save()
        c = APIClient()
        c.force_authenticate(user=stale)
        assert c.post(REPLACE_URL, body(wrapped), format='json').status_code == 403
        wrapped.refresh_from_db()
        assert wrapped.blob == OLD_BLOB

    def test_a_release_from_before_replacement_gets_no_usable_envelope(self, client, wrapped, exposed):
        # That release returns the stored blob as it is, and browsers open 'wdek-1' only.
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        served = client.get(WRAPPED_URL, {'retired_keys': 1}).json()
        assert served['blob'] == NEW_BLOB
        changed = {**NEW_BLOB, 'salt': 'newer'}  # a master-password change keeps it so
        r = client.put(WRAPPED_URL, {'blob': changed, 'dek_id': served['dek_id'],
                                     'login_verifier': VERIFIER}, format='json')
        assert r.status_code == 200
        wrapped.refresh_from_db()
        assert wrapped.blob == {**changed, 'v': 'wdek-2'}
        assert client.get(WRAPPED_URL, {'retired_keys': 1}).json()['blob'] == changed

    def test_a_vault_never_replaced_is_stored_as_sent(self, client, wrapped):
        changed = {**OLD_BLOB, 'salt': 'newer'}
        r = client.put(WRAPPED_URL, {'blob': changed, 'dek_id': str(wrapped.dek_id),
                                     'login_verifier': VERIFIER}, format='json')
        assert r.status_code == 200
        wrapped.refresh_from_db()
        assert wrapped.blob == changed

    def test_ends_a_session_issued_in_the_same_second(self, client, user, wrapped, exposed):
        now = timezone.now().replace(microsecond=900000)
        token = AccessToken.for_user(user)
        token['iat'] = int(now.timestamp())
        with patch('auth_module.login_verifier.timezone.now', return_value=now):
            assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        assert access_token_revoked(user, token)
        token['iat'] += 1
        assert not access_token_revoked(user, token)

    def test_a_later_revocation_in_that_second_keeps_its_cutoff(self, client, user, wrapped, exposed):
        now = timezone.now().replace(microsecond=100000)
        token = AccessToken.for_user(user)
        token['iat'] = int(now.timestamp())
        with patch('auth_module.login_verifier.timezone.now', return_value=now):
            assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        with patch('auth_module.login_verifier.timezone.now',
                   return_value=now.replace(microsecond=900000)):
            revoke_sessions(user)  # a password reset later in the same second
        assert access_token_revoked(user, token)

    def test_a_sign_in_in_that_second_waits_for_a_usable_token(self, client, user, wrapped, exposed):
        assert client.post(REPLACE_URL, body(wrapped), format='json').status_code == 200
        access = RefreshToken.for_user(user).access_token
        assert not access_token_revoked(user, access)

    def test_needs_the_current_dek_id(self, client, wrapped, exposed):
        r = client.post(REPLACE_URL, body(wrapped, dek_id=str(uuid.uuid4())), format='json')
        assert r.status_code == 409

    @pytest.mark.parametrize('bad', [
        None, {}, {'v': 'rdek-1'}, {'v': 'x', 'dek_id': 'x', 'iv': 'a', 'wrapped': 'b'},
    ])
    def test_rejects_a_malformed_retired_key(self, client, wrapped, exposed, bad):
        # Losing the old key here would leave its rows unreadable.
        r = client.post(REPLACE_URL, body(wrapped, retired_key=bad), format='json')
        assert r.status_code == 400
        wrapped.refresh_from_db()
        assert wrapped.retired_keys == []

    def test_rejects_a_retired_key_for_another_id(self, client, wrapped, exposed):
        r = client.post(REPLACE_URL, body(wrapped, retired_key=retired(uuid.uuid4())), format='json')
        assert r.status_code == 400

    def test_requires_authentication(self, wrapped):
        assert APIClient().post(REPLACE_URL, {}, format='json').status_code in (401, 403)

    def test_the_notices_report_the_replacement(self, client, wrapped, exposed):
        client.post(REPLACE_URL, body(wrapped), format='json')
        data = client.get('/api/auth/recovery-notices/').json()
        assert data['vault_key_replaced_at'] is not None
        assert data['username'] == 'alice'


@pytest.mark.django_db
def test_a_key_written_by_the_previous_release_has_no_history(user):
    # That release's model does not know the column, so the schema fills it.
    from django.db import connection
    now = timezone.now()
    with connection.cursor() as cursor:
        cursor.execute(
            'INSERT INTO vault_wrapped_dek (user_id, blob, dek_id, created_at, updated_at) '
            'VALUES (%s, %s, %s, %s, %s)',
            [user.pk, json.dumps(OLD_BLOB), uuid.uuid4().hex, now, now])
    assert VaultWrappedDEK.objects.get(user=user).retired_keys == []


class TestStaleItems:
    @pytest.fixture
    def wrapped(self, user):
        return VaultWrappedDEK.objects.create(
            user=user, blob={**NEW_BLOB, 'v': 'wdek-2'}, retired_keys=[retired(RETIRED_ID)])

    def item(self, user, encrypted_data, **fields):
        return EncryptedVaultItem.objects.create(
            user=user, item_type='password', encrypted_data=encrypted_data, **fields)

    def test_lists_only_rows_under_another_v3_key(self, client, user, wrapped):
        stale = self.item(user, envelope(RETIRED_ID))
        trashed = self.item(user, envelope(RETIRED_ID), deleted=True)
        self.item(user, envelope(wrapped.dek_id))
        self.item(user, json.dumps({'v': 'svc-gcm-1', 'iv': 'a', 'ct': 'b', 'salt': 'c'}))
        items = client.get(STALE_URL).json()['items']
        assert {i['id'] for i in items} == {str(stale.id), str(trashed.id)}

    def test_does_not_list_another_users_rows(self, client, wrapped, db):
        other = User.objects.create_user(username='bob', password='x')
        self.item(other, envelope(RETIRED_ID))
        assert client.get(STALE_URL).json()['items'] == []

    def test_pages_past_rows_the_browser_cannot_read(self, client, user, wrapped):
        for _ in range(51):
            self.item(user, envelope(RETIRED_ID))
        first = client.get(STALE_URL).json()
        assert len(first['items']) == 50 and first['next']
        second = client.get(STALE_URL, {'after': first['next']}).json()
        assert len(second['items']) == 1 and second['next'] is None

    def test_rewrites_a_row_and_keeps_its_timestamp(self, client, user, wrapped):
        row = self.item(user, envelope(RETIRED_ID))
        listed = client.get(STALE_URL).json()['items'][0]
        new = envelope(wrapped.dek_id)
        r = client.post(STALE_URL, {'items': [{**listed, 'encrypted_data': new}]}, format='json')
        assert r.json() == {'rewritten': 1}
        before = row.updated_at
        row.refresh_from_db()
        assert row.encrypted_data == new
        assert row.updated_at == before

    def test_leaves_a_row_already_under_the_current_key(self, client, user, wrapped):
        # That is an ordinary edit, for the vault API and its sync to see.
        row = self.item(user, envelope(wrapped.dek_id))
        r = client.post(STALE_URL, {'items': [{
            'id': str(row.id), 'updated_at': row.updated_at.isoformat(),
            'encrypted_data': envelope(wrapped.dek_id).replace('Y3Q=', 'bmV3'),
        }]}, format='json')
        assert r.json() == {'rewritten': 0}
        row.refresh_from_db()
        assert row.encrypted_data == envelope(wrapped.dek_id)

    def test_skips_a_row_nested_too_deep_to_parse(self, client, user, wrapped):
        self.item(user, '{"v":"svc-gcm-2","x":' + '[' * 100000 + ']' * 100000 + '}')
        stale = self.item(user, envelope(RETIRED_ID))
        r = client.get(STALE_URL)
        assert r.status_code == 200
        assert [i['id'] for i in r.json()['items']] == [str(stale.id)]

    def test_lists_a_stale_row_whatever_its_spacing(self, client, user, wrapped):
        spaced = json.dumps({'v': 'svc-gcm-2', 'iv': 'aXY=', 'ct': 'Y3Q=',
                             'dek_id': RETIRED_ID})
        row = self.item(user, spaced)
        assert [i['id'] for i in client.get(STALE_URL).json()['items']] == [str(row.id)]

    def test_lists_a_stale_row_whose_version_is_json_escaped(self, client, user, wrapped):
        escaped = envelope(RETIRED_ID).replace('svc-gcm-2', '\\u0073vc-gcm-2')
        assert 'svc-gcm-2' not in escaped and json.loads(escaped)['v'] == 'svc-gcm-2'
        row = self.item(user, escaped)
        self.item(user, 'not an envelope \\u0073')
        assert [i['id'] for i in client.get(STALE_URL).json()['items']] == [str(row.id)]

    def test_lists_a_stale_row_that_mentions_the_current_key_elsewhere(self, client, user, wrapped):
        current = str(wrapped.dek_id)
        sealed = {'v': 'svc-gcm-2', 'iv': 'aXY=', 'ct': 'Y3Q='}
        rows = [self.item(user, json.dumps(e, separators=(',', ':'))) for e in (
            {**sealed, 'dek_id': RETIRED_ID, 'x': {'dek_id': current}},
            {**sealed, 'x': {'dek_id': current}, 'dek_id': RETIRED_ID},
            {**sealed, 'dek_id': RETIRED_ID, 'x': f'"dek_id":"{current}"'},
        )]
        self.item(user, envelope(current))
        listed = client.get(STALE_URL).json()['items']
        assert {i['id'] for i in listed} == {str(row.id) for row in rows}

    def test_moves_a_row_that_names_no_key(self, client, user, wrapped):
        row = self.item(user, json.dumps({'v': 'svc-gcm-2', 'iv': 'aXY=', 'ct': 'Y3Q='}))
        listed = client.get(STALE_URL).json()['items']
        assert [i['id'] for i in listed] == [str(row.id)]
        r = client.post(STALE_URL, {'items': [
            {**listed[0], 'encrypted_data': envelope(wrapped.dek_id)}]}, format='json')
        assert r.json() == {'rewritten': 1}

    @pytest.mark.parametrize('stored', [
        json.dumps({'v': 'svc-gcm-2', 'iv': 'aXY=', 'ct': 'Y3Q='}), envelope(RETIRED_ID)])
    def test_leaves_every_row_before_any_replacement(self, client, user, wrapped, stored):
        # A row that names no key is under the current one then: an ordinary edit.
        VaultWrappedDEK.objects.filter(user=user).update(retired_keys=[])
        row = self.item(user, stored)
        assert client.get(STALE_URL).json()['items'] == []
        r = client.post(STALE_URL, {'items': [{
            'id': str(row.id), 'updated_at': row.updated_at.isoformat(),
            'encrypted_data': envelope(wrapped.dek_id)}]}, format='json')
        assert r.json() == {'rewritten': 0}

    def test_leaves_a_row_under_a_key_it_does_not_know(self, client, user, wrapped):
        row = self.item(user, envelope(uuid.uuid4()))
        assert client.get(STALE_URL).json()['items'] == []
        r = client.post(STALE_URL, {'items': [{
            'id': str(row.id), 'updated_at': row.updated_at.isoformat(),
            'encrypted_data': envelope(wrapped.dek_id)}]}, format='json')
        assert r.json() == {'rewritten': 0}

    def test_reads_the_key_id_as_the_browser_does_not_by_its_spacing(self, client, user, wrapped):
        spaced = json.dumps({'v': 'svc-gcm-2', 'iv': 'aXY=', 'ct': 'Y3Q=',
                             'dek_id': str(wrapped.dek_id)}, separators=(', ', ':'))
        row = self.item(user, spaced)
        assert client.get(STALE_URL).json()['items'] == []
        r = client.post(STALE_URL, {'items': [{
            'id': str(row.id), 'updated_at': row.updated_at.isoformat(),
            'encrypted_data': envelope(wrapped.dek_id),
        }]}, format='json')
        assert r.json() == {'rewritten': 0}
        row.refresh_from_db()
        assert row.encrypted_data == spaced

    def test_leaves_a_row_edited_since_it_was_read(self, client, user, wrapped):
        row = self.item(user, envelope(RETIRED_ID))
        listed = client.get(STALE_URL).json()['items'][0]
        # Still under an older key, so only the match on what was read protects it.
        row.encrypted_data = envelope(RETIRED_ID).replace('Y3Q=', 'bmV3')
        row.save()
        edited = row.encrypted_data
        r = client.post(STALE_URL, {'items': [{**listed, 'encrypted_data': envelope(wrapped.dek_id)}]},
                        format='json')
        assert r.json() == {'rewritten': 0}
        row.refresh_from_db()
        assert row.encrypted_data == edited

    def test_refuses_to_seal_a_row_under_an_old_key(self, client, user, wrapped):
        self.item(user, envelope(RETIRED_ID))
        listed = client.get(STALE_URL).json()['items'][0]
        r = client.post(STALE_URL, {'items': [{**listed, 'encrypted_data': envelope(RETIRED_ID)}]},
                        format='json')
        assert r.status_code == 400

    def test_refuses_rows_sealed_under_a_key_replaced_meanwhile(self, client, user, wrapped):
        row = self.item(user, envelope(RETIRED_ID))
        listed = client.get(STALE_URL).json()['items'][0]
        sealed = envelope(wrapped.dek_id)

        def replaced_meanwhile(encrypted_data):
            VaultWrappedDEK.objects.filter(user=user).update(dek_id=uuid.uuid4())
            return json.loads(encrypted_data)

        with patch('auth_module.wrapped_dek_view._item_envelope', replaced_meanwhile):
            r = client.post(STALE_URL, {'items': [{**listed, 'encrypted_data': sealed}]}, format='json')
        assert r.status_code == 400
        row.refresh_from_db()
        assert row.encrypted_data != sealed

    def test_cannot_write_another_users_row(self, client, wrapped, db):
        other = User.objects.create_user(username='bob', password='x')
        row = self.item(other, envelope(RETIRED_ID))
        original = row.encrypted_data
        r = client.post(STALE_URL, {'items': [{
            'id': str(row.id), 'updated_at': row.updated_at.isoformat(),
            'encrypted_data': envelope(wrapped.dek_id),
        }]}, format='json')
        assert r.json() == {'rewritten': 0}
        row.refresh_from_db()
        assert row.encrypted_data == original

    def test_rejects_too_many_rows_at_once(self, client, wrapped):
        r = client.post(STALE_URL, {'items': [{}] * 51}, format='json')
        assert r.status_code == 400


@pytest.mark.django_db
def test_the_migration_is_not_reversed_after_a_replacement(user, wrapped):
    from importlib import import_module
    from django.apps import apps
    guard = import_module('auth_module.migrations.0027_vault_key_replacement').refuse_after_a_replacement
    guard(apps, None)  # nothing replaced yet: reversible
    VaultWrappedDEK.objects.filter(pk=wrapped.pk).update(key_replaced_at=timezone.now())
    with pytest.raises(RuntimeError, match='cannot be reversed'):
        guard(apps, None)


@pytest.mark.django_db
def test_an_older_release_cannot_store_a_replaced_key_without_its_label(user, wrapped):
    # What its password change and recovery do: they save the browser's envelope as it is.
    VaultWrappedDEK.objects.filter(pk=wrapped.pk).update(blob=NEW_BLOB)  # never replaced: fine
    VaultWrappedDEK.objects.filter(pk=wrapped.pk).update(
        blob={**NEW_BLOB, 'v': 'wdek-2'}, retired_keys=[retired(RETIRED_ID)])
    with pytest.raises(IntegrityError), transaction.atomic():
        VaultWrappedDEK.objects.filter(pk=wrapped.pk).update(blob=OLD_BLOB)
    wrapped.refresh_from_db()
    assert wrapped.blob == {**NEW_BLOB, 'v': 'wdek-2'}


@pytest.mark.django_db
@pytest.mark.parametrize('replaced', [False, True])
@pytest.mark.parametrize('kind', ['recovery_key', 'time_locked', 'social_mesh'])
def test_a_factor_of_a_replaced_key_does_not_store_the_plain_proof(client, user, kind, replaced):
    # An older release compares the stored value with the proof itself, so it then refuses.
    proof = 'a' * 64
    row = VaultWrappedDEK.objects.create(
        user=user, blob={**OLD_BLOB, 'v': 'wdek-2' if replaced else 'wdek-1'},
        retired_keys=[retired(RETIRED_ID)] if replaced else [])
    common = {'dek_id': str(row.dek_id), 'blob': OLD_BLOB, 'auth_hash': proof}
    if kind == 'recovery_key':
        r = client.post('/api/auth/vault/recovery-factors/',
                        {**common, 'factor_type': kind}, format='json')
    elif kind == 'time_locked':
        r = client.post('/api/auth/vault/time-locked/enroll-bundle/',
                        {**common, 'server_half': 'aGFsZg=='}, format='json')
    else:
        guardians = [{
            'email': f'g{i}@example.com', 'requires_video': False, 'share_index': i,
            'public_key': fx.hybrid_public_key(), 'sealed_share': fx.sealed_share(),
            'share_proof_hash': fx.share_proof()[1],
        } for i in (1, 2, 3)]
        r = client.post(reverse('quantum-recovery-setup'), {
            'threshold_shards': 2, 'guardians': guardians, 'secret_check': fx.seed_check(),
            'recovery_factor': {**fx.recovery_factor(user), 'auth_hash': proof}}, format='json')
    assert r.status_code in (200, 201), r.content
    stored = RecoveryWrappedDEK.objects.get(user=user, status='active').auth_hash
    assert stored == (replaced_key_proof(proof) if replaced else proof)


@pytest.mark.django_db(transaction=True)
def test_a_stale_acknowledgement_reads_the_new_warning_from_the_primary(client):
    # shared.db_router sends reads outside a transaction to a replica that may lag.
    from django.db import connection
    seen = []
    with patch('auth_module.recovery_notice_views.acknowledge_exposure', return_value='stale'), \
            patch('auth_module.recovery_notice_views.unacknowledged_exposure',
                  side_effect=lambda user: seen.append(connection.in_atomic_block)):
        r = client.post('/api/auth/recovery-notices/acknowledge-exposure/',
                        {'exposed_since': timezone.now().isoformat()}, format='json')
    assert r.status_code == 409
    assert seen == [True]
