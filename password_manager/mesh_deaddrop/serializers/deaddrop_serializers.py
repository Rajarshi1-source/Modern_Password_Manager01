"""
Dead Drop API Serializers
==========================

Serializers for the mesh dead drop REST API.

@author Password Manager Team
@created 2026-01-22
"""

import base64
import hashlib
from datetime import timedelta

from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from ..models import (
    DeadDrop,
    DeadDropFragment,
    MeshNode,
    NFCBeacon,
    DeadDropAccess,
    FragmentTransfer,
)


# A sealed secret is: version (1) || nonce (12) || AES-256-GCM ciphertext and tag (16+)
SEALED_VERSION = 1
MIN_SEALED_SIZE = 1 + 12 + 1 + 16
MAX_SEALED_BASE64 = 96 * 1024  # as base64url
ACCESS_CODE = r'^[A-Za-z0-9_-]{43}\Z'  # 32 bytes, base64url


def hash_access_code(code):
    """A plain hash is enough: the code is 256 random bits, not a PIN."""
    return hashlib.blake2b(code.encode(), digest_size=32).hexdigest()


# =============================================================================
# Dead Drop Serializers
# =============================================================================

class DeadDropSerializer(serializers.ModelSerializer):
    """Basic dead drop serializer for list views."""
    
    owner_username = serializers.CharField(source='owner.username', read_only=True)
    threshold_display = serializers.CharField(read_only=True)
    time_remaining_seconds = serializers.IntegerField(read_only=True)
    is_expired = serializers.BooleanField(read_only=True)
    is_client_sealed = serializers.BooleanField(read_only=True)
    
    class Meta:
        model = DeadDrop
        fields = [
            'id',
            'title',
            'description',
            'owner_username',
            'latitude',
            'longitude',
            'radius_meters',
            'location_hint',
            'required_fragments',
            'total_fragments',
            'threshold_display',
            'status',
            'is_active',
            'created_at',
            'expires_at',
            'time_remaining_seconds',
            'is_expired',
            'require_ble_verification',
            'require_nfc_tap',
            'is_client_sealed',
        ]
        read_only_fields = ['id', 'status', 'created_at']


class DeadDropCreateSerializer(serializers.ModelSerializer):
    """
    Create a dead drop from a secret sealed in the owner's browser
    (frontend/src/services/deadDropCrypto.js).
    
    The server gets the ciphertext and an access code derived from the same key,
    never the key. It can only check the shape of the ciphertext.
    """
    
    sealed_secret = serializers.CharField(write_only=True, max_length=MAX_SEALED_BASE64)
    access_code = serializers.RegexField(ACCESS_CODE, write_only=True)
    expires_in_hours = serializers.IntegerField(
        default=168,
        min_value=1,
        max_value=8760,  # 1 year
        help_text="Hours until expiration"
    )
    
    class Meta:
        model = DeadDrop
        fields = ['title', 'sealed_secret', 'access_code', 'expires_in_hours']
    
    def validate_sealed_secret(self, value):
        try:
            sealed = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
        except ValueError:
            sealed = b''
        if len(sealed) < MIN_SEALED_SIZE or sealed[0] != SEALED_VERSION:
            raise serializers.ValidationError("Must be a secret encrypted on your device.")
        return sealed
    
    def validate(self, data):
        if 'secret' in self.initial_data:
            raise serializers.ValidationError({
                'secret': "Unencrypted secrets are not accepted. Reload the page and try again."
            })
        return data
    
    @transaction.atomic
    def create(self, validated_data):
        # One at a time per owner, so that a retry finds the drop of a slow first request.
        get_user_model().objects.select_for_update(no_key=True).get(pk=self.context['request'].user.pk)
        sealed = {
            'owner': self.context['request'].user,
            'encrypted_secret': validated_data['sealed_secret'],
            'encryption_algorithm': DeadDrop.CLIENT_SEALED,
            'access_code_hash': hash_access_code(validated_data['access_code']),
        }
        # Sent again because the answer was lost: the same drop, not a second one.
        existing = DeadDrop.objects.filter(
            **sealed, is_active=True, expires_at__gt=timezone.now()).first()
        if existing:
            return existing
        return DeadDrop.objects.create(
            **sealed,
            title=validated_data['title'],
            expires_at=timezone.now() + timedelta(hours=validated_data['expires_in_hours']),
            require_ble_verification=False,
            status='active',
        )


class DeadDropDetailSerializer(DeadDropSerializer):
    """Detailed dead drop serializer with fragments."""
    
    fragments = serializers.SerializerMethodField()
    distribution_status = serializers.SerializerMethodField()
    access_logs = serializers.SerializerMethodField()
    
    class Meta(DeadDropSerializer.Meta):
        fields = DeadDropSerializer.Meta.fields + [
            'fragments',
            'distribution_status',
            'access_logs',
            'collected_at',
        ]
    
    def get_fragments(self, obj):
        """Get fragment overview (not actual data)."""
        fragments = obj.fragments.select_related('node').all()
        return [{
            'index': f.fragment_index,
            'is_distributed': f.is_distributed,
            'is_available': f.is_available,
            'is_collected': f.is_collected,
            'storage_type': f.storage_type,
            'node_name': f.node.device_name if f.node else None,
        } for f in fragments]
    
    def get_distribution_status(self, obj):
        """Get current distribution status."""
        from ..services import FragmentDistributionService
        service = FragmentDistributionService()
        return service.get_distribution_status(obj)
    
    def get_access_logs(self, obj):
        """Get recent access logs."""
        logs = obj.access_logs.order_by('-access_time')[:10]
        return [{
            'time': log.access_time,
            'result': log.result,
            'fragments_collected': log.fragments_collected,
            'location_verified': log.gps_verified and log.ble_verified,
        } for log in logs]


# =============================================================================
# Fragment Serializers
# =============================================================================

class DeadDropFragmentSerializer(serializers.ModelSerializer):
    """Fragment serializer (without sensitive data)."""
    
    node_name = serializers.CharField(source='node.device_name', read_only=True)
    
    class Meta:
        model = DeadDropFragment
        fields = [
            'id',
            'fragment_index',
            'storage_type',
            'is_distributed',
            'distributed_at',
            'is_available',
            'is_collected',
            'collected_at',
            'node_name',
            'last_ping',
        ]
        read_only_fields = fields


# =============================================================================
# Mesh Node Serializers
# =============================================================================

class MeshNodeSerializer(serializers.ModelSerializer):
    """Mesh node serializer."""
    
    owner_username = serializers.CharField(source='owner.username', read_only=True)
    reliability_percent = serializers.SerializerMethodField()
    
    class Meta:
        model = MeshNode
        fields = [
            'id',
            'device_name',
            'device_type',
            'owner_username',
            'is_online',
            'is_available_for_storage',
            'last_seen',
            'last_known_latitude',
            'last_known_longitude',
            'trust_score',
            'reliability_percent',
            'max_fragments',
            'current_fragment_count',
            'registered_at',
        ]
        read_only_fields = ['id', 'trust_score', 'registered_at', 'last_seen']
    
    def get_reliability_percent(self, obj):
        """Calculate reliability percentage."""
        total = obj.successful_transfers + obj.failed_transfers
        if total == 0:
            return None
        return round(obj.successful_transfers / total * 100, 1)


class MeshNodeRegisterSerializer(serializers.ModelSerializer):
    """Serializer for registering a new mesh node."""
    
    class Meta:
        model = MeshNode
        fields = [
            'device_name',
            'device_type',
            'ble_address',
            'public_key',
            'max_fragments',
            'is_available_for_storage',
        ]
    
    def validate_ble_address(self, value):
        """Validate BLE MAC address format."""
        import re
        if not re.match(r'^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$', value):
            raise serializers.ValidationError("Invalid BLE address format (expected XX:XX:XX:XX:XX:XX)")
        return value.upper()
    
    def validate_public_key(self, value):
        """Validate public key format."""
        import base64
        try:
            decoded = base64.b64decode(value)
            if len(decoded) != 32:
                raise serializers.ValidationError("Public key must be 32 bytes (X25519)")
        except Exception:
            raise serializers.ValidationError("Invalid base64-encoded public key")
        return value
    
    def create(self, validated_data):
        """Create mesh node for current user."""
        validated_data['owner'] = self.context['request'].user
        validated_data['is_online'] = True
        return super().create(validated_data)


# =============================================================================
# Location & Collection Serializers
# =============================================================================

class LocationClaimSerializer(serializers.Serializer):
    """Serializer for location claims during collection."""
    
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6)
    accuracy_meters = serializers.FloatField(default=10.0, min_value=0)
    altitude = serializers.FloatField(required=False, allow_null=True)
    
    # BLE signals
    ble_nodes = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
        help_text="List of {'id': uuid, 'rssi': int}"
    )
    
    # Optional verification
    wifi_fingerprint = serializers.CharField(required=False, allow_blank=True)
    nfc_response = serializers.CharField(required=False, allow_blank=True)
    
    def validate_ble_nodes(self, value):
        """Validate BLE node data."""
        for node in value:
            if 'id' not in node:
                raise serializers.ValidationError("Each BLE node must have 'id'")
            if 'rssi' in node:
                rssi = node['rssi']
                if not isinstance(rssi, int) or rssi > 0 or rssi < -120:
                    raise serializers.ValidationError(f"Invalid RSSI value: {rssi}")
        return value


class CollectDeadDropSerializer(serializers.Serializer):
    """The access code from the drop's link."""
    
    access_code = serializers.RegexField(ACCESS_CODE)


class DistributionStatusSerializer(serializers.Serializer):
    """Serializer for distribution status response."""
    
    total_fragments = serializers.IntegerField()
    required_fragments = serializers.IntegerField()
    distributed = serializers.IntegerField()
    available = serializers.IntegerField()
    collected = serializers.IntegerField()
    nodes_used = serializers.IntegerField()
    nodes_online = serializers.IntegerField()
    health = serializers.CharField()
    status = serializers.CharField()


# =============================================================================
# Access Log Serializers
# =============================================================================

class DeadDropAccessSerializer(serializers.ModelSerializer):
    """Access log serializer."""
    
    accessor_username = serializers.CharField(source='accessor.username', read_only=True)
    dead_drop_title = serializers.CharField(source='dead_drop.title', read_only=True)
    
    class Meta:
        model = DeadDropAccess
        fields = [
            'id',
            'dead_drop_title',
            'accessor_username',
            'access_time',
            'claimed_latitude',
            'claimed_longitude',
            'gps_verified',
            'ble_verified',
            'nfc_verified',
            'wifi_verified',
            'ble_nodes_detected',
            'velocity_check_passed',
            'result',
            'fragments_collected',
            'reconstruction_successful',
        ]
        read_only_fields = fields


# =============================================================================
# NFC Beacon Serializers
# =============================================================================

class NFCBeaconSerializer(serializers.ModelSerializer):
    """NFC beacon serializer."""
    
    class Meta:
        model = NFCBeacon
        fields = [
            'id',
            'tag_id',
            'is_active',
            'last_tapped',
            'tap_count',
        ]
        read_only_fields = ['id', 'last_tapped', 'tap_count']


class NFCChallengeSerializer(serializers.Serializer):
    """Serializer for NFC challenge request."""
    
    beacon_id = serializers.UUIDField()
    
    def validate_beacon_id(self, value):
        """Validate beacon exists."""
        try:
            beacon = NFCBeacon.objects.get(id=value, is_active=True)
        except NFCBeacon.DoesNotExist:
            raise serializers.ValidationError("NFC beacon not found or inactive")
        return value


class NFCVerifySerializer(serializers.Serializer):
    """Serializer for NFC verification."""
    
    beacon_id = serializers.UUIDField()
    response = serializers.CharField()
