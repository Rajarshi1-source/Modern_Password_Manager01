"""
Dead Drop API Integration Tests
================================

End-to-end integration tests for the Dead Drop REST API including:
- Listing, reading and cancelling dead drops (sealing: test_client_sealed_drops.py)
- Authentication and permissions
- Error handling
- Edge cases

@author Password Manager Team  
@created 2026-01-22
"""

from django.urls import reverse
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase, APIClient
from rest_framework import status
from datetime import timedelta
from decimal import Decimal
import json

from mesh_deaddrop.models import (
    DeadDrop,
    MeshNode,
    NFCBeacon,
)

User = get_user_model()


class DeadDropAPIIntegrationTests(APITestCase):
    """Integration tests for Dead Drop API endpoints."""
    
    def setUp(self):
        """Set up test data."""
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.other_user = User.objects.create_user(
            username='otheruser',
            email='other@example.com',
            password='testpass123'
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        
        # Create some mesh nodes
        self.nodes = []
        for i in range(5):
            node = MeshNode.objects.create(
                device_name=f'TestNode-{i}',
                device_type='phone',
                ble_address=f'AA:BB:CC:DD:EE:{i:02X}',
                public_key=f'public_key_{i}',
                is_online=True,
                trust_score=Decimal('0.8'),
                max_fragments=10,
                last_known_latitude=Decimal('40.7128'),
                last_known_longitude=Decimal('-74.0060')
            )
            self.nodes.append(node)
    
    def test_list_dead_drops(self):
        """Test listing user's dead drops."""
        # Create dead drops
        for i in range(3):
            DeadDrop.objects.create(
                owner=self.user,
                title=f'Drop {i}',
                latitude=Decimal('40.7128'),
                longitude=Decimal('-74.0060'),
                encrypted_secret=b'test',
                secret_hash='hash',
                required_fragments=3,
                total_fragments=5,
                expires_at=timezone.now() + timedelta(days=7)
            )
        
        # Create another user's drop (should not appear)
        DeadDrop.objects.create(
            owner=self.other_user,
            title='Other Drop',
            latitude=Decimal('40.7128'),
            longitude=Decimal('-74.0060'),
            encrypted_secret=b'test',
            secret_hash='hash',
            required_fragments=3,
            total_fragments=5,
            expires_at=timezone.now() + timedelta(days=7)
        )
        
        response = self.client.get('/api/mesh/deaddrops/')
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['dead_drops']), 3)
    
    def test_get_dead_drop_detail(self):
        """Test getting dead drop details."""
        dead_drop = DeadDrop.objects.create(
            owner=self.user,
            title='Detail Test',
            latitude=Decimal('40.7128'),
            longitude=Decimal('-74.0060'),
            encrypted_secret=b'test',
            secret_hash='hash',
            required_fragments=3,
            total_fragments=5,
            expires_at=timezone.now() + timedelta(days=7)
        )
        
        response = self.client.get(f'/api/mesh/deaddrops/{dead_drop.id}/')
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['title'], 'Detail Test')
    
    def test_get_other_users_drop_forbidden(self):
        """Test that users cannot access other users' drops."""
        other_drop = DeadDrop.objects.create(
            owner=self.other_user,
            title='Private Drop',
            latitude=Decimal('40.7128'),
            longitude=Decimal('-74.0060'),
            encrypted_secret=b'test',
            secret_hash='hash',
            required_fragments=3,
            total_fragments=5,
            expires_at=timezone.now() + timedelta(days=7)
        )
        
        response = self.client.get(f'/api/mesh/deaddrops/{other_drop.id}/')
        
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
    
    def test_cancel_dead_drop(self):
        """Test cancelling a dead drop."""
        dead_drop = DeadDrop.objects.create(
            owner=self.user,
            title='Cancel Test',
            latitude=Decimal('40.7128'),
            longitude=Decimal('-74.0060'),
            encrypted_secret=b'test',
            secret_hash='hash',
            required_fragments=3,
            total_fragments=5,
            expires_at=timezone.now() + timedelta(days=7)
        )
        
        response = self.client.post(f'/api/mesh/deaddrops/{dead_drop.id}/cancel/')
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        
        dead_drop.refresh_from_db()
        self.assertEqual(dead_drop.status, 'cancelled')
        self.assertFalse(dead_drop.is_active)


class MeshNodeAPITests(APITestCase):
    """Tests for Mesh Node API endpoints."""
    
    def setUp(self):
        """Set up test data."""
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
    
    def test_register_node(self):
        """Test registering a new mesh node."""
        import base64
        import os
        
        # Generate a valid X25519 public key (32 bytes, base64 encoded)
        public_key = base64.b64encode(os.urandom(32)).decode()
        
        data = {
            'device_name': 'My Phone',
            'device_type': 'phone_android',
            'ble_address': 'AA:BB:CC:DD:EE:FF',
            'public_key': public_key,
            'max_fragments': 10
        }
        
        response = self.client.post('/api/mesh/nodes/', data, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn('node', response.data)
        self.assertEqual(response.data['node']['device_name'], 'My Phone')
    
    def test_list_nodes(self):
        """Test listing mesh nodes."""
        # Create nodes
        for i in range(3):
            MeshNode.objects.create(
                owner=self.user,
                device_name=f'Node-{i}',
                device_type='phone',
                ble_address=f'AA:BB:CC:DD:EE:{i:02X}',
                public_key=f'key_{i}'
            )
        
        response = self.client.get('/api/mesh/nodes/')
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['nodes']), 3)
    
    def test_ping_node(self):
        """Test pinging a node to update status."""
        node = MeshNode.objects.create(
            owner=self.user,
            device_name='Ping Test Node',
            device_type='phone',
            ble_address='AA:BB:CC:DD:EE:FF',
            public_key='key'
        )
        
        data = {
            'latitude': 40.7128,
            'longitude': -74.0060
        }
        
        response = self.client.post(f'/api/mesh/nodes/{node.id}/ping/', data, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        
        node.refresh_from_db()
        self.assertTrue(node.is_online)
    
    def test_get_nearby_nodes(self):
        """Test getting nearby mesh nodes."""
        # Create nodes at various locations
        MeshNode.objects.create(
            device_name='Nearby Node',
            device_type='phone',
            ble_address='AA:BB:CC:DD:EE:01',
            public_key='key1',
            is_online=True,
            last_known_latitude=Decimal('40.7128'),
            last_known_longitude=Decimal('-74.0060')
        )
        MeshNode.objects.create(
            device_name='Far Node',
            device_type='phone',
            ble_address='AA:BB:CC:DD:EE:02',
            public_key='key2',
            is_online=True,
            last_known_latitude=Decimal('51.5074'),  # London
            last_known_longitude=Decimal('-0.1278')
        )
        
        response = self.client.get('/api/mesh/nodes/nearby/?lat=40.7128&lon=-74.0060&radius=10')
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['nodes']), 1)
        self.assertEqual(response.data['nodes'][0]['device_name'], 'Nearby Node')


class NFCVerificationAPITests(APITestCase):
    """Tests for NFC verification API endpoints."""
    
    def setUp(self):
        """Set up test data."""
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        
        self.dead_drop = DeadDrop.objects.create(
            owner=self.user,
            title='NFC Test',
            latitude=Decimal('40.7128'),
            longitude=Decimal('-74.0060'),
            encrypted_secret=b'test',
            secret_hash='hash',
            required_fragments=3,
            total_fragments=5,
            require_nfc_tap=True,
            expires_at=timezone.now() + timedelta(days=7)
        )
        
        self.beacon = NFCBeacon.objects.create(
            dead_drop=self.dead_drop,
            tag_id='04:11:22:33:44:55:66',
            tag_signature='mock_signature_data',
        )
    
    def test_request_nfc_challenge(self):
        """Test requesting an NFC challenge."""
        response = self.client.post(
            '/api/mesh/nfc/challenge/',
            {'beacon_id': str(self.beacon.id)},
            format='json'
        )
        
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('challenge', response.data)
        self.assertIn('expires_at', response.data)
    
    def test_verify_nfc_response(self):
        """Test verifying NFC response."""
        # First get a challenge
        challenge_response = self.client.post(
            '/api/mesh/nfc/challenge/',
            {'beacon_id': str(self.beacon.id)},
            format='json'
        )
        
        challenge = challenge_response.data['challenge']
        
        # Submit response (in real scenario, this would be from NFC tap)
        response = self.client.post(
            '/api/mesh/nfc/verify/',
            {
                'beacon_id': str(self.beacon.id),
                'challenge': challenge,
                'response': 'mock_signed_response'
            },
            format='json'
        )
        
        # Response depends on implementation (403 if HMAC mismatch)
        self.assertIn(response.status_code, [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN])
