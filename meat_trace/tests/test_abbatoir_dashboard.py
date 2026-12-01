"""GET /api/v2/abbatoir/dashboard/: counts for the slaughterhouse home screen."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.utils import timezone
from rest_framework.test import APITestCase

from meat_trace.models import Animal


class AbbatoirDashboardTests(APITestCase):
    def test_counts_only_this_slaughterhouses_animals(self):
        mine = User.objects.create_user('kizota')
        other = User.objects.create_user('elsewhere')
        Animal.objects.create(abbatoir=mine, species='cow', age=Decimal('30'), live_weight=Decimal('400'))
        done = Animal.objects.create(abbatoir=mine, species='goat', age=Decimal('12'), live_weight=Decimal('30'))
        Animal.objects.filter(pk=done.pk).update(slaughtered=True, slaughtered_at=timezone.now())
        Animal.objects.create(abbatoir=other, species='cow', age=Decimal('30'), live_weight=Decimal('380'))

        self.client.force_authenticate(mine)
        body = self.client.get('/api/v2/abbatoir/dashboard/').json()

        self.assertEqual(body['statistics'], {
            'total_animals': 2, 'active_animals': 1, 'slaughtered_animals': 1,
            'transferred_animals': 0, 'pending_transfers': 1,
        })
        self.assertEqual(body['species_breakdown'], {'cow': 1, 'goat': 1})
        self.assertEqual(body['summary'], {'animals_registered_this_month': 2, 'animals_slaughtered_this_month': 1})
        self.assertEqual(body['user']['username'], 'kizota')
