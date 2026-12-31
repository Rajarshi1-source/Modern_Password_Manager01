"""
Erase what is left of secrets in dead drops made before browser encryption.

Those drops were split on the server, so `DeadDropFragment` still holds shares
that together give back the plain secret. The app never managed to hand one out
(fragments could not be assigned to registered nodes) and now refuses them.

Open old drops are only counted: their owners see a notice to change the password,
and the rows are erased when the owner cancels them or they expire.

Usage:
    python manage.py wipe_legacy_deaddrops            # count only
    python manage.py wipe_legacy_deaddrops --confirm  # erase in closed drops
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from mesh_deaddrop.models import DeadDrop


class Command(BaseCommand):
    help = 'Erase leftover shares and hashes of secrets in closed dead drops the server could read.'

    def add_arguments(self, parser):
        parser.add_argument('--confirm', action='store_true', help='Erase. Cannot be undone.')

    def handle(self, *args, **options):
        legacy = DeadDrop.objects.exclude(encryption_algorithm=DeadDrop.CLIENT_SEALED)
        self.stdout.write(f'Open old drops (left alone): {legacy.filter(is_active=True).count()}')

        # Every old drop has a hash until erase_secret() blanks it.
        closed = legacy.filter(is_active=False).exclude(secret_hash='')
        self.stdout.write(f'Closed old drops still holding a secret: {closed.count()}')

        if not options['confirm']:
            self.stdout.write('Nothing changed. Run again with --confirm to erase them.')
            return
        drops = list(closed)
        for drop in drops:
            with transaction.atomic():
                drop.erase_secret()
        self.stdout.write(self.style.SUCCESS(f'Erased {len(drops)}.'))
