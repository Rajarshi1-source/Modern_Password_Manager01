"""Self-destruct viewsets."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from honeypot_credentials.models import HoneypotCredential
from vault.models.vault_models import EncryptedVaultItem

from .models import PolicyStatus, SelfDestructEvent, SelfDestructPolicy
from .serializers import SelfDestructEventSerializer, SelfDestructPolicySerializer


class SelfDestructPolicyViewSet(viewsets.ModelViewSet):
    """CRUD over self-destruct policies for the authenticated user."""

    permission_classes = [IsAuthenticated]
    serializer_class = SelfDestructPolicySerializer

    def get_queryset(self):
        return SelfDestructPolicy.objects.filter(user=self.request.user).order_by('-created_at')

    # A policy changes only under the lock the purge takes on its item (tasks.py), so
    # an item is not deleted once a change that keeps it was accepted. The policy is
    # locked before its item, so that it cannot move to another one in between.

    def _lock_policy(self):
        return get_object_or_404(self.get_queryset().select_for_update(), pk=self.kwargs['pk'])

    def _lock_items(self, *item_ids):
        """Lock those that are the caller's own items; returns their ids."""
        return set(EncryptedVaultItem.objects.select_for_update().filter(
            id__in=item_ids, user=self.request.user).order_by('id').values_list('id', flat=True))

    def _lock_policy_item(self, item_id, *also):
        # A honeypot is accepted like an item: a refusal would give it away.
        if item_id not in self._lock_items(item_id, *also) and not HoneypotCredential.objects.filter(
                id=item_id, user=self.request.user).exists():
            raise ValidationError({'detail': 'Vault item not found.'})

    def _retire_expired(self, item_id):
        """Once a newer policy is revoked or gone, an older expired one would decide
        again and have the item deleted. Revoked, it only keeps the item locked."""
        self.get_queryset().filter(vault_item_id=item_id, status=PolicyStatus.EXPIRED).update(
            status=PolicyStatus.REVOKED, last_denied_reason='revoked', updated_at=timezone.now())

    @transaction.atomic
    def perform_create(self, serializer):
        self._lock_policy_item(serializer.validated_data['vault_item_id'])
        serializer.save(user=self.request.user)

    @transaction.atomic
    def perform_update(self, serializer):
        # Read again: saving writes every field, so also a status changed meanwhile.
        policy = serializer.instance = self._lock_policy()
        previous = policy.vault_item_id
        item_id = serializer.validated_data.get('vault_item_id', previous)
        self._lock_policy_item(item_id, previous)
        serializer.save()
        if item_id != previous:
            self._retire_expired(previous)

    @transaction.atomic
    def perform_destroy(self, instance):
        policy = self._lock_policy()
        self._lock_items(policy.vault_item_id)
        policy.delete()
        self._retire_expired(policy.vault_item_id)

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def revoke(self, request, pk=None):
        policy = self._lock_policy()
        self._lock_policy_item(policy.vault_item_id)
        policy.status = PolicyStatus.REVOKED
        policy.last_denied_reason = 'revoked'
        policy.save(update_fields=['status', 'last_denied_reason', 'updated_at'])
        self._retire_expired(policy.vault_item_id)
        return Response(self.get_serializer(policy).data)


class SelfDestructEventViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [IsAuthenticated]
    serializer_class = SelfDestructEventSerializer

    def get_queryset(self):
        return SelfDestructEvent.objects.filter(
            policy__user=self.request.user,
        ).order_by('-created_at')
