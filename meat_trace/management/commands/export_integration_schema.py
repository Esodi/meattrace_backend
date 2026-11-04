"""Write the integration-only OpenAPI schema to a file (used by the Mintlify docs site).

    python manage.py export_integration_schema                      # docs-site/openapi.json
    python manage.py export_integration_schema --server https://staging.example.com

The server list defaults to SITE_URL. Do not commit private hostnames: the repository is public.
"""
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.settings import patched_settings

from meat_trace.integration.portal import IntegrationSchemaView


class Command(BaseCommand):
    help = 'Export the integration-only OpenAPI schema (docs-site/openapi.json by default).'

    def add_arguments(self, parser):
        parser.add_argument('--file', default=str(Path(settings.BASE_DIR) / 'docs-site' / 'openapi.json'))
        parser.add_argument('--server', action='append', default=None,
                            help='Server URL to list in the schema (repeatable). Default: SITE_URL.')

    def handle(self, *args, **opts):
        with patched_settings(IntegrationSchemaView.custom_settings):
            schema = SchemaGenerator(urlconf=IntegrationSchemaView.urlconf).get_schema(request=None, public=True)
        schema['servers'] = [{'url': u.rstrip('/')} for u in (opts['server'] or [settings.SITE_URL])]
        path = Path(opts['file'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(schema, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        self.stdout.write(f'{len(schema["paths"])} paths written to {path}')
