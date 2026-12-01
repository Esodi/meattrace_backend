"""Host-app integration: key auth, sync, host-id animal API, JWT minting, report."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from meat_trace.models import (
    Animal, CarcassMeasurement, ExternalReference, Product, ProcessingUnit, Sale, SaleItem, Shop,
)

KEY = 'hostapp=test-secret-key'
BASE = '/api/v2/integration/'


@override_settings(INTEGRATION_API_KEYS=KEY, HOST_MANAGED_IDENTITY=False)
class HostIntegrationTests(APITestCase):
    def setUp(self):
        # Sync would otherwise try to geocode addresses over the network.
        patcher = mock.patch('meat_trace.utils.geocoding_service.GeocodingService.geocode_and_save')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key')

    # -- helpers -------------------------------------------------------------

    def post(self, path, payload, **extra):
        return self.client.post(BASE + path, payload, format='json', **extra)

    def seed_chain(self):
        """unit + shop + abbatoir/processor/shop owner/admin + one animal, all via the API."""
        self.post('organizations/sync/', [
            {'kind': 'processing_unit', 'external_id': 'PU-1', 'name': 'Dar Processing',
             'latitude': '-6.8', 'longitude': '39.2'},
            {'kind': 'shop', 'external_id': 'SH-1', 'name': 'Kariakoo Butchery',
             'latitude': '-6.81', 'longitude': '39.27'},
        ])
        self.post('users/sync/', [
            {'external_id': 'U-AB', 'role': 'abbatoir', 'username': 'ab1'},
            {'external_id': 'U-PR', 'role': 'processing_unit', 'processing_unit_external_id': 'PU-1'},
            {'external_id': 'U-SH', 'role': 'shop', 'shop_external_id': 'SH-1'},
            {'external_id': 'U-AD', 'role': 'admin'},
        ])
        return self.post('animals/sync/', {
            'external_id': 'COW-2025-0001', 'abbatoir_external_id': 'U-AB', 'species': 'cow',
            'gender': 'female', 'breed': 'Boran', 'birth_date': '2024-01-15', 'live_weight': '420.00',
            'host_data': {
                'farm': 'Mwanga Ranch', 'dam_id': 'COW-2019-0042',
                'events': [{'type': 'vaccination', 'date': '2025-03-01', 'description': 'FMD booster'}],
            },
        })

    # -- authentication ------------------------------------------------------

    def test_missing_or_wrong_key_is_rejected(self):
        self.client.credentials()
        self.assertEqual(self.client.get(BASE + 'status/').status_code, status.HTTP_401_UNAUTHORIZED)
        self.client.credentials(HTTP_X_INTEGRATION_KEY='nope')
        self.assertEqual(self.client.get(BASE + 'status/').status_code, status.HTTP_401_UNAUTHORIZED)

    @override_settings(INTEGRATION_API_KEYS='')
    def test_disabled_when_no_keys_configured(self):
        self.assertEqual(self.client.get(BASE + 'status/').status_code, status.HTTP_401_UNAUTHORIZED)

    def test_status_reports_source_and_counts(self):
        self.seed_chain()
        body = self.client.get(BASE + 'status/').json()
        self.assertEqual(body['source'], 'hostapp')
        self.assertEqual(body['counts'], {'users': 4, 'processing_units': 1, 'shops': 1, 'animals': 1})

    def test_sync_endpoints_are_host_only(self):
        user = User.objects.create_user('plain', password='x')
        self.client.credentials()
        self.client.force_authenticate(user)
        self.assertEqual(self.post('users/sync/', []).status_code, status.HTTP_403_FORBIDDEN)

    # -- sync ----------------------------------------------------------------

    def test_sync_is_idempotent_and_reports_changes(self):
        first = self.seed_chain().json()
        self.assertEqual(first['results'][0]['status'], 'created')
        self.assertEqual(first['results'][0]['animal_id'], 'COW-2025-0001')

        again = self.post('animals/sync/', {
            'external_id': 'COW-2025-0001', 'abbatoir_external_id': 'U-AB', 'species': 'cow',
            'gender': 'female', 'breed': 'Boran', 'birth_date': '2024-01-15', 'live_weight': '420.00',
            'host_data': {'farm': 'Mwanga Ranch', 'dam_id': 'COW-2019-0042', 'events': [
                {'type': 'vaccination', 'date': '2025-03-01', 'description': 'FMD booster'}]},
        }).json()
        self.assertEqual(again['results'][0]['status'], 'unchanged')
        self.assertEqual(Animal.objects.filter(animal_id='COW-2025-0001').count(), 1)

        changed = self.post('animals/sync/', {'external_id': 'COW-2025-0001', 'breed': 'Zebu'}).json()
        self.assertEqual(changed['results'][0]['status'], 'updated')
        self.assertEqual(Animal.objects.get(animal_id='COW-2025-0001').breed, 'Zebu')

    def test_user_roles_memberships_and_unusable_password(self):
        self.seed_chain()
        pr = User.objects.get(pk=ExternalReference.objects.get(kind='user', external_id='U-PR').local_id)
        self.assertEqual(pr.profile.role, 'Processor')
        self.assertFalse(pr.has_usable_password())
        self.assertTrue(pr.processing_unit_memberships.filter(is_active=True).exists())
        admin = User.objects.get(pk=ExternalReference.objects.get(kind='user', external_id='U-AD').local_id)
        self.assertEqual(admin.profile.role, 'Admin')
        self.assertTrue(admin.is_staff)
        self.assertEqual(pr.username, 'hostapp_U-PR')

    def test_membership_roles_follow_the_organisation_kind(self):
        self.seed_chain()
        body = self.post('users/sync/', [
            {'external_id': 'U-SALES', 'role': 'shop', 'shop_external_id': 'SH-1', 'membership_role': 'salesperson'},
            {'external_id': 'U-QC', 'role': 'processing_unit', 'processing_unit_external_id': 'PU-1', 'membership_role': 'quality_control'},
            {'external_id': 'U-BADSHOP', 'role': 'shop', 'shop_external_id': 'SH-1', 'membership_role': 'supervisor'},
            {'external_id': 'U-BADUNIT', 'role': 'processing_unit', 'processing_unit_external_id': 'PU-1', 'membership_role': 'cashier'},
        ]).json()
        self.assertEqual([r['status'] for r in body['results']], ['created', 'created', 'error', 'error'])
        sales = User.objects.get(pk=ExternalReference.objects.get(kind='user', external_id='U-SALES').local_id)
        self.assertEqual(sales.shop_memberships.get().role, 'salesperson')
        qc = User.objects.get(pk=ExternalReference.objects.get(kind='user', external_id='U-QC').local_id)
        self.assertEqual(qc.processing_unit_memberships.get().role, 'quality_control')

    def test_one_bad_item_does_not_sink_the_batch(self):
        self.seed_chain()
        body = self.post('animals/sync/', [
            {'external_id': 'A-GOOD', 'abbatoir_external_id': 'U-AB', 'species': 'pig'},
            {'external_id': 'A-NOSPECIES', 'abbatoir_external_id': 'U-AB'},
            {'external_id': 'A-BADSPECIES', 'abbatoir_external_id': 'U-AB', 'species': 'dragon'},
        ]).json()
        self.assertEqual([r['status'] for r in body['results']], ['created', 'error', 'error'])
        self.assertEqual(body['summary'], {'created': 1, 'updated': 0, 'unchanged': 0, 'error': 2})
        self.assertFalse(Animal.objects.filter(animal_id='A-NOSPECIES').exists())

    def test_cannot_hijack_a_locally_registered_animal(self):
        self.seed_chain()
        local_owner = User.objects.get(username='ab1')
        Animal.objects.create(abbatoir=local_owner, animal_id='LOCAL-1', species='cow', age=Decimal('10'))
        body = self.post('animals/sync/', {'external_id': 'LOCAL-1', 'breed': 'x'}).json()
        self.assertEqual(body['results'][0]['status'], 'error')

    def test_username_collision_with_local_account_is_an_error(self):
        User.objects.create_user('taken', password='x')
        body = self.post('users/sync/', {'external_id': 'U-1', 'role': 'abbatoir', 'username': 'taken'}).json()
        self.assertEqual(body['results'][0]['status'], 'error')

    def test_slaughtered_animal_keeps_locked_fields(self):
        self.seed_chain()
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        body = self.post('animals/sync/', {
            'external_id': 'COW-2025-0001', 'live_weight': '1.00', 'species': 'pig',
            'host_data': {'farm': 'Corrected Farm'}}).json()
        animal = Animal.objects.get(animal_id='COW-2025-0001')
        self.assertEqual(animal.live_weight, Decimal('420.00'))
        self.assertEqual(animal.species, 'cow')
        self.assertEqual(animal.host_data, {'farm': 'Corrected Farm'})
        self.assertEqual(sorted(body['results'][0]['ignored_fields']), ['live_weight', 'species'])

    # -- host-id animal API --------------------------------------------------

    def test_animals_are_addressable_by_host_id_and_cannot_be_created_or_deleted(self):
        self.seed_chain()
        res = self.client.get(BASE + 'animals/COW-2025-0001/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['animal_id'], 'COW-2025-0001')
        self.assertEqual(self.client.post(BASE + 'animals/', {}, format='json').status_code, 405)
        self.assertEqual(self.client.delete(BASE + 'animals/COW-2025-0001/').status_code, 405)

    def test_slaughter_by_host_id(self):
        self.seed_chain()
        res = self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(Animal.objects.get(animal_id='COW-2025-0001').slaughtered)

    # -- act-as and token minting -------------------------------------------

    def test_act_as_applies_that_users_role_rules(self):
        self.seed_chain()
        other_owner = User.objects.create_user('other', password='x')
        Animal.objects.create(abbatoir=other_owner, animal_id='NOT-MINE', species='cow', age=Decimal('5'))

        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key', HTTP_X_ACT_AS_USER='U-AB')
        ids = [a['animal_id'] for a in self.client.get('/api/v2/animals/').json()['results']]
        self.assertEqual(ids, ['COW-2025-0001'])

        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key', HTTP_X_ACT_AS_USER='U-GHOST')
        self.assertEqual(self.client.get('/api/v2/animals/').status_code, 401)

    def test_minted_token_works_on_existing_endpoints(self):
        self.seed_chain()
        res = self.post('auth/token/', {'external_user_id': 'U-AB'})
        self.assertEqual(res.status_code, 200, res.content)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + res.json()['access'])
        me = self.client.get('/api/v2/auth/me/').json()['profile']
        self.assertEqual(me['role'], 'Abbatoir')
        self.assertEqual(me['username'], 'ab1')

    def test_token_for_unknown_or_inactive_user(self):
        self.seed_chain()
        self.assertEqual(self.post('auth/token/', {'external_user_id': 'U-GHOST'}).status_code, 404)
        self.post('users/sync/', {'external_id': 'U-AB', 'role': 'abbatoir', 'is_active': False})
        self.assertEqual(self.post('auth/token/', {'external_user_id': 'U-AB'}).status_code, 403)

    # -- host-managed identity -----------------------------------------------

    @override_settings(HOST_MANAGED_IDENTITY=True)
    def test_local_signup_and_password_login_are_closed(self):
        self.client.credentials()
        for path in ('/api/v2/register/', '/api/v2/token/', '/api/v2/auth/login/', '/api/v2/login/'):
            res = self.client.post(path, {'username': 'a', 'password': 'b', 'email': 'a@b.co', 'role': 'abbatoir'},
                                   format='json')
            self.assertEqual(res.status_code, 403, path)
            self.assertEqual(res.json()['error'], 'host_managed_identity')

    def test_local_signup_stays_open_by_default(self):
        self.client.credentials()
        res = self.client.post('/api/v2/register/', {}, format='json')
        self.assertEqual(res.status_code, 400)

    # -- traceability report -------------------------------------------------

    def build_full_chain(self):
        self.seed_chain()
        animal = Animal.objects.get(animal_id='COW-2025-0001')
        unit = ProcessingUnit.objects.get(name='Dar Processing')
        shop = Shop.objects.get(name='Kariakoo Butchery')
        processor = User.objects.get(pk=ExternalReference.objects.get(kind='user', external_id='U-PR').local_id)
        self.client.patch(BASE + 'animals/COW-2025-0001/slaughter/')
        CarcassMeasurement.objects.create(
            animal=animal, carcass_type='whole', whole_carcass_weight=Decimal('230'),
            head_weight=Decimal('10'), feet_weight=Decimal('5'), measurements={})
        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key', HTTP_X_ACT_AS_USER='U-AB')
        res = self.client.post(BASE + 'animals/transfer/',
                               {'animal_ids': [animal.pk], 'processing_unit_id': unit.pk}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        product = Product.objects.create(
            processing_unit=unit, animal=animal, name='Beef steak', batch_number='B-1',
            quantity=Decimal('50'), weight=Decimal('50'), price=Decimal('12000'))
        sale = Sale.objects.create(shop=shop, customer_name='Asha', customer_phone='0712000000',
                                   total_amount=Decimal('60000'))
        SaleItem.objects.create(sale=sale, product=product, quantity=Decimal('5'), weight=Decimal('5'),
                                unit_price=Decimal('12000'))
        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key')
        return animal, processor

    def test_report_covers_the_whole_chain_with_host_data(self):
        self.build_full_chain()
        r = self.client.get(BASE + 'animals/COW-2025-0001/traceability/').json()
        self.assertEqual(r['animal']['animal_id'], 'COW-2025-0001')
        self.assertEqual(r['animal']['external_source'], 'hostapp')
        self.assertEqual(r['pre_slaughter']['host_data']['farm'], 'Mwanga Ranch')
        self.assertTrue(r['slaughter']['slaughtered'])
        self.assertEqual(r['slaughter']['carcass_weight_kg'], 245.0)
        self.assertEqual(r['slaughter']['dressing_percentage'], 58.3)
        self.assertEqual(r['transfer']['transferred_to']['name'], 'Dar Processing')
        self.assertEqual(r['products'][0]['name'], 'Beef steak')
        self.assertEqual(r['summary']['sales'], 1)
        self.assertEqual(r['summary']['revenue'], 60000.0)
        self.assertEqual(r['products'][0]['sales'][0]['customer_name'], 'Asha')
        stages = [e['stage'] for e in r['timeline']]
        for expected in ('Birth', 'Vaccination', 'Slaughter', 'Transfer to processing unit',
                         'Product created', 'Sold to consumer'):
            self.assertIn(expected, stages)
        self.assertLess(stages.index('Birth'), stages.index('Slaughter'))
        self.assertLess(stages.index('Slaughter'), stages.index('Sold to consumer'))

    def test_report_hides_customer_details_from_non_admins(self):
        self.build_full_chain()
        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key', HTTP_X_ACT_AS_USER='U-AB')
        r = self.client.get(BASE + 'animals/COW-2025-0001/traceability/').json()
        sale = r['products'][0]['sales'][0]
        self.assertNotIn('customer_name', sale)
        self.assertNotIn('customer_phone', sale)
        self.assertFalse(r['report']['customer_details_included'])

    def test_shop_owner_only_sees_animals_that_reached_their_shop(self):
        animal, _ = self.build_full_chain()
        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key', HTTP_X_ACT_AS_USER='U-SH')
        # product exists but was never received by the shop yet
        self.assertEqual(self.client.get(BASE + 'animals/COW-2025-0001/traceability/').status_code, 404)
        shop = Shop.objects.get(name='Kariakoo Butchery')
        Product.objects.filter(animal=animal).update(received_by_shop=shop)
        self.assertEqual(self.client.get(BASE + 'animals/COW-2025-0001/traceability/').status_code, 200)

    def test_printable_html_and_pdf(self):
        self.build_full_chain()
        html = self.client.get(BASE + 'animals/COW-2025-0001/traceability/print/')
        self.assertEqual(html.status_code, 200)
        text = html.content.decode()
        self.assertIn('COW-2025-0001', text)
        self.assertIn('Mwanga Ranch', text)
        self.assertIn('Beef steak', text)
        pdf = self.client.get(BASE + 'animals/COW-2025-0001/traceability/pdf/')
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf['Content-Type'], 'application/pdf')
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_reference_lookup(self):
        self.seed_chain()
        res = self.client.get(BASE + 'references/', {'kind': 'shop', 'external_id': 'SH-1'}).json()
        self.assertEqual(res['results'][0]['local_id'], Shop.objects.get(name='Kariakoo Butchery').pk)
