"""The interactive integration portal: a public, self-contained developer page plus the
small JSON/markdown resources it loads. Nothing here needs authentication; the page
asks the developer for their integration key and sends it with every test call."""
from pathlib import Path

from django.conf import settings
from django.http import Http404, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from django.views.decorators.http import require_GET
from drf_spectacular.views import SpectacularJSONAPIView

from . import portal_content

PAGE = Path(__file__).resolve().parent / 'portal' / 'index.html'
GUIDE = Path(settings.BASE_DIR) / 'docs' / 'INTEGRATION.md'


def _no_cache(response):
    response['Cache-Control'] = 'no-cache'
    return response


@require_GET
def portal(request):
    return _no_cache(HttpResponse(PAGE.read_text(encoding='utf-8'), content_type='text/html; charset=utf-8'))


@require_GET
def guide(request):
    if not GUIDE.exists():
        raise Http404('Guide not found')
    return _no_cache(HttpResponse(GUIDE.read_text(encoding='utf-8'), content_type='text/markdown; charset=utf-8'))


@require_GET
def walkthrough(request):
    return _no_cache(JsonResponse(portal_content.WALKTHROUGH, safe=False))


@require_GET
def events(request):
    return _no_cache(JsonResponse(portal_content.events_catalog(), safe=False))


@method_decorator(cache_page(300), name='get')  # generating the schema takes a couple of seconds
class IntegrationSchemaView(SpectacularJSONAPIView):
    """OpenAPI schema limited to /api/v2/integration/ (the full API stays at /api/schema/)."""
    urlconf = 'meat_trace.integration.schema_urls'
    custom_settings = {
        'TITLE': 'MeatTrace Integration API',
        'DESCRIPTION': 'Server-to-server API for the host app. Authenticate with the X-Integration-Key '
                       'header; add X-Act-As-User to run a call as one of your synced users.',
        'SCHEMA_PATH_PREFIX': '/api/v2/integration/',
        'SERVERS': [],
    }
