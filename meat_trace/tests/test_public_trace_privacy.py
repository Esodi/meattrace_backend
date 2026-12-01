"""Public QR / receipt pages: farm history from the host app, no contact details."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import override_settings
from rest_framework.test import APITestCase

from meat_trace.models import Animal, ExternalReference, Product, ProcessingUnit, Sale, SaleItem, Shop
from meat_trace.utils.traceability import get_product_timeline

BASE = '/api/v2/integration/'
ABATTOIR_EMAIL = 'kizota.abattoir@example.com'
ABATTOIR_PHONE = '+255700111222'


@override_settings(INTEGRATION_API_KEYS='TAG-SEAL=test-secret-key', HOST_MANAGED_IDENTITY=False)
class PublicTracePrivacyTests(APITestCase):
    def setUp(self):
        patcher = mock.patch('meat_trace.utils.geocoding_service.GeocodingService.geocode_and_save')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.credentials(HTTP_X_INTEGRATION_KEY='test-secret-key')
        self.client.post(BASE + 'organizations/sync/', [
            {'kind': 'processing_unit', 'external_id': 'PU-1', 'name': 'Dodoma Meats', 'latitude': '-6.1', 'longitude': '35.7'},
            {'kind': 'shop', 'external_id': 'SH-1', 'name': 'Kariakoo Butchery', 'latitude': '-6.8', 'longitude': '39.2'},
        ], format='json')
        self.client.post(BASE + 'users/sync/', [
            # Shape Tag & Seal sends for a slaughterhouse account.
            {'external_id': 'org-1', 'role': 'Abbatoir', 'first_name': 'Kizota Abattoir',
             'email': ABATTOIR_EMAIL, 'phone': ABATTOIR_PHONE},
        ], format='json')
        res = self.client.post(BASE + 'animals/sync/', {
            'external_id': 'b3f0c2de-0000-4000-8000-000000000001', 'abbatoir_external_id': 'org-1', 'species': 'cow',
            'gender': 'male', 'breed': 'Boran', 'birth_date': '2022-03-01', 'live_weight': '402.50',
            'host_data': {
                'system': 'Tag & Seal',
                'farm': {'name': 'Mwanga Ranch', 'reference_no': 'FARM-S'},
                'identification': {'identification_number': 'TZ-0042'},
                'events': [
                    {'type': 'vaccination', 'date': '2025-03-01', 'description': 'FMD booster'},
                    {'type': 'treatment', 'date': '2025-06-10', 'description': 'Treated with Oxytetracycline (withdrawal 28 days)'},
                ],
            },
        }, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.animal = Animal.objects.get(animal_id='b3f0c2de-0000-4000-8000-000000000001')
        self.unit = ProcessingUnit.objects.get(name='Dodoma Meats')
        self.product = Product.objects.create(
            processing_unit=self.unit, animal=self.animal, name='Sirloin', batch_number='B-77',
            quantity=Decimal('10'), weight=Decimal('10'), price=Decimal('18000'))

    def test_qr_page_shows_the_farm_and_hides_contact_details(self):
        res = self.client.get(f'/trace/B-77/?id={self.product.pk}')
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn('Farm of Origin', html)
        self.assertIn('Mwanga Ranch', html)
        self.assertIn('TZ-0042', html)
        self.assertIn('FMD booster', html)
        self.assertNotIn(ABATTOIR_EMAIL, html)
        self.assertNotIn(ABATTOIR_PHONE, html)
        self.assertNotIn('TAG-SEAL_org-1', html)  # the account username never shows; its name does
        self.assertIn('Kizota Abattoir', html)

    def test_public_receipt_hides_contact_details(self):
        shop = Shop.objects.get(name='Kariakoo Butchery')
        sale = Sale.objects.create(shop=shop, customer_name='Asha', customer_phone='0712000000', total_amount=Decimal('36000'))
        SaleItem.objects.create(sale=sale, product=self.product, quantity=Decimal('2'), weight=Decimal('2'), unit_price=Decimal('18000'))
        res = self.client.get(f'/api/v2/product-info/view/receipt/{sale.receipt_uuid}/')
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertNotIn(ABATTOIR_EMAIL, html)
        self.assertNotIn(ABATTOIR_PHONE, html)
        self.assertIn('Mwanga Ranch', html)

    def test_product_qr_link_hides_contact_details_from_anonymous_visitors(self):
        # Product QR codes (Product.qr_code / trace_url) open /api/v2/product-info/view/<id>/.
        self.client.credentials()
        res = self.client.get(f'/api/v2/product-info/view/{self.product.pk}/')
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn('Farm of Origin', html)
        self.assertIn('Mwanga Ranch', html)
        self.assertNotIn(ABATTOIR_EMAIL, html)
        self.assertNotIn(ABATTOIR_PHONE, html)

    def test_signed_in_views_keep_the_details_and_farm_comes_first(self):
        timeline = get_product_timeline(self.product)
        self.assertEqual(timeline[0]['stage'], 'Farm of Origin')
        registration = next(e for e in timeline if e['stage'] == 'Animal Registration')
        self.assertEqual(registration['details']['Abbatoir Email'], ABATTOIR_EMAIL)
        public = get_product_timeline(self.product, public=True)
        self.assertNotIn('Abbatoir Email', next(e for e in public if e['stage'] == 'Animal Registration')['details'])

    def test_animals_without_host_data_are_unchanged(self):
        abattoir = User.objects.get(pk=ExternalReference.objects.get(kind='user', external_id='org-1').local_id)
        local = Animal.objects.create(abbatoir=abattoir, species='goat', age=Decimal('12'), live_weight=Decimal('30'))
        product = Product.objects.create(processing_unit=self.unit, animal=local, name='Goat leg', batch_number='B-78',
                                         quantity=Decimal('1'), weight=Decimal('3'), price=Decimal('9000'))
        stages = [e['stage'] for e in get_product_timeline(product, public=True)]
        self.assertNotIn('Farm of Origin', stages)
        self.assertIn('Product Creation', stages)
