"""
FHE Service URL Configuration
"""

from django.urls import path
from . import views

app_name = 'fhe_service'

urlpatterns = [
    # Key management endpoints
    path('keys/generate/', views.generate_keys, name='generate-keys'),
    path('keys/', views.get_keys, name='get-keys'),
    
    # Status and metrics endpoints
    path('status/', views.fhe_status, name='status'),
    path('metrics/', views.fhe_metrics, name='metrics'),
]

