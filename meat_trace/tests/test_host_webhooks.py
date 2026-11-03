"""Host integration, part 2: outbound webhooks, order-independent animal sync,
and re-keying existing production records to host ids."""
import csv
import hashlib
import hmac
import io
import json
import os
import tempfile
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from meat_trace.integration import webhooks
from meat_trace.models import (
    Animal, ExternalReference, ProcessingUnit, Product, Shop, WebhookEvent,
)
from meat_trace.tests.test_host_integration import BASE, KEY, HostIntegrationTests

SECRET = 'test-secret-key'
HOOK_URL = 'https://host.test/hooks/meattrace'


class _HostBase(APITestCase):
    seed_chain = HostIntegrationTests.seed_chain
    build_full_chain = HostIntegrationTests.build_full_chain

    def setUp(self):
        patcher = mock.patch('meat_trace.utils.geocoding_service.GeocodingService.geocode_and_save')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.credentials(HTTP_X_INTEGRATION_KEY=SECRET)

    def post(self, path, payload, **extra):
        return self.client.post(BASE + path, payload, format='json', **extra)


def _ok(status_code=200):
    response = mock.Mock()
    response.status_code = status_code
    return response


@override_settings(INTEGRATION_API_KEYS=KEY, INTEGRATION_WEBHOOK_URLS=f'hostapp={HOOK_URL}',
                   INTEGRATION_WEBHOOK_INLINE=False, INTEGRATION_WEBHOOK_SECRETS='')
class WebhookTests(_HostBase):
    def types(self):
        return list(WebhookEvent.objects.order_by('id').values_list('event_type', flat=True))

    # -- what gets queued ------------------------------------------------------

    def test_chain_events_are_queued_with_host_ids_and_no_customer_data(self):
        self.build_full_chain()
        types = self.types()
        for expected in ('animal.slaughtered', 'animal.transferred', 'product.created', 'product.sold'):
            self.assertIn(expected, types)
        self.assertLess(types.index('animal.slaughtered'), types.index('animal.transferred'))

        sold = WebhookEvent.objects.get(event_type='product.sold').payload
        self.assertEqual(sold['animal_id'], 'COW-2025-0001')
        self.assertEqual(sold['source'], 'hostapp')
        self.assertEqual(sold['data']['subtotal'], '60000.00')
        self.assertEqual(sold['data']['currency'], 'TZS')
        self.assertEqual(sold['data']['shop']['external_id'], 'SH-1')
        self.assertTrue(sold['links']['traceability'].endswith(
            '/api/v2/integration/animals/COW-2025-0001/traceability/'))
        self.assertNotIn('Asha', json.dumps(sold))
        self.assertNotIn('0712000000', json.dumps(sold))

        slaughtered = WebhookEvent.objects.get(event_type='animal.slaughtered').payload
        self.assertEqual(slaughtered['data']['slaughterhouse']['external_id'], 'U-AB')
        transferred = WebhookEvent.objects.get(event_type='animal.transferred').payload
        self.assertEqual(transferred['data']['processing_unit']['external_id'], 'PU-1')

    def test_receiving_and_rejecting_queue_events(self):
        self.seed_chain()
        animal = Animal.objects.get(animal_id='COW-2025-0001')
        unit = ProcessingUnit.objects.get(name='Dar Processing')
        processor = User.objects.get(username='hostapp_U-PR')
        animal.transferred_to, animal.transferred_at = unit, timezone.now()
        animal.save()
        animal.received_by, animal.received_at = processor, timezone.now()
        animal.save()
        animal.rejection_status, animal.rejection_reason_category = 'rejected', 'quality'
        animal.save()
        self.assertEqual(self.types(), ['animal.transferred', 'animal.received', 'animal.rejected'])
        received = WebhookEvent.objects.get(event_type='animal.received').payload['data']
        self.assertEqual(received['received_by']['external_id'], 'U-PR')

    def test_part_and_product_movements_queue_events(self):
        from meat_trace.models import SlaughterPart
        self.seed_chain()
        animal = Animal.objects.get(animal_id='COW-2025-0001')
        unit = ProcessingUnit.objects.get(name='Dar Processing')
        shop = Shop.objects.get(name='Kariakoo Butchery')
        processor = User.objects.get(username='hostapp_U-PR')
        part = SlaughterPart.objects.create(animal=animal, part_type='head', weight=Decimal('10'))
        part.transferred_to, part.transferred_at = unit, timezone.now()
        part.save()
        part.received_by, part.received_at = processor, timezone.now()
        part.save()
        product = Product.objects.create(processing_unit=unit, animal=animal, name='Mince', batch_number='B-2',
                                         quantity=Decimal('5'), weight=Decimal('5'))
        product.transferred_to, product.transferred_at = shop, timezone.now()
        product.save()
        product.received_by_shop, product.received_at = shop, timezone.now()
        product.save()
        self.assertEqual(self.types(), ['part.transferred', 'part.received', 'product.created',
                                        'product.transferred', 'product.received'])
        moved = WebhookEvent.objects.get(event_type='product.transferred').payload['data']
        self.assertEqual(moved['shop']['external_id'], 'SH-1')
        self.assertEqual(moved['product']['name'], 'Mince')

    def test_saving_without_a_transition_queues_nothing(self):
        self.seed_chain()
        animal = Animal.objects.get(animal_id='COW-2025-0001')
        animal.notes = 'edited'
        animal.save()
        self.assertEqual(self.types(), [])

    def test_locally_registered_animals_produce_no_events(self):
        self.seed_chain()
        local = Animal.objects.create(abbatoir=User.objects.get(username='ab1'), animal_id='LOCAL-9',
                                      species='cow', age=Decimal('5'))
        local.slaughtered = True
        local.save()
        self.assertEqual(self.types(), [])

    @override_settings(INTEGRATION_WEBHOOK_URLS='')
    def test_nothing_is_queued_without_a_configured_webhook(self):
        self.build_full_chain()
        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_rolled_back_change_leaves_no_event(self):
        self.seed_chain()
        animal = Animal.objects.get(animal_id='COW-2025-0001')
        try:
            with transaction.atomic():
                animal.slaughtered = True
                animal.save()
                raise RuntimeError('boom')
        except RuntimeError:
            pass
        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_a_webhook_failure_never_breaks_the_business_operation(self):
        self.seed_chain()
        with mock.patch('meat_trace.integration.signals.webhooks.emit', side_effect=RuntimeError('x')):
            res = self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(Animal.objects.get(animal_id='COW-2025-0001').slaughtered)

    @override_settings(INTEGRATION_WEBHOOK_INLINE=True)
    def test_inline_delivery_is_scheduled_after_commit(self):
        self.seed_chain()
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        self.assertEqual(len(callbacks), 1)

    # -- delivery --------------------------------------------------------------

    def test_delivery_is_signed_and_marks_the_event_delivered(self):
        self.seed_chain()
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        event = WebhookEvent.objects.get()
        with mock.patch('meat_trace.integration.webhooks.requests.post', return_value=_ok()) as post:
            self.assertEqual(webhooks.deliver_due(), (1, 0))
        args, kwargs = post.call_args
        self.assertEqual(args[0], HOOK_URL)
        headers = kwargs['headers']
        self.assertEqual(headers['X-MeatTrace-Event'], 'animal.slaughtered')
        self.assertEqual(headers['X-MeatTrace-Event-Id'], str(event.event_id))
        expected = hmac.new(SECRET.encode(), f"{headers['X-MeatTrace-Timestamp']}.".encode() + kwargs['data'],
                            hashlib.sha256).hexdigest()
        self.assertEqual(headers['X-MeatTrace-Signature'], f'v1={expected}')
        self.assertEqual(json.loads(kwargs['data'])['id'], str(event.event_id))
        self.assertFalse(kwargs['allow_redirects'])
        event.refresh_from_db()
        self.assertEqual((event.status, event.attempts, event.last_status_code),
                         (WebhookEvent.STATUS_DELIVERED, 1, 200))
        self.assertIsNotNone(event.delivered_at)

    @override_settings(INTEGRATION_WEBHOOK_SECRETS='hostapp=separate-signing-secret')
    def test_dedicated_signing_secret_wins_over_the_api_key(self):
        self.assertEqual(webhooks.endpoint('hostapp'), (HOOK_URL, 'separate-signing-secret'))

    def test_failures_back_off_then_succeed_and_exhaust(self):
        self.seed_chain()
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        event = WebhookEvent.objects.get()
        with mock.patch('meat_trace.integration.webhooks.requests.post', return_value=_ok(500)):
            self.assertEqual(webhooks.deliver_due(), (0, 1))
            self.assertEqual(webhooks.deliver_due(), (0, 0))  # not due yet: backing off
        event.refresh_from_db()
        self.assertEqual((event.status, event.attempts, event.last_error), ('pending', 1, 'HTTP 500'))
        self.assertGreater(event.next_attempt_at, timezone.now() + timedelta(seconds=30))

        WebhookEvent.objects.update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        with mock.patch('meat_trace.integration.webhooks.requests.post',
                        side_effect=requests.ConnectionError('https://host.test/hooks/meattrace?token=s3cret')):
            webhooks.deliver_due()
        event.refresh_from_db()
        self.assertEqual(event.last_error, 'ConnectionError')  # never stores the URL
        self.assertEqual(event.attempts, 2)

        WebhookEvent.objects.update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        with mock.patch('meat_trace.integration.webhooks.requests.post', return_value=_ok(204)):
            self.assertEqual(webhooks.deliver_due(), (1, 0))
        event.refresh_from_db()
        self.assertEqual((event.status, event.attempts), ('delivered', 3))

    @override_settings(INTEGRATION_WEBHOOK_MAX_ATTEMPTS=2)
    def test_event_fails_for_good_after_max_attempts(self):
        self.seed_chain()
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        with mock.patch('meat_trace.integration.webhooks.requests.post', return_value=_ok(503)):
            webhooks.deliver_due()
            WebhookEvent.objects.update(next_attempt_at=timezone.now() - timedelta(seconds=1))
            webhooks.deliver_due()
        self.assertEqual(WebhookEvent.objects.get().status, WebhookEvent.STATUS_FAILED)

    def test_command_delivers_and_can_retry_failed_events(self):
        self.seed_chain()
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        WebhookEvent.objects.update(status=WebhookEvent.STATUS_FAILED, attempts=8)
        out = io.StringIO()
        with mock.patch('meat_trace.integration.webhooks.requests.post', return_value=_ok()):
            call_command('deliver_webhooks', '--retry-failed', stdout=out)
        self.assertIn('1 delivered', out.getvalue())
        self.assertEqual(WebhookEvent.objects.get().status, 'delivered')

    # -- API -------------------------------------------------------------------

    def test_ping_delivers_a_signed_test_event(self):
        with mock.patch('meat_trace.integration.webhooks.requests.post', return_value=_ok()) as post:
            body = self.post('webhooks/ping/', {}).json()
        self.assertEqual((body['event_type'], body['status']), ('webhook.ping', 'delivered'))
        self.assertEqual(post.call_count, 1)

    @override_settings(INTEGRATION_WEBHOOK_URLS='')
    def test_ping_without_configuration_is_a_clear_error(self):
        res = self.post('webhooks/ping/', {})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()['code'], 'webhook_not_configured')

    def test_log_filters_and_redeliver(self):
        self.seed_chain()
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        event = WebhookEvent.objects.get()
        listing = self.client.get(BASE + 'webhooks/?status=pending&animal_id=COW-2025-0001').json()
        self.assertEqual([e['event_id'] for e in listing['results']], [str(event.event_id)])
        self.assertEqual(self.client.get(BASE + 'webhooks/?status=delivered').json()['results'], [])

        with mock.patch('meat_trace.integration.webhooks.requests.post', return_value=_ok()):
            body = self.post(f'webhooks/{event.event_id}/redeliver/', {}).json()
            self.assertEqual(body['status'], 'delivered')
            # delivered events can be replayed too
            self.assertEqual(self.post(f'webhooks/{event.event_id}/redeliver/', {}).json()['attempts'], 1)
        self.assertEqual(self.post('webhooks/00000000-0000-0000-0000-000000000000/redeliver/', {}).status_code, 404)

    def test_status_reports_webhook_state(self):
        self.seed_chain()
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        self.assertEqual(self.client.get(BASE + 'status/').json()['webhook'],
                         {'configured': True, 'pending': 1, 'failed': 0})

    def test_events_are_only_visible_to_their_own_host(self):
        self.seed_chain()
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        with override_settings(INTEGRATION_API_KEYS=f'{KEY},other=other-secret'):
            self.client.credentials(HTTP_X_INTEGRATION_KEY='other-secret')
            self.assertEqual(self.client.get(BASE + 'webhooks/').json()['results'], [])


@override_settings(INTEGRATION_API_KEYS=KEY, INTEGRATION_WEBHOOK_URLS='')
class AnimalSyncOrderTests(_HostBase):
    def test_animal_can_be_pushed_from_birth_without_a_slaughterhouse(self):
        body = self.post('animals/sync/', {'external_id': 'CALF-1', 'species': 'cow',
                                           'birth_date': '2026-09-01'}).json()
        result = body['results'][0]
        self.assertEqual((result['status'], result['unassigned']), ('created', True))
        animal = Animal.objects.get(animal_id='CALF-1')
        self.assertEqual(animal.abbatoir.username, 'svc_hostapp')
        report = self.client.get(BASE + 'animals/CALF-1/traceability/').json()
        self.assertIsNone(report['animal']['slaughterhouse_operator'])

    def test_unassigned_animal_is_hidden_from_slaughterhouses_until_assigned(self):
        self.post('users/sync/', {'external_id': 'U-AB', 'role': 'abbatoir'})
        self.post('animals/sync/', {'external_id': 'CALF-1', 'species': 'cow'})
        as_ab = dict(HTTP_X_INTEGRATION_KEY=SECRET, HTTP_X_ACT_AS_USER='U-AB')
        self.client.credentials(**as_ab)
        self.assertEqual(self.client.get(BASE + 'animals/CALF-1/').status_code, 404)

        self.client.credentials(HTTP_X_INTEGRATION_KEY=SECRET)
        result = self.post('animals/sync/', {'external_id': 'CALF-1', 'abbatoir_external_id': 'U-AB'}).json()
        self.assertEqual(result['results'][0]['status'], 'updated')
        self.assertFalse(result['results'][0]['unassigned'])
        self.client.credentials(**as_ab)
        self.assertEqual(self.client.get(BASE + 'animals/CALF-1/').status_code, 200)

    def test_animal_may_reference_a_user_that_has_not_been_synced_yet(self):
        body = self.post('animals/sync/', {'external_id': 'COW-7', 'species': 'cow',
                                           'abbatoir_external_id': 'U-LATE'}).json()
        result = body['results'][0]
        self.assertEqual((result['status'], result['placeholder_users']), ('created', ['U-LATE']))
        placeholder = User.objects.get(pk=ExternalReference.objects.get(external_id='U-LATE').local_id)
        self.assertEqual(placeholder.profile.role, 'Abbatoir')
        self.assertFalse(placeholder.has_usable_password())

        # The real user sync fills the same account in rather than duplicating it.
        users = self.post('users/sync/', {'external_id': 'U-LATE', 'role': 'abbatoir',
                                          'first_name': 'Juma', 'email': 'juma@example.com'}).json()
        self.assertEqual(users['results'][0]['status'], 'updated')
        self.assertEqual(users['results'][0]['local_id'], placeholder.pk)
        placeholder.refresh_from_db()
        self.assertEqual((placeholder.first_name, placeholder.email), ('Juma', 'juma@example.com'))
        self.assertEqual(Animal.objects.get(animal_id='COW-7').abbatoir_id, placeholder.pk)
        # and a second animal for the same id does not recreate it
        again = self.post('animals/sync/', {'external_id': 'COW-8', 'species': 'cow',
                                            'abbatoir_external_id': 'U-LATE'}).json()
        self.assertNotIn('placeholder_users', again['results'][0])

    def test_species_is_still_required_the_first_time(self):
        body = self.post('animals/sync/', {'external_id': 'COW-9'}).json()
        self.assertEqual(body['results'][0]['status'], 'error')

    def test_placeholder_username_clash_is_an_error_not_a_crash(self):
        User.objects.create_user('hostapp_U-X', password='x')
        body = self.post('animals/sync/', {'external_id': 'COW-9', 'species': 'cow',
                                           'abbatoir_external_id': 'U-X'}).json()
        self.assertEqual(body['results'][0]['status'], 'error')
        self.assertFalse(Animal.objects.filter(animal_id='COW-9').exists())


@override_settings(INTEGRATION_API_KEYS=KEY, INTEGRATION_WEBHOOK_URLS='')
class ImportHostIdsTests(_HostBase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user('legacy_ab', password='x')
        self.owner.profile.role = 'Abbatoir'
        self.owner.profile.save()
        self.unit = ProcessingUnit.objects.create(name='Legacy Unit')
        self.shop = Shop.objects.create(name='Legacy Shop')
        for aid in ('OLD-1', 'OLD-2'):
            Animal.objects.create(abbatoir=self.owner, animal_id=aid, species='cow', age=Decimal('20'),
                                  live_weight=Decimal('300'))
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def write(self, name, rows):
        with open(os.path.join(self.dir.name, name), 'w', newline='', encoding='utf-8') as fh:
            writer = csv.writer(fh)
            writer.writerow(['local', 'external_id'])
            writer.writerows(rows)

    def run_import(self, *extra):
        out = io.StringIO()
        call_command('import_host_ids', '--source', 'hostapp', '--dir', self.dir.name, *extra,
                     stdout=out, stderr=io.StringIO())
        return out.getvalue()

    def test_template_lists_only_records_without_a_host_id(self):
        ExternalReference.objects.create(source='hostapp', kind='shop', external_id='SH-1', local_id=self.shop.pk)
        out = io.StringIO()
        call_command('import_host_ids', '--source', 'hostapp', '--template', self.dir.name, stdout=out)
        with open(os.path.join(self.dir.name, 'animals.csv'), encoding='utf-8') as fh:
            self.assertEqual([r['local'] for r in csv.DictReader(fh)], ['OLD-1', 'OLD-2'])
        with open(os.path.join(self.dir.name, 'shops.csv'), encoding='utf-8') as fh:
            self.assertEqual(list(csv.DictReader(fh)), [])
        with open(os.path.join(self.dir.name, 'users.csv'), encoding='utf-8') as fh:
            self.assertIn('legacy_ab', [r['local'] for r in csv.DictReader(fh)])

    def test_import_rekeys_records_and_later_syncs_update_them(self):
        self.write('users.csv', [['legacy_ab', 'U-AB']])
        self.write('processing_units.csv', [['Legacy Unit', 'PU-1']])
        self.write('shops.csv', [[str(self.shop.pk), 'SH-1']])
        self.write('animals.csv', [['OLD-1', 'COW-2020-0001'], ['OLD-2', '']])  # blank = skipped
        self.assertIn('Done.', self.run_import())

        animal = Animal.objects.get(pk=Animal.objects.get(animal_id='COW-2020-0001').pk)
        self.assertEqual(animal.external_source, 'hostapp')
        self.assertEqual(animal.abbatoir, self.owner)
        self.assertTrue(Animal.objects.filter(animal_id='OLD-2', external_source='').exists())
        refs = {(r.kind, r.external_id): r.local_id for r in ExternalReference.objects.filter(source='hostapp')}
        self.assertEqual(refs[('user', 'U-AB')], self.owner.pk)
        self.assertEqual(refs[('processing_unit', 'PU-1')], self.unit.pk)
        self.assertEqual(refs[('shop', 'SH-1')], self.shop.pk)

        # the host's regular syncs now update these records instead of clashing
        res = self.post('animals/sync/', {'external_id': 'COW-2020-0001', 'breed': 'Boran'}).json()
        self.assertEqual(res['results'][0]['status'], 'updated')
        self.assertEqual(self.post('users/sync/', {'external_id': 'U-AB', 'role': 'abbatoir',
                                                   'username': 'legacy_ab'}).json()['results'][0]['local_id'],
                         self.owner.pk)
        self.assertEqual(self.post('organizations/sync/', {'kind': 'shop', 'external_id': 'SH-1',
                                                           'name': 'Legacy Shop'}).json()['results'][0]['local_id'],
                         self.shop.pk)

    def test_keeping_the_same_id_just_marks_the_animal_as_host_owned(self):
        self.write('animals.csv', [['OLD-1', 'OLD-1']])
        self.run_import()
        self.assertEqual(Animal.objects.get(animal_id='OLD-1').external_source, 'hostapp')

    def test_dry_run_changes_nothing(self):
        self.write('animals.csv', [['OLD-1', 'COW-1']])
        self.assertIn('Dry run', self.run_import('--dry-run'))
        self.assertTrue(Animal.objects.filter(animal_id='OLD-1', external_source='').exists())

    def test_any_problem_aborts_the_whole_import(self):
        self.write('users.csv', [['legacy_ab', 'U-AB']])
        self.write('animals.csv', [['OLD-1', 'COW-1'], ['OLD-2', 'COW-1'], ['NOPE', 'COW-3'], ['OLD-2', 'OLD-1']])
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertFalse(ExternalReference.objects.exists())
        self.assertEqual(Animal.objects.filter(external_source='hostapp').count(), 0)
        self.assertTrue(Animal.objects.filter(animal_id='OLD-1').exists())

    def test_rerunning_is_safe_and_conflicting_links_are_refused(self):
        self.write('animals.csv', [['OLD-1', 'COW-1']])
        self.run_import()
        self.assertIn('1 already linked', self.run_import())
        self.write('animals.csv', [['COW-1', 'COW-OTHER']])
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertTrue(Animal.objects.filter(animal_id='COW-1').exists())
