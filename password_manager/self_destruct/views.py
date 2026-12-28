"""Self-destruct viewsets."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from honeypot_credentials.models import HoneypotCredential
from vault.models.vault_models import EncryptedVaultItem

from .models import PolicyStatus, SelfDestructEvent, SelfDestructPolicy
from .serializers import SelfDestructEventSerializer, SelfDestructPolicySerializer
from .tasks import extended_since, limit_reached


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
        # With the caller's others, always in this order: a change may retire those of
        # the same item, and two changes would otherwise wait for each other.
        list(self.get_queryset().order_by('pk').select_for_update())
        return self.get_object()

    def _lock_items(self, *item_ids):
        """Lock those that are the caller's own items; returns their ids."""
        return set(EncryptedVaultItem.objects.select_for_update().filter(
            id__in=item_ids, user=self.request.user).order_by('id').values_list('id', flat=True))

    def _lock_policy_item(self, item_id, *also):
        # A honeypot is accepted like an item: a refusal would give it away.
        if item_id not in self._lock_items(item_id, *also) and not HoneypotCredential.objects.filter(
                id=item_id, user=self.request.user).exists():
            raise ValidationError({'detail': 'Vault item not found.'})

    def _retire_expired(self, policy):
        """With ``policy`` revoked or gone, an expired one it overrode would decide again
        and have the item deleted. Revoked, that one only keeps the item locked."""
        overridden = self.get_queryset().filter(
            vault_item_id=policy.vault_item_id, status=PolicyStatus.EXPIRED).exclude(pk=policy.pk)
        if policy.status != PolicyStatus.ACTIVE:  # An active one overrides them all.
            overridden = overridden.filter(updated_at__lt=policy.updated_at)
        # Not updated_at: that would put them before a newer one that decides.
        overridden.update(status=PolicyStatus.REVOKED, last_denied_reason='revoked')

    @transaction.atomic
    def perform_create(self, serializer):
        self._lock_policy_item(serializer.validated_data['vault_item_id'])
        serializer.save(user=self.request.user)

    @transaction.atomic
    def perform_update(self, serializer):
        # Read again: saving writes every field, so also a status changed meanwhile.
        policy = serializer.instance = self._lock_policy()
        if policy.status == PolicyStatus.EXPIRED and policy.last_denied_reason == 'burned':
            # No new limit undoes the read, so the purge would delete the item regardless.
            raise ValidationError({'detail': (
                'This single-use policy has been used and cannot be changed. '
                'Revoke or delete it to keep the item.')})
        previous = policy.vault_item_id
        item_id = serializer.validated_data.get('vault_item_id', previous)
        if item_id != previous and (
                policy.status != PolicyStatus.ACTIVE or limit_reached(policy, timezone.now())):
            # It ended on the old item, and would have the new one locked and deleted.
            raise ValidationError({'detail': (
                'This policy has ended and cannot be moved. Create a new one for the other item.')})
        self._lock_policy_item(item_id, previous)
        if item_id != previous:
            self._retire_expired(policy)
            policy.access_count = 0  # Reads of the old item do not use up the new one's.
        serializer.save()
        if extended_since(policy, timezone.now()):
            # Or the change would be accepted and the item still be refused.
            policy.status = PolicyStatus.ACTIVE
            policy.last_denied_reason = ''
            policy.save(update_fields=['status', 'last_denied_reason', 'updated_at'])

    @transaction.atomic
    def perform_destroy(self, instance):
        policy = self._lock_policy()
        self._lock_items(policy.vault_item_id)
        self._retire_expired(policy)
        policy.delete()

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def revoke(self, request, pk=None):
        policy = self._lock_policy()
        self._lock_policy_item(policy.vault_item_id)
        self._retire_expired(policy)
        fields = ['status', 'last_denied_reason']
        # One already over keeps its age, so as not to override a newer one that decides.
        if policy.status == PolicyStatus.ACTIVE:
            fields.append('updated_at')
        policy.status = PolicyStatus.REVOKED
        policy.last_denied_reason = 'revoked'
        policy.save(update_fields=fields)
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
