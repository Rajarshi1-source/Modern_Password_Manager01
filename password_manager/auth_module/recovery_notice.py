"""
Notices of recovery and reset activity, with a cancel window.

Every recovery or reset path, when it starts and when it completes, records a
``RecoveryNotice`` (shown in the app under ``GET /api/auth/recovery-notices/``)
and emails the account a "this wasn't me" link valid for ``CANCEL_WINDOW``
(OWASP Forgot Password Cheat Sheet: notify the user; NIST SP 800-63B 6.1.2.4:
notify on authenticator changes). Following the link
(``POST /api/auth/recovery-notices/cancel/``):

* for a recovery that has started: voids it. Outstanding reset links stop
  working and pending guardian, social and passkey recovery attempts for the
  account are cancelled. Time-locked recovery has its own canary.
* for a recovery or reset that completed: ends every session and locks the
  account (``is_active = False``). Whoever completed it can no longer sign
  in; the owner restores access through support
  (``manage.py unlock_recovery_locked_account``), which also removes the
  credentials whoever completed it set or used. In a zero-knowledge vault the
  server cannot give the vault back: the owner opens it again with a recovery
  factor of their own.

Only SHA-256 of the link's token is stored. The token is an HMAC of the notice's id
under ``SECRET_KEY``, so an email sent again carries the same link.

``notify`` writes a ``PendingRecoveryNotice`` in the transaction of the change
it reports; a task delivers it after the commit, and a periodic one
(``drain_pending_recovery_notices``) delivers what the first did not. Endpoints
that anyone can call to start a recovery (password reset, passkey and guardian
initiate) write no row: they change nothing on the account, and a row for real
accounts only would show in their timing. They enqueue the same task for every
request instead, so neither their response nor its timing depends on whether
the account exists.
"""

import hashlib
import ipaddress
import logging
import secrets
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db import connections, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

logger = logging.getLogger(__name__)

CANCEL_WINDOW = timedelta(hours=72)

# A notice can be recorded after the recovery it reports, so factors enrolled this
# long before it count as enrolled after it. That holds for one that says when the
# recovery was, too: servers' clocks differ, and the owner can enroll a factor again.
NOTICE_LAG = timedelta(hours=1)

# How long one worker has to deliver a pending notice before another may take
# it. Longer than the hard time limit of a task (password_manager/celery.py).
DELIVERY_LEASE = timedelta(minutes=15)

# Created without threads; it starts them on first use, in the serving process.
_fallback_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='recovery-notice')

STARTED_EVENTS = {
    'reset_requested', 'passkey_recovery_started',
    'guardian_recovery_started', 'social_recovery_started',
}
COMPLETED_EVENTS = {
    'reset_completed', 'recovery_completed', 'passkey_recovery_completed',
    'guardian_recovery_completed', 'social_recovery_completed',
    'account_unlocked', 'vault_key_replaced',
}
# Completions that hand out shares of a secret. They use no factor themselves,
# but whoever holds the shares can rebuild the seed of a social_mesh factor.
SHARES_RELEASED_EVENTS = {'guardian_recovery_completed', 'social_recovery_completed'}

_DESCRIPTIONS = {
    'reset_requested': 'A password reset was requested',
    'reset_completed': 'Your sign-in password was reset',
    'recovery_completed': 'Your vault was recovered and its master password changed',
    'passkey_recovery_started': 'Passkey recovery was started',
    'passkey_recovery_completed': 'Your passkey was replaced through recovery',
    'guardian_recovery_started': 'Guardian recovery was started',
    'guardian_recovery_completed': 'Your guardians released your recovery shares',
    'social_recovery_started': 'Social recovery was started',
    'social_recovery_completed': 'Your vouchers released your recovery shares',
    'account_unlocked': 'Support unlocked your account; set a new password with "Forgot password"',
    'vault_key_replaced': 'Your vault key was replaced and your recovery factors were removed',
}


def _token_hash(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def _cancel_token(notice_id):
    return salted_hmac('auth_module.recovery_notice', str(notice_id), algorithm='sha256').hexdigest()


def _cancel_effect(event):
    if event == 'vault_key_replaced':
        return ('it ends every session and locks the account until you restore '
                'access through support. Support cannot undo the replacement: '
                'the vault then opens only with the master password it was '
                'replaced with')
    if event in COMPLETED_EVENTS:
        return ('it ends every session and locks the account until you '
                'restore access through support')
    return 'it stops the recovery in progress'


def _cancel_link(token):
    return f"{settings.FRONTEND_URL.rstrip('/')}/recovery/cancel?notice={token}"


def _superseded(user, occurred_at):
    """True if support has unlocked the account since ``occurred_at``."""
    from .quantum_recovery_models import RecoveryAuditLog

    return occurred_at is not None and RecoveryAuditLog.objects.filter(
        user=user, event_type='account_unlocked', timestamp__gt=occurred_at).exists()


def create_notice(user, event, ip_address=None, user_agent='', send_email=True,
                  recovery_factor_id=None, occurred_at=None):
    """Record the notice and email the cancel link. Returns the notice, with
    the link on ``notice.cancel_link`` (not stored) for a caller that puts it
    in an email of its own (``send_email=False``).

    ``occurred_at`` is when the event happened, for a notice written later. If
    support has unlocked the account since, the link is spent from the start:
    the unlock ended every older link, and this one is older too."""
    from .models import RecoveryNotice

    notice_id = uuid.uuid4()
    token = _cancel_token(notice_id)
    # Under the account lock support's unlock takes before it ends the older
    # links: an unlock either committed first (and is seen here) or comes after
    # and ends this link too. Released before the email is sent.
    with transaction.atomic():
        if occurred_at is not None:
            from .login_verifier import lock_sessions
            lock_sessions(user.pk)
        now = timezone.now()
        superseded = _superseded(user, occurred_at)
        notice = RecoveryNotice.objects.create(
            id=notice_id, user=user, event=event, created_at=now, occurred_at=occurred_at,
            cancel_until=now if superseded else now + CANCEL_WINDOW,
            cancel_token_hash=_token_hash(token), ip_address=ip_address or None,
            user_agent=(user_agent or '')[:512], recovery_factor_id=recovery_factor_id,
        )
    notice.cancel_link = _cancel_link(token)
    if send_email:
        _email_notice(notice, superseded)
    return notice


def _email_notice(notice, superseded):
    """Email ``notice`` with ``notice.cancel_link``. True if it was sent."""
    user, event, ip_address = notice.user, notice.event, notice.ip_address
    left = (notice.cancel_until - timezone.now()).total_seconds()
    minutes = int(left // 60)
    # The minute allows for the time since the link was made.
    hours = int((left + 60) // 3600)
    within = f'{hours} hours' if hours > 1 else f"{minutes} minute{'' if minutes == 1 else 's'}"
    when = notice.occurred_at or notice.created_at
    body = (
        f"{_DESCRIPTIONS[event]} on your account at {when:%Y-%m-%d %H:%M} UTC"
        f"{f' from {ip_address}' if ip_address else ''}.\n\n"
    )
    if superseded:
        body = (
            f"{_DESCRIPTIONS[event]} on your account before support restored it.\n\n"
            "If this was NOT you, contact support."
        )
    elif minutes < 1:
        body += "If this was NOT you, contact support."
    else:
        body += (
            "If this was you, you need do nothing.\n\n"
            f"If this was NOT you, open this link within {within}: {notice.cancel_link}\n"
            f"Following it, {_cancel_effect(event)}."
        )
    if event == 'account_unlocked':
        body += ('\n\nWhoever caused the lock may have read your vault. After you sign in, '
                 'enroll a new recovery factor and change the passwords stored in it.')
    sent = 0
    if user.email:
        sent = send_mail(f'Security notice: {_DESCRIPTIONS[event]}', body, None,
                         [user.email], fail_silently=True)
    if sent:
        # Now the link sent is the notice's, if it was not (see _claim). The first one
        # sent stays: a send that outlived its lease may finish after another worker's.
        # An email without the link, in the last minute, replaces none.
        replaced = {'cancel_token_hash': notice.cancel_token_hash} if notice.cancel_link in body else {}
        type(notice).objects.filter(pk=notice.pk, email_sent=False).update(email_sent=True, **replaced)
        notice.email_sent = True
    else:
        logger.warning('Recovery notice %s not delivered by email', notice.id)
    return bool(sent)


def _storable_ip(value):
    """``value`` if the database takes it as an address, else None: the row is
    written with the account change, which a bad address must not undo."""
    try:
        return None if '%' in value else str(ipaddress.ip_address(value))
    except (TypeError, ValueError):
        return None


def notify(user, event, request=None, recovery_factor_id=None):
    """Record in the current transaction that ``user`` is owed a notice, and
    deliver it once that commits. Call it inside the transaction of the change
    it reports, so that neither exists without the other."""
    from .models import PendingRecoveryNotice
    from .tasks import deliver_recovery_notice

    if event not in _DESCRIPTIONS:
        raise ValueError(f'unknown recovery event {event!r}')
    ip = None
    ua = ''
    if request is not None:
        from shared.client_ip import get_client_ip
        ip = _storable_ip(get_client_ip(request))
        ua = request.META.get('HTTP_USER_AGENT', '').replace('\x00', '')[:512]
    pending = PendingRecoveryNotice.objects.create(
        user=user, event=event, ip_address=ip, user_agent=ua,
        recovery_factor_id=recovery_factor_id)
    # A task of its own, not send_recovery_notice: during a rollout a worker from
    # before it drops the job, and the row stays for a worker that knows it. That
    # worker would run send_recovery_notice but leave the row to be sent again.
    transaction.on_commit(lambda: dispatch(deliver_recovery_notice, str(pending.pk)))


def _retry_delay(attempts):
    return timedelta(minutes=min(2 ** min(attempts - 1, 6), 60))


def deliver_pending_notice(pending_id):
    """Write and email the notice of one outbox row. Returns the notice, or None
    if there is nothing to do now: delivered, not due, or another worker has it.

    The notice is written in the commit that takes the row, so a row gives one
    notice however often this runs. The email goes out after that commit and is
    sent at least once: if the worker dies around it, or the mail server is down,
    a later attempt sends the same notice with the same link, for as long as it is
    open: the owner may have the first email after all, and its link must work even
    if no later one arrives. Writing the notice is retried until it works."""
    from .models import PendingRecoveryNotice

    try:
        with transaction.atomic():
            pending = PendingRecoveryNotice.objects.select_for_update(
                skip_locked=True, of=('self',),
            ).select_related('user').filter(
                pk=pending_id, next_attempt_at__lte=timezone.now()).first()
            if pending is None:
                return None
            notice = _claim(pending)
            if notice is None:
                return None
            # In the transaction, so it is read from the primary (shared.db_router).
            superseded = _superseded(notice.user, notice.occurred_at)
    except Exception:
        # Rolled back, the claim too: wait before the next try, unless another
        # worker has taken the row since.
        with transaction.atomic():
            row = PendingRecoveryNotice.objects.select_for_update().filter(
                pk=pending_id, next_attempt_at__lte=timezone.now()).first()
            if row is not None:
                row.attempts += 1
                row.next_attempt_at = timezone.now() + _retry_delay(row.attempts)
                row.save(update_fields=['attempts', 'next_attempt_at'])
        raise
    # Only while this worker's lease is the current one.
    mine = PendingRecoveryNotice.objects.filter(pk=pending.pk, attempts=pending.attempts)
    sent, error = False, None
    try:
        sent = _email_notice(notice, superseded)
    except Exception as exc:
        # An address the mail library refuses, or a task's time limit. Raised below:
        # such a row waits, and is given up on, like one whose email was not sent.
        error = exc
    if sent or not notice.user.email:
        mine.delete()
    # Support's unlock ends the link, not the owner's need to hear of the event.
    elif (notice.created_at + CANCEL_WINDOW if superseded else notice.cancel_until) <= timezone.now():
        logger.error('Recovery notice %s: giving up on its email', notice.id)
        mine.delete()
    else:
        mine.update(next_attempt_at=timezone.now() + _retry_delay(pending.attempts))
    if error is not None:
        raise error
    return notice


def _claim(pending):
    """Take the locked row for this worker and return its notice with a live
    ``cancel_link``, or None if there is nothing left to email."""
    from .login_verifier import lock_sessions
    from .models import RecoveryNotice

    pending.attempts += 1
    pending.next_attempt_at = timezone.now() + DELIVERY_LEASE
    if pending.notice_id is None:
        notice = pending.notice = create_notice(
            pending.user, pending.event, pending.ip_address, pending.user_agent, send_email=False,
            recovery_factor_id=pending.recovery_factor_id, occurred_at=pending.occurred_at)
    else:
        # The account first, then the notice, as in cancel_from_notice.
        lock_sessions(pending.user_id)
        notice = RecoveryNotice.objects.select_for_update(of=('self',)).select_related('user').get(
            pk=pending.notice_id)
        if notice.email_sent or notice.cancelled_at:
            pending.delete()
            return None
        # Its window stays the one it was written with (see _lock_period). So does its
        # token, unless SECRET_KEY was changed since: then this one takes over, but only
        # once it is sent (_email_notice). Until then an earlier email's link works.
        token = _cancel_token(notice.pk)
        notice.cancel_token_hash = _token_hash(token)
        notice.cancel_link = _cancel_link(token)
    pending.save(update_fields=['attempts', 'next_attempt_at', 'notice'])
    return notice


def write_waiting_notices(user):
    """Write, but do not email, the notices of completed recoveries still waiting
    for a worker, so that support's unlock counts them (``_lock_period``) as if they
    had come in time. A worker emails each one afterwards, as superseded. Returns
    False if a worker is writing one right now.

    Call it under the account lock. The rows a worker holds are skipped, not waited
    for: that worker is waiting for the account lock."""
    from .models import PendingRecoveryNotice

    waiting = PendingRecoveryNotice.objects.filter(
        user=user, event__in=COMPLETED_EVENTS, notice=None)
    for pending in waiting.select_for_update(skip_locked=True, of=('self',)).order_by('occurred_at'):
        pending.notice = create_notice(
            user, pending.event, pending.ip_address, pending.user_agent, send_email=False,
            recovery_factor_id=pending.recovery_factor_id, occurred_at=pending.occurred_at)
        pending.save(update_fields=['notice'])
    return not waiting.exists()


def _run_task(task, args, headers):
    try:
        task.apply(args=args, headers=headers)
    except Exception:
        logger.exception('Recovery notice %s failed', task.name)
    finally:
        connections.close_all()


def dispatch(task, *args, headers=None):
    """Queue ``task``; if the broker is down, run it in this process.

    Runs after the recovery or reset has committed, so a failure here must
    not turn a completed recovery into an error response. The fallback stays
    off the request thread: the task sends mail only for some accounts, so
    waiting for it would let an anonymous caller time whether an account
    exists or has a recovery backup. The pool caps its threads and connections
    however long the outage, and a normal shutdown finishes what it holds.

    Returns False if the task could be neither queued nor handed to the pool
    (a shutdown refuses new work), for a caller whose answer promises it runs.
    """
    try:
        if headers:
            task.apply_async(args=args, headers=headers)
        else:
            task.delay(*args)
    except Exception:
        logger.exception('Could not queue %s; running it in-process', task.name)
        try:
            _fallback_pool.submit(_run_task, task, args, headers)
        except Exception:
            logger.exception('Recovery notice %s failed', task.name)
            return False
    return True


def cancelled_since(user_id, when):
    """True if a notice of ``user_id`` was cancelled at or after ``when``.

    Lets a flow that has not stored its attempt yet (passkey recovery hands
    out a token at initiate and creates the row at complete) honour a cancel
    that happened after the token was issued.
    """
    from .models import RecoveryNotice

    return RecoveryNotice.objects.filter(
        user_id=user_id, cancelled_at__isnull=False, cancelled_at__gte=when,
    ).exists()


def _void_started_recovery(user):
    from .models import UserSalt
    from .passkey_primary_recovery_models import PasskeyRecoveryAttempt
    from .quantum_recovery_models import RecoveryAttempt

    # Outstanding reset links are bound to reset_generation.
    salt = UserSalt.objects.select_for_update().filter(user=user).first()
    if salt is not None:
        salt.reset_generation += 1
        salt.save(update_fields=['reset_generation'])
    RecoveryAttempt.objects.filter(
        recovery_setup__user=user,
        status__in=['initiated', 'challenge_phase', 'shard_collection',
                    'guardian_approval', 'final_verification'],
    ).update(status='cancelled', user_cancelled=True,
             failure_reason='Cancelled from a recovery notice')
    PasskeyRecoveryAttempt.objects.filter(
        user=user, status__in=['initiated', 'key_invalid', 'key_verified'],
    ).update(status='failed', failure_reason='Cancelled from a recovery notice')
    try:
        from social_recovery.models import SocialRecoveryRequest
    except ImportError:  # app not installed
        return
    SocialRecoveryRequest.objects.filter(
        circle__user=user, status__in=['pending', 'approved'],
    ).update(status='cancelled', completed_at=timezone.now())


def _lock_period(user):
    """For the account's lock: the factors vault recoveries used while its
    notice was open, with any social_mesh factor whose shares a late notice reports,
    and when the first recovery or reset of that period began.
    (None, None) if a notice's cancel did not lock it."""
    from django.db.models import F, Min, Q

    from .models import RecoveryNotice

    locked = RecoveryNotice.objects.filter(user=user, locked_account=True).order_by('created_at').first()
    if locked is None:
        return None, None
    opened = locked.created_at - CANCEL_WINDOW
    period = RecoveryNotice.objects.filter(
        user=user, event__in=COMPLETED_EVENTS, created_at__gte=opened,
    )
    # Not a notice written after the unlock that superseded it (create_notice spends
    # its link at once): its event is older than its date, and that unlock settled it.
    # A factor it says a recovery used, or shares it says were released, still count below.
    current = period.filter(cancel_until__gt=F('created_at'))

    def reported(event, happened):
        # In the period: first told of, or disputed. A task can run twice, and the second
        # notice alone says nothing new: the owner had the first one's whole window. Not
        # if the first one's email was not sent: then this is the first they heard of it.
        told = RecoveryNotice.objects.filter(
            user=user, event=event, created_at__gte=happened, cancel_until__gt=F('created_at'))
        recent = told.filter(created_at__gte=opened)
        return recent.exists() and (
            not told.filter(created_at__lt=opened, email_sent=True).exists()
            or recent.filter(cancelled_at__isnull=False).exists())

    from .quantum_recovery_models import RecoveryAuditLog
    from .recovery_models_v2 import RecoveryWrappedDEK, VaultWrappedDEK
    unlocked = RecoveryAuditLog.objects.filter(
        user=user, event_type='account_unlocked',
    ).order_by('-timestamp').values_list('timestamp', flat=True).first()
    replaced = VaultWrappedDEK.objects.filter(user=user).values_list(
        'key_replaced_at', flat=True).first()
    unlock_reported = unlocked is not None and reported('account_unlocked', unlocked)
    swap_reported = replaced is not None and reported('vault_key_replaced', replaced)
    # Nor does that second notice begin the period. (The lock's own notice was
    # disputed, so it always stays, and there is a first.)
    if unlocked is not None and not unlock_reported:
        current = current.exclude(event='account_unlocked', created_at__gte=unlocked)
    if replaced is not None and not swap_reported:
        current = current.exclude(event='vault_key_replaced', created_at__gte=replaced)
    since = current.order_by('created_at').values_list('created_at', flat=True).first() - NOTICE_LAG
    # A notice an outage held up says when its event was; a factor enrolled between
    # the two counts as enrolled after the recovery.
    happened = current.aggregate(first=Min('occurred_at'))['first']
    if happened is not None:
        since = min(since, happened - NOTICE_LAG)
    # Support's unlock records its own time too (its audit entry, written with it).
    # If that unlock is in the period, whoever got it may have replaced the key and
    # enrolled a factor long before its notice was written, however late that was.
    if unlock_reported:
        since = min(since, unlocked)
    # A key replacement records its own time: whoever made it may have enrolled a
    # factor before its notice was written (beyond NOTICE_LAG), or with no notice
    # written at all. So the key's row decides, and the notice only adds a swap
    # from before the period that was reported in it.
    if replaced is not None and replaced < since and (replaced >= opened or swap_reported):
        since = replaced
    held = Q(pk__in=period.exclude(recovery_factor=None).values('recovery_factor'))
    # Shares a superseded notice reports went out before an unlock, so they cannot
    # rebuild the seed of a social_mesh factor enrolled after the last one.
    if unlocked is not None and period.filter(
            event__in=SHARES_RELEASED_EVENTS, cancel_until__lte=F('created_at')).exists():
        held |= Q(factor_type=RecoveryWrappedDEK.FactorType.SOCIAL_MESH, created_at__lt=unlocked)
    return RecoveryWrappedDEK.objects.filter(held, user=user).values('pk'), since


def _shares_released_since(user, since):
    """Not from a superseded notice: ``_lock_period`` counts the factor those shares fit."""
    from django.db.models import F

    from .models import RecoveryNotice

    return RecoveryNotice.objects.filter(
        user=user, event__in=SHARES_RELEASED_EVENTS, created_at__gte=since,
        cancel_until__gt=F('created_at'),
    ).exists()


def factors_to_revoke(user):
    """Active recovery factors whoever caused the lock may hold: each one a
    recovery used in the lock's period, each one enrolled since it began, and
    the social_mesh factor if guardians or vouchers released shares in it. The
    server cannot tell which secret those shares rebuild, so it assumes the seed."""
    from django.db.models import Q

    from .recovery_models_v2 import RecoveryWrappedDEK

    active = RecoveryWrappedDEK.objects.filter(user=user, status=RecoveryWrappedDEK.Status.ACTIVE)
    used, since = _lock_period(user)
    if since is None:
        return active.none()
    held = Q(pk__in=used) | Q(created_at__gte=since)
    if _shares_released_since(user, since):
        held |= Q(factor_type=RecoveryWrappedDEK.FactorType.SOCIAL_MESH)
    return active.filter(held)


def factors_to_restore(user):
    """Ids of the owner's factors that were replaced in the lock's period:
    enrolling a factor revokes the active one of its type, so whoever caused the
    lock can remove the owner's way back. Only a status changes; the server still
    never sees a factor's secret.

    Leaves out a factor a recovery used, a type that keeps an active factor, a
    time-locked factor with no server half left to pair it with
    (``_time_locked_half``), and social_mesh factors if shares were released,
    since whoever holds them can rebuild the seed: the owner enrolls those types
    again.
    """
    from .recovery_models_v2 import RecoveryWrappedDEK, VaultWrappedDEK

    used, since = _lock_period(user)
    if since is None:
        return []
    kept_types = set(
        RecoveryWrappedDEK.objects.filter(user=user, status=RecoveryWrappedDEK.Status.ACTIVE)
        .exclude(pk__in=factors_to_revoke(user).values('pk'))
        .values_list('factor_type', flat=True)
    )
    replaced = RecoveryWrappedDEK.objects.filter(
        user=user, status=RecoveryWrappedDEK.Status.REVOKED,
        created_at__lt=since, revoked_at__gte=since,
        dek_id__in=VaultWrappedDEK.objects.filter(user=user).values('dek_id'),
    ).exclude(pk__in=used).order_by('created_at')
    if _shares_released_since(user, since):
        replaced = replaced.exclude(factor_type=RecoveryWrappedDEK.FactorType.SOCIAL_MESH)
    latest = {
        f.factor_type: f.pk for f in replaced
        if f.factor_type not in kept_types
        and (f.factor_type != RecoveryWrappedDEK.FactorType.TIME_LOCKED
             or _time_locked_half(f) is not None)
    }
    return list(latest.values())


def _time_locked_half(factor):
    """The server half enrolled with this time-locked factor, if it was never
    released or cancelled. Only the enroll-bundle audit entry pairs the two rows,
    so a factor from before that endpoint has none and stays revoked."""
    from .quantum_recovery_models import RecoveryAuditLog
    from .time_locked_models import TimeLockedRecovery

    entry = RecoveryAuditLog.objects.filter(
        user_id=factor.user_id, event_type='setup_created',
        event_data__subsystem='time_locked_bundle', event_data__factor_id=factor.pk,
    ).first()
    if entry is None:
        return None
    return TimeLockedRecovery.objects.filter(
        pk=entry.event_data.get('recovery_id'), user_id=factor.user_id, completed_at__isnull=True,
    ).exclude(canary_state__in=[TimeLockedRecovery.CanaryState.EXPIRED,
                                TimeLockedRecovery.CanaryState.ACKNOWLEDGED]).first()


def _settle_time_locked_rows(user, since, restored):
    """Keep one active server half: the one of a restored factor, as if never
    started, since an anonymous release would use up its one-shot state. A half
    enrolled since the lock's period began goes with its factor."""
    from .recovery_models_v2 import RecoveryWrappedDEK
    from .time_locked_models import TimeLockedRecovery

    factor = RecoveryWrappedDEK.objects.filter(
        pk__in=restored, factor_type=RecoveryWrappedDEK.FactorType.TIME_LOCKED).first()
    half = _time_locked_half(factor) if factor is not None else None
    active = TimeLockedRecovery.objects.filter(user=user, is_active=True)
    if half is None:
        if since is not None:
            active.filter(enrolled_at__gte=since).update(is_active=False)
        return
    active.exclude(pk=half.pk).update(is_active=False)
    half.is_active = True
    half.canary_state = TimeLockedRecovery.CanaryState.QUIET
    half.release_after = half.initiated_at = half.last_canary_sent = None
    half.canary_ack_token = ''
    half.save(update_fields=['is_active', 'canary_state', 'release_after', 'initiated_at',
                             'last_canary_sent', 'canary_ack_token'])


def leaves_no_recovery_factor(user):
    """True if the unlock would leave no way back into the vault but the master
    password: the server cannot open it, so only an active factor can. That is
    so if ``factors_to_revoke`` are the last ones, or if a key replacement removed
    them all. Read from the key's row, not from any notice: a notice may be
    written well after the replacement it reports, or never."""
    from .recovery_models_v2 import RecoveryWrappedDEK, VaultWrappedDEK

    revoke = factors_to_revoke(user)
    others = RecoveryWrappedDEK.objects.filter(
        user=user, status=RecoveryWrappedDEK.Status.ACTIVE,
    ).exclude(pk__in=revoke.values('pk'))
    if others.exists() or factors_to_restore(user):
        return False
    # Whenever it was: with no active factor left, the master password is
    # the only way in, however long ago the replacement removed the rest.
    return (revoke.exists()
            or VaultWrappedDEK.objects.filter(user=user, key_replaced_at__isnull=False).exists())


def unlock_locked_account(user, operator, reason):
    """Restore an account locked by a "this wasn't me" cancel, without giving
    access back to whoever caused the lock.

    Whoever completed the recovery may hold the sign-in password they set, a
    passkey they registered, a passkey recovery backup they created or the
    recovery factors in ``factors_to_revoke``, so all of them go, with any
    session and any recovery still open, and ``factors_to_restore`` come back.
    Returns how many factors were revoked and restored. The owner sets a
    new password through "Forgot password", which goes to the account's email,
    and is told of the unlock; that notice's cancel link locks the account
    again if support was deceived, and the app warns that the vault may have been
    read until the owner acknowledges it (``unacknowledged_exposure``).
    """
    from .login_verifier import lock_sessions, revoke_sessions
    from .models import RecoveryNotice, UserPasskey
    from .passkey_primary_recovery_models import PasskeyRecoveryBackup
    from .quantum_recovery_models import RecoveryAuditLog
    from .recovery_models_v2 import RecoveryWrappedDEK

    # Before anything is read: a deferred notice writes its link under this
    # lock (create_notice), so it is either ended below or sees this unlock.
    lock_sessions(user.pk)
    # Worked out first: it depends on the notices changed below.
    revoked = list(factors_to_revoke(user).values_list('pk', flat=True))
    restored = factors_to_restore(user)
    _, since = _lock_period(user)
    # In this order: a type allows one active factor at a time.
    RecoveryWrappedDEK.objects.filter(pk__in=revoked).update(
        status=RecoveryWrappedDEK.Status.REVOKED, revoked_at=timezone.now())
    RecoveryWrappedDEK.objects.filter(pk__in=restored).update(
        status=RecoveryWrappedDEK.Status.ACTIVE, revoked_at=None)
    _settle_time_locked_rows(user, since, restored)
    # Older links must not lock the restored account again; the notice below
    # brings a new one.
    now = timezone.now()
    RecoveryNotice.objects.filter(user=user, cancelled_at__isnull=True, cancel_until__gt=now).update(
        cancel_until=now)
    RecoveryNotice.objects.filter(user=user, locked_account=True).update(locked_account=False)
    revoke_sessions(user)
    _void_started_recovery(user)
    UserPasskey.objects.filter(user=user).delete()
    PasskeyRecoveryBackup.objects.filter(user=user, is_active=True).update(is_active=False)
    user.set_unusable_password()
    user.is_active = True
    user.save(update_fields=['password', 'is_active'])
    RecoveryAuditLog.objects.create(
        user=user, event_type='account_unlocked',
        event_data={'operator': operator, 'reason': reason, 'revoked_recovery_factors': revoked,
                    'restored_recovery_factors': restored},
    )
    notify(user, 'account_unlocked')
    return len(revoked), len(restored)


def clear_stale_lock(sender, instance, created=False, raw=False, update_fields=None, **kwargs):
    """post_save on the user: an account saved as active has no lock standing,
    so a later disable (Django admin, say) is not support's to lift. A save that
    does not write ``is_active`` says nothing, even from a stale copy."""
    from .models import RecoveryNotice

    if created or raw or not instance.is_active:
        return
    if update_fields is not None and 'is_active' not in update_fields:
        return
    RecoveryNotice.objects.filter(user=instance, locked_account=True).update(locked_account=False)


def unacknowledged_exposure(user):
    """When support last unlocked the account, if the owner has not said they
    have dealt with what follows from it. Whoever caused the lock may have read
    the vault, and the server cannot tell or undo that: it can only keep saying
    so until the owner has changed the stored passwords. Holds no vault data.

    Read from the unlock's audit entry, written in the unlock's own transaction,
    not from its notice, which a worker writes later: a notice that never comes,
    or comes twice, must neither hide the warning nor open it again (it also
    gates the one key replacement an unlock allows)."""
    from .models import RecoveryNotice
    from .quantum_recovery_models import RecoveryAuditLog

    unlocked_at = RecoveryAuditLog.objects.filter(
        user=user, event_type='account_unlocked',
    ).order_by('-timestamp').values_list('timestamp', flat=True).first()
    if unlocked_at is None:
        return None
    acknowledged = RecoveryNotice.objects.filter(
        user=user, event='account_unlocked', created_at__gte=unlocked_at,
        exposure_acknowledged_at__isnull=False,
    ).exists()
    return None if acknowledged else unlocked_at


def parse_exposed_since(value):
    """The ``vault_exposed_since`` a client sends back, or None if it is not
    a date (``parse_datetime`` raises on a well-formed impossible one)."""
    from django.utils.dateparse import parse_datetime
    if not isinstance(value, str):
        return None
    try:
        return parse_datetime(value)
    except ValueError:
        return None


def recovered_since(user, when):
    """True if a recovery factor set a new master password after ``when``.
    Whoever did that holds the account's credentials now, and must not inherit
    the key replacement an earlier support unlock allowed the owner. An email
    reset does not count: it is how the owner gets back in after the unlock."""
    from .quantum_recovery_models import RecoveryAuditLog
    return RecoveryAuditLog.objects.filter(
        user=user, event_type='setup_updated', event_data__action='recovery_rotation',
        timestamp__gt=when,
    ).exists()


@transaction.atomic
def acknowledge_exposure(user, seen=None, check=None):
    """Acknowledge the open exposure; returns 'done', 'stale' or 'refused'.

    ``seen`` is the ``vault_exposed_since`` the owner was shown; if a newer
    support unlock has replaced it, nothing is acknowledged ('stale'), so an
    acknowledgement meant for one unlock never covers the next. While the key
    has not been replaced since the unlock, acknowledging also ends the chance
    to replace it, so ``check(user)`` (the master-password proof the
    replacement itself needs) must pass, or nothing changes ('refused').
    Runs under the account lock the unlock takes, so neither can pass the
    other between the read and the write."""
    from django.contrib.auth import get_user_model

    from .login_verifier import lock_sessions
    from .models import RecoveryNotice
    from .recovery_models_v2 import VaultWrappedDEK

    lock_sessions(user.pk)
    unlocked_at = unacknowledged_exposure(user)
    if unlocked_at is None:
        return 'done'
    if seen is not None and seen != unlocked_at:
        return 'stale'
    if check is not None and not VaultWrappedDEK.objects.filter(
            user=user, key_replaced_at__gte=unlocked_at).exists():
        if not check(get_user_model().objects.get(pk=user.pk)):
            return 'refused'
    now = timezone.now()
    if not RecoveryNotice.objects.filter(
            user=user, event='account_unlocked', created_at__gte=unlocked_at,
    ).update(exposure_acknowledged_at=now):
        # The unlock's notice was never written: record the unlock here, with
        # the acknowledgement and no live link. Dated when the unlock happened:
        # dated today it would put an old unlock in a later lock's period, which
        # costs the owner the factors enrolled since (_lock_period).
        RecoveryNotice.objects.create(
            user=user, event='account_unlocked', created_at=unlocked_at, cancel_until=now,
            cancel_token_hash=_token_hash(secrets.token_urlsafe(32)),
            exposure_acknowledged_at=now,
        )
    return 'done'


def _lock_account(user):
    from .login_verifier import revoke_sessions

    revoke_sessions(user)
    user.is_active = False
    user.save(update_fields=['is_active'])


@transaction.atomic
def cancel_from_notice(token):
    """Apply a notice's cancel link. True if it did something."""
    from .models import RecoveryNotice

    if not isinstance(token, str) or not token.isascii() or not 20 <= len(token) <= 128:
        return False
    # The account first, then the notice, as every other path that takes both
    # (acknowledge_exposure, the unlock) does: one joined lock could take them
    # in the other order and deadlock with those.
    owner = RecoveryNotice.objects.filter(cancel_token_hash=_token_hash(token)).values_list(
        'user_id', flat=True).first()
    if owner is None:
        return False
    from .login_verifier import lock_sessions
    lock_sessions(owner)
    notice = RecoveryNotice.objects.select_for_update().select_related('user').filter(
        cancel_token_hash=_token_hash(token)).first()
    now = timezone.now()
    if notice is None or notice.cancelled_at or now > notice.cancel_until:
        return False
    notice.cancelled_at = now
    # Recorded only when this cancel is what disables the account, so support's
    # unlock can never lift a disable that came from elsewhere.
    notice.locked_account = notice.event in COMPLETED_EVENTS and notice.user.is_active
    notice.save(update_fields=['cancelled_at', 'locked_account'])
    if notice.event in COMPLETED_EVENTS:
        _lock_account(notice.user)
    _void_started_recovery(notice.user)
    logger.warning('Recovery notice %s (%s) cancelled; account %s', notice.id,
                   notice.event, 'locked' if notice.event in COMPLETED_EVENTS else 'kept')
    return True
