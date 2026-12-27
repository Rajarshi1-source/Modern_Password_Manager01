"""Self-destruct viewsets."""

from __future__ import annotations

from django.db import transaction
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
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

    def _save(self, serializer):
        """Save a policy on one of the caller's own items, under the lock the purge
        takes (tasks.py), so an item is not deleted once its new policy is accepted."""
        user = self.request.user
        item_id = serializer.validated_data.get(
            'vault_item_id', getattr(serializer.instance, 'vault_item_id', None))
        with transaction.atomic():
            item = EncryptedVaultItem.objects.select_for_update().filter(id=item_id, user=user).first()
            # A honeypot is accepted like an item: a refusal would give it away.
            if item is None and not HoneypotCredential.objects.filter(id=item_id, user=user).exists():
                raise ValidationError({'detail': 'Vault item not found.'})
            serializer.save(user=user)

    perform_create = perform_update = _save

    @action(detail=True, methods=['post'])
    def revoke(self, request, pk=None):
        policy = self.get_object()
        policy.status = PolicyStatus.REVOKED
        policy.last_denied_reason = 'revoked'
        policy.save(update_fields=['status', 'last_denied_reason', 'updated_at'])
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
