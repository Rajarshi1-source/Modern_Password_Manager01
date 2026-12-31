"""
Dead Drop API Views
====================

REST API endpoints for mesh dead drop operations.

Endpoints:
- /api/mesh/deaddrops/ - List/create dead drops
- /api/mesh/deaddrops/<id>/ - Detail/delete dead drop
- /api/mesh/deaddrops/<id>/collect/ - Collect the sealed secret, once
- /api/mesh/deaddrops/<id>/cancel/ - Cancel dead drop
- /api/mesh/nodes/ - List/register mesh nodes
- /api/mesh/nodes/<id>/ - Node detail/update
- /api/mesh/nodes/nearby/ - Find nearby nodes
- /api/mesh/nfc/challenge/ - Get NFC challenge
- /api/mesh/nfc/verify/ - Verify NFC response

@author Password Manager Team
@created 2026-01-22
"""

import base64

from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from password_manager.throttling import DeadDropCollectThrottle, MeshNodePingThrottle

from ..models import (
    DeadDrop,
    DeadDropFragment,
    MeshNode,
    NFCBeacon,
    DeadDropAccess,
)
from ..serializers import (
    DeadDropSerializer,
    DeadDropCreateSerializer,
    DeadDropDetailSerializer,
    MeshNodeSerializer,
    MeshNodeRegisterSerializer,
    LocationClaimSerializer,
    CollectDeadDropSerializer,
    DistributionStatusSerializer,
    NFCChallengeSerializer,
    NFCVerifySerializer,
    hash_access_code,
)
from ..services import (
    FragmentDistributionService,
    MeshCryptoService,
    TrustSummary,
    relay_trust_service,
)


# =============================================================================
# Dead Drop Views
# =============================================================================

class DeadDropListView(APIView):
    """
    List user's dead drops or create a new one.
    
    GET: List all dead drops owned by current user
    POST: Create a new dead drop from a secret sealed on the device
    """
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        """List dead drops."""
        dead_drops = DeadDrop.objects.filter(owner=request.user).order_by('-created_at')
        
        # Optional filtering
        status_filter = request.query_params.get('status')
        if status_filter:
            dead_drops = dead_drops.filter(status=status_filter)
        
        active_only = request.query_params.get('active')
        if active_only == 'true':
            dead_drops = dead_drops.filter(is_active=True)
        
        serializer = DeadDropSerializer(dead_drops, many=True)
        return Response({
            'count': dead_drops.count(),
            'dead_drops': serializer.data
        })
    
    def post(self, request):
        """Create a new dead drop."""
        serializer = DeadDropCreateSerializer(
            data=request.data,
            context={'request': request}
        )
        
        if serializer.is_valid():
            dead_drop = serializer.save()
            return Response({
                'message': 'Dead drop created successfully',
                'dead_drop': DeadDropDetailSerializer(dead_drop).data
            }, status=status.HTTP_201_CREATED)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class DeadDropDetailView(APIView):
    """
    Get, update, or delete a specific dead drop.
    
    GET: Get dead drop details including distribution status
    DELETE: Cancel and delete dead drop
    """
    permission_classes = [IsAuthenticated]
    
    def get(self, request, drop_id):
        """Get dead drop details."""
        dead_drop = get_object_or_404(DeadDrop, id=drop_id, owner=request.user)
        serializer = DeadDropDetailSerializer(dead_drop)
        return Response(serializer.data)
    
    @transaction.atomic
    def delete(self, request, drop_id):
        """Cancel and delete dead drop."""
        dead_drop = get_object_or_404(
            DeadDrop.objects.select_for_update(), id=drop_id, owner=request.user)
        
        if dead_drop.status == 'collected':
            return Response({
                'error': 'Cannot delete an already collected dead drop'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        dead_drop.close('cancelled')
        
        return Response({
            'message': 'Dead drop cancelled successfully'
        })


class DeadDropDistributeView(APIView):
    """
    Redistribute fragments for a dead drop.
    
    POST: Trigger redistribution to mesh nodes
    """
    permission_classes = [IsAuthenticated]
    
    def post(self, request, drop_id):
        """Redistribute fragments."""
        dead_drop = get_object_or_404(DeadDrop, id=drop_id, owner=request.user)
        
        if dead_drop.status in ['collected', 'cancelled']:
            return Response({
                'error': f'Cannot redistribute {dead_drop.status} dead drop'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        service = FragmentDistributionService()
        rebalanced = service.rebalance_fragments(dead_drop)
        
        return Response({
            'message': f'Rebalanced {rebalanced} fragments',
            'status': service.get_distribution_status(dead_drop)
        })


class DeadDropCollectView(APIView):
    """
    Hand over a sealed dead drop, once.
    
    POST: The access code proves the caller has the drop's link. The answer is
    ciphertext; the key is in the part of the link that never reaches the server.
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [DeadDropCollectThrottle]
    
    def post(self, request, drop_id):
        """Return the sealed secret and close the drop."""
        serializer = CollectDeadDropSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        code_hash = hash_access_code(serializer.validated_data['access_code'])
        
        # The lock lets only one of two simultaneous requests have the drop.
        with transaction.atomic():
            dead_drop = get_object_or_404(DeadDrop.objects.select_for_update(), id=drop_id)
            
            if not constant_time_compare(code_hash, dead_drop.access_code_hash or ''):
                self._log_access(dead_drop, request, 'access_code_wrong')
                return Response({
                    'error': 'This link is not valid.'
                }, status=status.HTTP_403_FORBIDDEN)
            
            if not dead_drop.is_client_sealed or not dead_drop.is_active or dead_drop.is_expired:
                return Response({
                    'error': 'This dead drop was already opened, was cancelled or has expired.'
                }, status=status.HTTP_410_GONE)
            
            sealed_secret = base64.urlsafe_b64encode(dead_drop.encrypted_secret).decode()
            dead_drop.mark_collected(request.user)
            self._log_access(dead_drop, request, 'success')
        
        return Response({'title': dead_drop.title, 'sealed_secret': sealed_secret})
    
    def _log_access(self, dead_drop, request, result):
        """Record who and when. Not where from: no position, address or device."""
        DeadDropAccess.objects.create(dead_drop=dead_drop, accessor=request.user, result=result)


class DeadDropCancelView(APIView):
    """Cancel a dead drop."""
    permission_classes = [IsAuthenticated]
    
    @transaction.atomic
    def post(self, request, drop_id):
        """Cancel dead drop."""
        dead_drop = get_object_or_404(
            DeadDrop.objects.select_for_update(), id=drop_id, owner=request.user)
        
        if dead_drop.status == 'collected':
            return Response({
                'error': 'Cannot cancel collected dead drop'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        dead_drop.close('cancelled')
        
        return Response({
            'message': 'Dead drop cancelled'
        })


# =============================================================================
# Mesh Node Views
# =============================================================================

class MeshNodeListView(APIView):
    """
    List mesh nodes or register a new one.
    
    GET: List user's mesh nodes
    POST: Register a new mesh node
    """
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        """List nodes."""
        nodes = MeshNode.objects.filter(owner=request.user).order_by('-last_seen')
        serializer = MeshNodeSerializer(nodes, many=True)
        return Response({
            'count': nodes.count(),
            'nodes': serializer.data
        })
    
    def post(self, request):
        """Register a new node."""
        serializer = MeshNodeRegisterSerializer(
            data=request.data,
            context={'request': request}
        )
        
        if serializer.is_valid():
            node = serializer.save()
            return Response({
                'message': 'Node registered successfully',
                'node': MeshNodeSerializer(node).data
            }, status=status.HTTP_201_CREATED)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class MeshNodeDetailView(APIView):
    """
    Get, update, or delete a mesh node.
    """
    permission_classes = [IsAuthenticated]
    
    def get(self, request, node_id):
        """Get node details."""
        node = get_object_or_404(MeshNode, id=node_id, owner=request.user)
        serializer = MeshNodeSerializer(node)
        return Response(serializer.data)
    
    def patch(self, request, node_id):
        """Update node."""
        node = get_object_or_404(MeshNode, id=node_id, owner=request.user)
        
        # Only allow certain fields to be updated
        allowed_fields = ['device_name', 'is_available_for_storage', 'max_fragments']
        update_data = {k: v for k, v in request.data.items() if k in allowed_fields}
        
        for key, value in update_data.items():
            setattr(node, key, value)
        node.save()
        
        return Response(MeshNodeSerializer(node).data)
    
    def delete(self, request, node_id):
        """Unregister node."""
        node = get_object_or_404(MeshNode, id=node_id, owner=request.user)
        
        # Check for active fragments
        active_fragments = node.stored_fragments.filter(is_collected=False).count()
        if active_fragments > 0:
            return Response({
                'error': f'Node has {active_fragments} active fragments. Rebalance first.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        node.delete()
        return Response({'message': 'Node unregistered'})


class NearbyNodesView(APIView):
    """
    Find nearby mesh nodes.
    
    GET: Find nodes near a location
    """
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        """Find nearby nodes."""
        lat = request.query_params.get('lat')
        lon = request.query_params.get('lon')
        radius_km = float(request.query_params.get('radius', 10))
        
        if not lat or not lon:
            return Response({
                'error': 'lat and lon parameters required'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        lat = float(lat)
        lon = float(lon)
        
        # Simple bounding box filter (not accurate for large areas)
        # 1 degree ≈ 111km
        delta = radius_km / 111
        
        nodes = MeshNode.objects.filter(
            is_online=True,
            is_available_for_storage=True,
            last_known_latitude__range=(lat - delta, lat + delta),
            last_known_longitude__range=(lon - delta, lon + delta),
        ).exclude(owner=request.user)
        
        serializer = MeshNodeSerializer(nodes, many=True)
        return Response({
            'count': nodes.count(),
            'nodes': serializer.data
        })


class NodePingView(APIView):
    """
    Update node online status.

    POST: Ping to indicate node is online
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [MeshNodePingThrottle]

    def post(self, request, node_id):
        """Ping node."""
        node = get_object_or_404(MeshNode, id=node_id, owner=request.user)

        node.is_online = True
        node.last_seen = timezone.now()

        # Update location if provided
        lat = request.data.get('latitude')
        lon = request.data.get('longitude')
        if lat and lon:
            node.update_location(float(lat), float(lon))
        else:
            node.save()

        # Accrue a small uptime nudge to the trust EWMA.
        uptime_delta = float(request.data.get('uptime_delta_hours', 0.0) or 0.0)
        try:
            summary = relay_trust_service.record_ping(node, uptime_delta_hours=uptime_delta)
        except Exception:  # defensive — ping must never 500
            summary = TrustSummary.from_node(node)

        return Response({'status': 'ok', 'trust': summary.__dict__})


class NodeTrustView(APIView):
    """
    Inspect or recompute a mesh node's relay trust score.

    GET: Return the current trust summary (owner only).
    POST: Recompute baseline from the stored success/failure counters. Useful
         after rebalancing when heuristics need a clean slate.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, node_id):
        node = get_object_or_404(MeshNode, id=node_id, owner=request.user)
        return Response(TrustSummary.from_node(node).__dict__)

    def post(self, request, node_id):
        node = get_object_or_404(MeshNode, id=node_id, owner=request.user)
        summary = relay_trust_service.recompute_baseline(node)
        return Response({'status': 'recomputed', 'trust': summary.__dict__})


class DeadDropRebalanceView(APIView):
    """Force redistribution of a dead drop's fragments.

    POST: Rebalance fragments across online nodes. Distinct from
    :class:`DeadDropDistributeView` which predates this view but overlaps in
    behaviour. The rebalance endpoint also emits a ``distribution_progress``
    event on the dead-drop websocket channel so UI dashboards can follow the
    operation live.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, drop_id):
        dead_drop = get_object_or_404(DeadDrop, id=drop_id, owner=request.user)
        if dead_drop.status in ('collected', 'cancelled', 'expired'):
            return Response(
                {'error': f'cannot rebalance {dead_drop.status} dead drop'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        service = FragmentDistributionService()
        rebalanced = service.rebalance_fragments(dead_drop)
        dist_status = service.get_distribution_status(dead_drop)

        try:
            from ..consumers import broadcast_distribution_progress

            broadcast_distribution_progress(
                dead_drop.id,
                placed=dist_status.get('distributed', 0) if isinstance(dist_status, dict) else 0,
                total=dead_drop.total_fragments,
            )
        except Exception:
            pass

        return Response({'rebalanced': rebalanced, 'status': dist_status})


class DeadDropHealthView(APIView):
    """Return an operational health summary for a dead drop.

    Aggregates: total/distributed/online/available fragment counts, quorum
    headroom (how many nodes we can lose before reconstruction fails), and
    node-level trust distribution. Drives the owner UI's 'distribution
    health' widget and the ``health_update`` websocket events.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, drop_id):
        dead_drop = get_object_or_404(DeadDrop, id=drop_id, owner=request.user)
        fragments = list(dead_drop.fragments.select_related('node'))

        total = len(fragments)
        distributed = sum(1 for f in fragments if f.is_distributed)
        online = sum(1 for f in fragments if f.node and f.node.is_online)
        available = sum(1 for f in fragments if f.is_available)
        collected = sum(1 for f in fragments if f.is_collected)

        required = dead_drop.required_fragments
        quorum_headroom = max(0, online - required)

        trust_scores = [f.node.trust_score for f in fragments if f.node]
        avg_trust = sum(trust_scores) / len(trust_scores) if trust_scores else 0.0
        min_trust = min(trust_scores) if trust_scores else 0.0

        summary = {
            'drop_id': str(dead_drop.id),
            'status': dead_drop.status,
            'threshold': {
                'required': required,
                'total': dead_drop.total_fragments,
                'configured_total': total,
            },
            'fragments': {
                'total': total,
                'distributed': distributed,
                'online': online,
                'available': available,
                'collected': collected,
            },
            'quorum': {
                'online': online,
                'required': required,
                'headroom': quorum_headroom,
                'reconstructable': online >= required,
            },
            'trust': {
                'avg': round(avg_trust, 4),
                'min': round(min_trust, 4),
                'samples': len(trust_scores),
            },
            'expires_at': dead_drop.expires_at.isoformat() if dead_drop.expires_at else None,
        }

        try:
            from ..consumers import broadcast_health_update

            broadcast_health_update(dead_drop.id, summary)
        except Exception:
            pass

        return Response(summary)


# =============================================================================
# NFC Beacon Views
# =============================================================================

class NFCChallengeView(APIView):
    """
    Get NFC challenge for verification.
    """
    permission_classes = [IsAuthenticated]
    
    def post(self, request):
        """Get NFC challenge."""
        serializer = NFCChallengeSerializer(data=request.data)
        
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        beacon = get_object_or_404(NFCBeacon, id=serializer.validated_data['beacon_id'])
        challenge = beacon.rotate_challenge()
        
        return Response({
            'challenge': challenge,
            'expires_at': beacon.challenge_expires_at
        })


class NFCVerifyView(APIView):
    """
    Verify NFC tap response.
    """
    permission_classes = [IsAuthenticated]
    
    def post(self, request):
        """Verify NFC response."""
        serializer = NFCVerifySerializer(data=request.data)
        
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        beacon = get_object_or_404(NFCBeacon, id=serializer.validated_data['beacon_id'])
        
        if beacon.verify_tap(serializer.validated_data['response']):
            beacon.last_tapped = timezone.now()
            beacon.tap_count += 1
            beacon.save()
            
            return Response({
                'verified': True,
                'message': 'NFC verification successful'
            })
        else:
            return Response({
                'verified': False,
                'error': 'Invalid NFC response'
            }, status=status.HTTP_403_FORBIDDEN)
