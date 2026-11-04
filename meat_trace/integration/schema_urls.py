"""URL conf used only to generate the integration-only OpenAPI schema."""
from django.urls import include, path

urlpatterns = [
    path('api/v2/integration/', include('meat_trace.integration.urls')),
]
