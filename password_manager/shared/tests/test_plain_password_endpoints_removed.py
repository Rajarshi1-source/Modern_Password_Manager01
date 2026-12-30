"""Endpoints that took a password, key or search term in the clear stay removed."""

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase


class PlainPasswordEndpointsRemovedTest(APITestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username='u', email='u@example.com', password='testpass123')
        self.client.force_authenticate(user=user)

    def test_removed_endpoints_are_gone(self):
        for path in (
            'adversarial/analyze-raw/',
            'fhe/encrypt/', 'fhe/strength-check/', 'fhe/batch-strength/', 'fhe/search/',
            'performance/crypto/generate-key/', 'performance/crypto/derive-key/',
            'performance/crypto/test/',
        ):
            with self.subTest(path):
                response = self.client.post(f'/api/{path}', {'password': 'x'}, format='json')
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_neighbouring_fhe_endpoints_still_work(self):
        for path in ('fhe/status/', 'fhe/keys/', 'fhe/metrics/'):
            with self.subTest(path):
                self.assertEqual(self.client.get(f'/api/{path}').status_code, status.HTTP_200_OK)
