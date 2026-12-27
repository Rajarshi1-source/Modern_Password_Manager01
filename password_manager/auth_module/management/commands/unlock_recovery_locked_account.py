"""
Support tool: restore an account locked by a recovery notice's "this wasn't
me" link, after support has confirmed the owner's identity.

Refuses an account that was disabled for any other reason, so it cannot lift
an administrator's ban. See recovery_notice.unlock_locked_account for what it
removes and how the owner signs in again.
"""
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from auth_module.models import RecoveryNotice
from auth_module.recovery_notice import (
    leaves_no_recovery_factor,
    unlock_locked_account,
    write_waiting_notices,
)


class Command(BaseCommand):
    help = "Restore an account locked from a recovery notice's cancel link."

    def add_arguments(self, parser):
        parser.add_argument('username', type=str)
        parser.add_argument('--operator', required=True, help='Who is running this (for the audit log).')
        parser.add_argument('--reason', required=True, help='Ticket and how identity was confirmed.')
        parser.add_argument(
            '--revoke-last-recovery-factor', action='store_true',
            help='Unlock even though no recovery factor remains. Unless the owner still has the '
                 'master password the vault is currently wrapped under, its items are lost.')

    def handle(self, *args, **opts):
        if not opts['operator'].strip() or not opts['reason'].strip():
            raise CommandError('--operator and --reason must not be empty')
        with transaction.atomic():
            user = User.objects.select_for_update().filter(username=opts['username']).first()
            if user is None:
                raise CommandError(f"user '{opts['username']}' not found")
            if user.is_active:
                raise CommandError('the account is not locked')
            if not RecoveryNotice.objects.filter(user=user, locked_account=True).exists():
                raise CommandError('the account was not locked from a recovery notice; refusing')
            # Before anything is worked out from the notices, here and in the unlock.
            if not write_waiting_notices(user):
                raise CommandError('a notice of this account is being written right now; try again')
            if leaves_no_recovery_factor(user) and not opts['revoke_last_recovery_factor']:
                raise CommandError(
                    'no recovery factor would remain: whoever caused the lock may hold every one '
                    'this account has, or the vault key was replaced and that removed them. The '
                    'owner could open the vault only with the master password it is wrapped under. '
                    'The account stays locked; to unlock anyway, pass '
                    '--revoke-last-recovery-factor.'
                )
            revoked, restored = unlock_locked_account(user, opts['operator'], opts['reason'])
        self.stdout.write(
            f"Unlocked '{user.username}'. Its sign-in password and passkeys were removed and "
            f'{revoked} recovery factor(s) revoked and {restored} restored; the owner was emailed at '
            f'{user.email} and sets a new password with "Forgot password". The email also tells them '
            'to enroll a new recovery factor and change the stored passwords, since whoever '
            'completed a recovery may have read the vault, and the app repeats that until they '
            'acknowledge it.'
        )
