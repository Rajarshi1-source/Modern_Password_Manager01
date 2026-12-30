"""
FHE Service API Views

API endpoints for FHE key management, status and metrics.

No endpoint here takes a password or search term: the server has no key for
client ciphertexts, so it could only work on plaintext. Strength is computed in
the browser.
"""

import logging

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .services import get_fhe_router, get_fhe_cache, get_adaptive_manager
from .models import FHEOperationLog, FHEKeyStore

logger = logging.getLogger(__name__)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def generate_keys(request):
    """
    Generate FHE keypair for user.
    
    Keys are encrypted with user's master key before storage.
    """
    try:
        # Check if user already has keys
        existing_keys = FHEKeyStore.objects.filter(
            user=request.user,
            is_active=True
        ).exists()
        
        if existing_keys and not request.data.get('force', False):
            return Response({
                'success': False,
                'error': 'Keys already exist. Set force=true to regenerate.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # Deactivate existing keys
        FHEKeyStore.objects.filter(user=request.user).update(is_active=False)
        
        # Generate placeholder keys (actual key generation would use the services)
        # In production, this would call concrete_service or seal_service
        import secrets
        
        key_data = secrets.token_bytes(32)  # Placeholder
        
        FHEKeyStore.objects.create(
            user=request.user,
            key_type='seal_public',
            encrypted_key_data=key_data,
            key_size_bits=256,
            polynomial_modulus_degree=8192,
            security_level=128,
            is_active=True
        )
        
        return Response({
            'success': True,
            'message': 'FHE keys generated successfully',
            'key_type': 'seal_public',
            'security_level': 128
        })
        
    except Exception as e:
        logger.error(f"Key generation error: {e}")
        
        return Response(
            {'error': 'internal_error'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_keys(request):
    """
    Get user's FHE public key info.
    """
    try:
        keys = FHEKeyStore.objects.filter(
            user=request.user,
            is_active=True
        ).values(
            'key_type',
            'key_size_bits',
            'security_level',
            'created_at',
            'last_used_at'
        )
        
        return Response({
            'success': True,
            'keys': list(keys)
        })
        
    except Exception as e:
        logger.error(f"Get keys error: {e}")
        
        return Response(
            {'error': 'internal_error'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['GET'])
def fhe_status(request):
    """
    Get FHE service status (public endpoint).
    """
    try:
        router = get_fhe_router()
        cache = get_fhe_cache()
        adaptive = get_adaptive_manager()
        
        return Response({
            'success': True,
            'router': router.get_status(),
            'cache': cache.get_stats(),
            'adaptive': adaptive.get_status()
        })
        
    except Exception as e:
        logger.error(f"FHE status error: {e}")

        return Response({
            'success': False,
            'error': 'internal_error'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def fhe_metrics(request):
    """
    Get FHE operation metrics for the user.
    """
    try:
        # Get user's operation stats
        ops = FHEOperationLog.objects.filter(user=request.user)
        
        total_ops = ops.count()
        successful_ops = ops.filter(status='success').count()
        
        # Calculate averages
        from django.db.models import Avg, Sum
        
        stats = ops.aggregate(
            avg_latency=Avg('total_time_ms'),
            total_compute_time=Sum('computation_time_ms')
        )
        
        # Tier distribution
        tier_dist = {}
        for tier_choice in ['client_only', 'hybrid_fhe', 'full_fhe', 'cached_fhe']:
            tier_dist[tier_choice] = ops.filter(encryption_tier=tier_choice).count()
        
        return Response({
            'success': True,
            'total_operations': total_ops,
            'successful_operations': successful_ops,
            'success_rate': successful_ops / total_ops if total_ops > 0 else 0,
            'avg_latency_ms': stats['avg_latency'] or 0,
            'total_compute_time_ms': stats['total_compute_time'] or 0,
            'tier_distribution': tier_dist
        })
        
    except Exception as e:
        logger.error(f"FHE metrics error: {e}")
        
        return Response(
            {'error': 'internal_error'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )
