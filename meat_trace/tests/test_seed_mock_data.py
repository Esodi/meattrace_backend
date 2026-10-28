"""Tests for the seed_mock_data command: it must be impossible to run on production, the data it writes must be
internally consistent, and --reset must remove exactly what it created and nothing else."""
import os
import shutil
import tempfile
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.models import F, Sum
from django.test import TestCase, override_settings
from django.utils import timezone

from meat_trace.models import (
    Activity, Animal, AnimalWeightRecord, CarcassMeasurement, Inventory, Invoice, InvoicePayment, Notification,
    ProcessingUnit, Product, ProductCategory, RejectionReason, Sale, SaleItem, SecurityLog, Shop, ShopSettings,
    SlaughterPart, UserAuditLog, UserProfile, Waste,
)

TINY = ['--scale', '0.04', '--qr-products', '5', '--qr-sales', '5']
ALL_MODELS = [Activity, Animal, AnimalWeightRecord, CarcassMeasurement, Inventory, Invoice, InvoicePayment,
              Notification, ProcessingUnit, Product, ProductCategory, RejectionReason, Sale, SaleItem, SecurityLog,
              Shop, ShopSettings, SlaughterPart, User, UserAuditLog, UserProfile, Waste]


class SeedMockDataTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = tempfile.mkdtemp()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(cls.media, ignore_errors=True)

    def run_cmd(self, *args, allow='1', site='https://staging.example.invalid'):
        env = {'ALLOW_MOCK_DATA': allow} if allow is not None else {}
        out = StringIO()
        with mock.patch.dict(os.environ, env, clear=False), override_settings(MEDIA_ROOT=self.media, SITE_URL=site):
            if allow is None:
                os.environ.pop('ALLOW_MOCK_DATA', None)
            call_command('seed_mock_data', *args, stdout=out)
        return out.getvalue()

    def counts(self):
        return {m.__name__: m.objects.count() for m in ALL_MODELS}

    # ---- safety -----------------------------------------------------------------------------
    def test_refuses_without_the_environment_flag(self):
        with self.assertRaisesMessage(CommandError, 'ALLOW_MOCK_DATA'):
            self.run_cmd(*TINY, allow=None)
        self.assertFalse(User.objects.filter(username__startswith='mock_').exists())

    def test_refuses_on_the_production_address(self):
        with self.assertRaisesMessage(CommandError, 'production'):
            self.run_cmd(*TINY, site='https://dev.shambabora.co.tz')
        self.assertFalse(User.objects.filter(username__startswith='mock_').exists())

    def test_refuses_when_the_disk_is_nearly_full(self):
        usage = mock.Mock(free=100 * 1048576)
        with mock.patch('os.path.isfile', return_value=True), mock.patch('shutil.disk_usage', return_value=usage):
            with self.assertRaisesMessage(CommandError, 'Not enough disk'):
                self.run_cmd(*TINY)

    def test_dry_run_writes_nothing(self):
        before = self.counts()
        out = self.run_cmd('--dry-run', *TINY)
        self.assertIn('Dry run', out)
        self.assertEqual(self.counts(), before)

    # ---- the data ---------------------------------------------------------------------------
    def test_data_is_consistent(self):
        self.run_cmd(*TINY)
        connection.check_constraints()                                  # no dangling foreign keys
        now = timezone.now()

        self.assertGreater(Animal.objects.count(), 100)
        self.assertGreater(Product.objects.count(), 100)
        self.assertGreater(Sale.objects.count(), 100)

        # sales add up
        self.assertFalse(Sale.objects.annotate(s=Sum('items__subtotal')).exclude(total_amount=F('s')).exists())
        self.assertFalse(Sale.objects.filter(items__isnull=True).exists())
        for item in SaleItem.objects.all()[:500]:
            self.assertEqual(item.subtotal, item.weight * item.unit_price)

        # stock = received - sold, never negative; the product mirrors it
        sold = defaultdict(Decimal)
        for pid, w in SaleItem.objects.values_list('product_id', 'weight'):
            sold[pid] += w
        for inv in Inventory.objects.select_related('product'):
            self.assertGreaterEqual(inv.weight, 0)
            self.assertEqual(inv.weight, inv.product.weight_received - sold[inv.product_id])
            self.assertEqual(inv.product.weight, inv.weight)
            self.assertEqual(inv.product.received_by_shop_id, inv.shop_id)

        # the supply chain runs in order
        self.assertFalse(Animal.objects.filter(transferred_at__isnull=False, slaughtered=False).exists())
        self.assertFalse(Animal.objects.filter(slaughtered_at__lt=F('created_at')).exists())
        self.assertFalse(Animal.objects.filter(transferred_at__lt=F('slaughtered_at')).exists())
        self.assertFalse(Animal.objects.filter(received_at__lt=F('transferred_at')).exists())
        self.assertFalse(Product.objects.filter(created_at__lt=F('slaughter_part__received_at')).exists())
        self.assertFalse(Product.objects.filter(received_at__lt=F('transferred_at')).exists())
        self.assertFalse(SaleItem.objects.filter(sale__created_at__lt=F('product__received_at')).exists())

        # carcass, parts and waste agree with each other and with the live weight
        for c in CarcassMeasurement.objects.select_related('animal'):
            parts = Decimal(sum(p.weight for p in c.animal.slaughter_parts.all()))
            self.assertEqual(parts, c.calculated_total_weight)
            self.assertLess(c.calculated_total_weight, c.animal.live_weight)
            waste = Waste.objects.get(animal=c.animal, waste_type='evisceration')
            self.assertEqual(waste.weight_kg, c.animal.live_weight - c.calculated_total_weight)
            self.assertEqual(c.animal.remaining_weight, 0)      # the parts carry the weight now
        for p in SlaughterPart.objects.all():
            self.assertGreaterEqual(p.remaining_weight, 0)
            self.assertLessEqual(p.remaining_weight, p.weight)
            self.assertEqual(p.used_in_product, p.remaining_weight <= 0)

        # a rejected animal went back to the farm
        for a in Animal.objects.filter(rejection_status='rejected'):
            self.assertIsNone(a.transferred_to)
            self.assertIsNone(a.received_by)

        # an animal that counts as transferred has all of its parts transferred (a rejected part came back)
        for a in Animal.objects.filter(transferred_to__isnull=False).prefetch_related('slaughter_parts'):
            for p in a.slaughter_parts.all():
                self.assertTrue(p.transferred_to_id is not None or p.rejection_status == 'rejected',
                                f'{a.animal_id} is transferred but part {p.part_type} is not')

        # nothing is dated in the future
        for model, field in [(Animal, 'created_at'), (Animal, 'received_at'), (Product, 'created_at'),
                             (Product, 'received_at'), (Sale, 'created_at'), (SecurityLog, 'timestamp'),
                             (Activity, 'timestamp'), (Notification, 'created_at'), (Notification, 'read_at'),
                             (UserAuditLog, 'timestamp'), (Invoice, 'created_at'), (InvoicePayment, 'payment_date'),
                             (AnimalWeightRecord, 'recorded_at'), (Waste, 'recorded_at'),
                             (RejectionReason, 'rejected_at'), (User, 'date_joined')]:
            self.assertFalse(model.objects.filter(**{field + '__gt': now + timedelta(minutes=1)}).exists(),
                             f'{model.__name__}.{field} has future dates')

        # invoices
        for inv in Invoice.objects.prefetch_related('items', 'payments'):
            self.assertEqual(inv.subtotal, sum(i.subtotal for i in inv.items.all()))
            self.assertEqual(inv.total_amount, inv.subtotal - inv.discount_amount + inv.tax_amount)
            self.assertEqual(inv.amount_paid, sum((p.amount for p in inv.payments.all()), Decimal('0')))

    def test_people_and_sign_in(self):
        self.run_cmd(*TINY, '--password', 'letmein-123')
        mocks = User.objects.filter(username__startswith='mock_')
        self.assertTrue(all(u.email.endswith('@mock.invalid') for u in mocks))
        self.assertEqual(mocks.count(), UserProfile.objects.filter(user__in=mocks).count())
        # only the heaviest accounts of each role (and the lightest) have a password; everyone else has none
        can_sign_in = [u.username for u in mocks if u.has_usable_password()]
        for name in ('mock_abbatoir_001', 'mock_processor_001', 'mock_shop_001'):
            self.assertIn(name, can_sign_in)
            self.assertIsNotNone(authenticate(username=name, password='letmein-123'))   # the password option works
        self.assertLess(len(can_sign_in), mocks.count())
        locked = next(u for u in mocks if not u.has_usable_password())
        self.assertIsNone(authenticate(username=locked.username, password='letmein-123'))
        # roles line up with the organisation a user belongs to
        for p in UserProfile.objects.filter(user__in=mocks):
            if p.processing_unit_id:
                self.assertEqual(p.role, 'Processor')
            elif p.shop_id:
                self.assertEqual(p.role, 'ShopOwner')
            else:
                self.assertEqual(p.role, 'Abbatoir')
        # every log row can be traced back to mock data by its documentation-range address
        for model in (SecurityLog, UserAuditLog):
            for ip in model.objects.exclude(ip_address=None).values_list('ip_address', flat=True).distinct():
                self.assertTrue(ip.startswith(('192.0.2.', '198.51.100.', '203.0.113.')), ip)

    def test_short_history_has_no_future_dates(self):
        self.run_cmd('--scale', '0.03', '--months', '2', '--qr-products', '0', '--qr-sales', '0')
        connection.check_constraints()
        horizon = timezone.now() + timedelta(minutes=1)
        for model, field in [(User, 'date_joined'), (Animal, 'created_at'), (Product, 'created_at'),
                             (Sale, 'created_at'), (SecurityLog, 'timestamp'), (UserAuditLog, 'timestamp')]:
            self.assertFalse(model.objects.filter(**{field + '__gt': horizon}).exists(), f'{model.__name__}.{field}')

    def test_qr_images_only_for_the_newest_rows(self):
        self.run_cmd('--scale', '0.04', '--qr-products', '7', '--qr-sales', '3')
        self.assertEqual(Product.objects.exclude(qr_code__isnull=True).exclude(qr_code='').count(), 7)
        self.assertEqual(Sale.objects.exclude(qr_code='').count(), 3)
        for p in Product.objects.exclude(qr_code__isnull=True).exclude(qr_code=''):
            self.assertTrue(os.path.exists(os.path.join(self.media, p.qr_code)))
        newest = Product.objects.order_by('-created_at').first()
        self.assertTrue(newest.qr_code)

    # ---- reset ------------------------------------------------------------------------------
    def test_reset_removes_only_mock_rows(self):
        real_user = User.objects.create_user('real_farmer', 'real@example.com', 'x')
        real_unit = ProcessingUnit.objects.create(name='Real Unit', latitude=Decimal('1.0'), longitude=Decimal('1.0'))
        real_shop = Shop.objects.create(name='Real Shop', latitude=Decimal('1.0'), longitude=Decimal('1.0'))
        real_animal = Animal.objects.create(abbatoir=real_user, species='cow', age=Decimal('20'), live_weight=Decimal('300'))
        real_log = SecurityLog.objects.create(user=real_user, event_type='login', description='real', ip_address='8.8.8.8')
        before = self.counts()

        self.run_cmd(*TINY)
        self.assertGreater(Animal.objects.count(), before['Animal'])
        self.run_cmd('--reset-only')

        self.assertEqual(self.counts(), before)
        self.assertTrue(User.objects.filter(pk=real_user.pk).exists())
        self.assertTrue(ProcessingUnit.objects.filter(pk=real_unit.pk).exists())
        self.assertTrue(Shop.objects.filter(pk=real_shop.pk).exists())
        self.assertTrue(Animal.objects.filter(pk=real_animal.pk).exists())
        self.assertTrue(SecurityLog.objects.filter(pk=real_log.pk).exists())
        connection.check_constraints()

    def test_second_run_needs_reset(self):
        self.run_cmd(*TINY)
        with self.assertRaisesMessage(CommandError, '--reset'):
            self.run_cmd(*TINY)
        n = Animal.objects.count()
        self.run_cmd('--reset', *TINY)                                  # replaces, does not add
        self.assertAlmostEqual(Animal.objects.count(), n, delta=1)
        self.assertEqual(User.objects.filter(username='mock_abbatoir_001').count(), 1)
        connection.check_constraints()

    def test_same_seed_gives_the_same_people_and_places(self):
        self.run_cmd(*TINY, '--seed', '7')
        first = (sorted(User.objects.filter(username__startswith='mock_').values_list('username', 'first_name', 'last_name')),
                 sorted(ProcessingUnit.objects.values_list('name', flat=True)),
                 sorted(Shop.objects.values_list('name', flat=True)))
        self.run_cmd('--reset', *TINY, '--seed', '7')
        second = (sorted(User.objects.filter(username__startswith='mock_').values_list('username', 'first_name', 'last_name')),
                  sorted(ProcessingUnit.objects.values_list('name', flat=True)),
                  sorted(Shop.objects.values_list('name', flat=True)))
        self.assertEqual(first, second)
