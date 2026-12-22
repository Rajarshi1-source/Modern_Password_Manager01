"""Where shared.db_router sends reads when a replica is configured."""
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import transaction
from django.test import TransactionTestCase

from shared.db_router import PrimaryReplicaRouter


class PrimaryReplicaRouterTests(TransactionTestCase):
    def setUp(self):
        patcher = patch('shared.db_router._replica_configured', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reads_use_the_replica_outside_a_transaction(self):
        self.assertEqual(PrimaryReplicaRouter().db_for_read(User), 'replica')

    def test_reads_in_a_transaction_use_the_primary(self):
        # A security check under a lock must see what was just committed there.
        with transaction.atomic():
            self.assertEqual(User.objects.filter(pk=1).db, 'default')
        self.assertEqual(User.objects.filter(pk=1).db, 'replica')

    def test_writes_use_the_primary(self):
        self.assertEqual(PrimaryReplicaRouter().db_for_write(User), 'default')
