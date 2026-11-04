from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import portal, views

router = SimpleRouter()
router.register(r'animals', views.ExternalAnimalViewSet, basename='integration-animals')

# Explicit routes come first: the router's animals/<animal_id>/ would otherwise
# swallow animals/sync/.
urlpatterns = [
    # Public developer portal (no key needed to read it)
    path('docs/', portal.portal, name='integration-portal'),
    path('docs/guide.md', portal.guide, name='integration-portal-guide'),
    path('docs/walkthrough.json', portal.walkthrough, name='integration-portal-walkthrough'),
    path('docs/events.json', portal.events, name='integration-portal-events'),
    path('docs/openapi.json', portal.IntegrationSchemaView.as_view(), name='integration-schema'),
    path('status/', views.IntegrationStatusView.as_view(), name='integration-status'),
    path('auth/token/', views.TokenView.as_view(), name='integration-token'),
    path('references/', views.ReferenceLookupView.as_view(), name='integration-references'),
    path('organizations/sync/', views.OrganizationSyncView.as_view(), name='integration-organizations-sync'),
    path('users/sync/', views.UserSyncView.as_view(), name='integration-users-sync'),
    path('animals/sync/', views.AnimalSyncView.as_view(), name='integration-animals-sync'),
    path('webhooks/', views.WebhookEventListView.as_view(), name='integration-webhooks'),
    path('webhooks/ping/', views.WebhookPingView.as_view(), name='integration-webhooks-ping'),
    path('webhooks/<uuid:event_id>/redeliver/', views.WebhookRedeliverView.as_view(),
         name='integration-webhooks-redeliver'),
    path('', include(router.urls)),
]
