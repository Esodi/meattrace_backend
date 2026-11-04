"""The interactive integration portal: public resources, the integration-only OpenAPI
schema, and (most importantly) that the guided walkthrough it serves really works
against the API, and that its webhook samples match the events MeatTrace sends."""
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import override_settings
from rest_framework.test import APITestCase

from meat_trace.integration import portal_content, webhooks
from meat_trace.models import WebhookEvent

KEY = 'hostapp=test-secret-key'
DOCS = '/api/v2/integration/docs/'


@override_settings(INTEGRATION_API_KEYS=KEY, INTEGRATION_WEBHOOK_URLS='hostapp=https://host.test/hook',
                   INTEGRATION_WEBHOOK_INLINE=False)
class PortalTests(APITestCase):
    def setUp(self):
        patcher = mock.patch('meat_trace.utils.geocoding_service.GeocodingService.geocode_and_save')
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- public resources ------------------------------------------------------

    def test_portal_and_resources_are_public(self):
        page = self.client.get(DOCS)
        self.assertEqual(page.status_code, 200)
        self.assertIn('text/html', page['Content-Type'])
        body = page.content.decode()
        for needle in ('Integration portal', 'Guided walkthrough', 'API reference', 'Webhooks lab', 'X-Integration-Key'):
            self.assertIn(needle, body)
        guide = self.client.get(DOCS + 'guide.md')
        self.assertEqual(guide.status_code, 200)
        self.assertIn('Host App Integration Guide', guide.content.decode())

    def test_walkthrough_definition_is_well_formed(self):
        steps = self.client.get(DOCS + 'walkthrough.json').json()
        ids = [s['id'] for s in steps]
        self.assertEqual(len(ids), len(set(ids)))
        for s in steps:
            self.assertIn(s['method'], ('GET', 'POST', 'PATCH'))
            self.assertTrue(s['path'].startswith('/api/v2/'))
        # every variable a step uses is saved by an earlier step
        known = {'run'}
        for s in steps:
            used = set(portal_content._PLAIN.findall(json.dumps(s.get('body', '')) + s['path'] + s.get('act_as', '')))
            self.assertLessEqual(used, known, s['id'])
            known |= set(s.get('save', {}))

    def test_event_catalog_covers_every_event_type(self):
        catalog = self.client.get(DOCS + 'events.json').json()
        self.assertEqual({e['type'] for e in catalog}, set(webhooks.EVENT_TYPES))
        for e in catalog:
            self.assertEqual(e['payload']['type'], e['type'])

    def test_integration_schema_is_limited_to_the_integration_api(self):
        res = self.client.get(DOCS + 'openapi.json')
        self.assertEqual(res.status_code, 200)
        paths = res.json()['paths']
        self.assertTrue(paths)
        self.assertTrue(all(p.startswith('/api/v2/integration/') for p in paths), list(paths))
        for expected in ('animals/sync/', 'users/sync/', 'organizations/sync/', 'webhooks/', 'status/',
                         'animals/{animal_id}/traceability/'):
            self.assertIn('/api/v2/integration/' + expected, paths)
        self.assertFalse([p for p in paths if '/docs/' in p])

    # -- the walkthrough really works -------------------------------------------

    def run_walkthrough(self):
        variables = {'run': 'T3ST1'}
        results = {}
        for step in portal_content.WALKTHROUGH:
            headers = {'HTTP_X_INTEGRATION_KEY': 'test-secret-key'}
            if step.get('act_as'):
                headers['HTTP_X_ACT_AS_USER'] = portal_content.resolve(step['act_as'], variables)
            self.client.credentials(**headers)
            path = portal_content.resolve(step['path'], variables)
            body = None
            if 'body' in step:
                body = json.loads(portal_content.resolve(json.dumps(step['body']), variables))
            res = getattr(self.client, step['method'].lower())(path, body, format='json')
            self.assertLess(res.status_code, 300, f"{step['id']}: {res.status_code} {res.content[:300]}")
            if step.get('type') != 'blob':
                data = res.json()
                if isinstance(data, dict) and 'results' in data and 'summary' in data:
                    self.assertEqual(data['summary']['error'], 0, f"{step['id']}: {data}")
                for name, dotted in step.get('save', {}).items():
                    variables[name] = portal_content.extract(data, dotted)
                results[step['id']] = data
            else:
                self.assertIn(step['mime'], res['Content-Type'])
                results[step['id']] = res
        return results

    def test_every_walkthrough_step_succeeds_and_report_covers_the_chain(self):
        results = self.run_walkthrough()
        report = results['report']
        stages = [e['stage'] for e in report['timeline']]
        for expected in ('Birth', 'Vaccination', 'Slaughter', 'Transfer to processing unit', 'Product created',
                         'Sold to consumer'):
            self.assertIn(expected, stages)
        self.assertEqual(report['summary']['sales'], 1)
        self.assertEqual(report['animal']['animal_id'], 'COW-T3ST1')
        self.assertEqual(report['pre_slaughter']['host_data']['farm'], 'Mwanga Ranch')

    def test_syncing_twice_with_the_same_run_id_is_harmless(self):
        """Re-running the first steps of the walkthrough only updates what is there."""
        self.run_walkthrough()
        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key')
        for step in portal_content.WALKTHROUGH[1:4]:
            body = json.loads(portal_content.resolve(json.dumps(step['body']), {'run': 'T3ST1'}))
            data = self.client.post(step['path'], body, format='json').json()
            self.assertEqual(data['summary']['error'], 0)
            self.assertEqual(data['summary']['created'], 0, step['id'])

    def test_webhook_samples_match_the_events_really_sent(self):
        self.run_walkthrough()
        samples = {e['type']: e['payload'] for e in portal_content.events_catalog()}
        produced = {}
        for event in WebhookEvent.objects.all():
            produced.setdefault(event.event_type, event.payload)
        # the walkthrough moves a whole animal, so the part.* events do not occur here
        expected = {'animal.slaughtered', 'animal.transferred', 'animal.received', 'product.created',
                    'product.transferred', 'product.received', 'product.sold'}
        self.assertLessEqual(expected, set(produced))
        for etype in expected:
            real, sample = produced[etype], samples[etype]
            self.assertEqual(set(real), set(sample), etype)                       # envelope keys
            self.assertEqual(set(real['data']), set(sample['data']), etype)        # data keys
            self.assertEqual(set(real['links']), set(sample['links']), etype)

    def test_schema_export_command_writes_the_integration_schema_for_docs_sites(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'openapi.json'
            call_command('export_integration_schema', '--file', str(target), '--server', 'https://api.example.com/')
            schema = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual(schema['servers'], [{'url': 'https://api.example.com'}])
        self.assertTrue(all(p.startswith('/api/v2/integration/') for p in schema['paths']))
        self.assertIn('/api/v2/integration/animals/sync/', schema['paths'])
