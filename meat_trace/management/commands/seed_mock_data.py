"""
Generate a large, internally consistent set of MOCK data for the non-production environments.

    python manage.py seed_mock_data [--scale 1.0] [--months 18] [--seed 42] [--password 11111111]
    python manage.py seed_mock_data --reset          # delete the previous mock data, then regenerate
    python manage.py seed_mock_data --reset-only     # only delete it
    python manage.py seed_mock_data --dry-run        # generate in memory, write nothing

Safety: refuses to run unless ALLOW_MOCK_DATA=1 is in the environment (only the staging / dev / demo
`.env` files set it; production has none) and SITE_URL is not the production host.

The data follows the real supply chain, so every screen has something to show in every state:
farmers register animals -> slaughter (carcass + parts) -> transfer to a processing unit -> the unit
receives (or rejects, with appeals) -> products are cut from the parts -> products go to shops ->
shops receive (inventory) and sell. Recent animals are still at the early stages, older ones are sold.
Volumes are skewed (a few big operators, many small ones) so list screens get both long and short lists.

Everything created here is findable again, which is what --reset relies on:
    users                 username starts with 'mock_'
    processing units      license_number starts with 'MOCK-'
    shops                 business_license starts with 'MOCK-'
    log rows              source address inside the documentation ranges 192.0.2.0/24,
                          198.51.100.0/24 and 203.0.113.0/24
Phone numbers use the unassigned prefix +255700 and e-mails use the reserved .invalid domain.

Rows are built with bulk_create, so model save() overrides and signals do not run: no geocoding calls,
no QR image per row. Their side effects (weight history, evisceration waste, stock levels) are written
explicitly instead. QR images are written only for the newest rows (--qr-products / --qr-sales).
"""
import math
import os
import random
import shutil
import time
import uuid
from collections import defaultdict
from datetime import timedelta, timezone as dt_timezone
from decimal import Decimal
from itertools import accumulate

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import F, Max, Q
from django.utils import timezone

from meat_trace.models import (
    Activity, Animal, AnimalWeightRecord, CarcassMeasurement, Inventory, Invoice, InvoiceItem,
    InvoicePayment, Notification, ProcessingUnit, ProcessingUnitUser, Product, ProductCategory,
    RejectionReason, Sale, SaleItem, SecurityLog, Shop, ShopSettings, ShopUser, SlaughterPart,
    UserAuditLog, UserProfile, Waste, write_qr_png,
)

MOCK_USER_PREFIX = 'mock_'
MOCK_LICENSE_PREFIX = 'MOCK-'
PRODUCTION_HOSTS = ('dev.shambabora.co.tz',)
DOC_IP_PREFIXES = ('192.0.2.', '198.51.100.', '203.0.113.')
IP_POOL = [f'{p}{i}' for p in DOC_IP_PREFIXES for i in range(1, 255)]

# ---------------------------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------------------------
REGIONS = [
    ('Dar es Salaam', -6.7924, 39.2083), ('Arusha', -3.3869, 36.6830), ('Mwanza', -2.5164, 32.9175),
    ('Dodoma', -6.1630, 35.7516), ('Mbeya', -8.9094, 33.4608), ('Morogoro', -6.8211, 37.6595),
    ('Tanga', -5.0689, 39.0988), ('Moshi', -3.3349, 37.3404), ('Iringa', -7.7700, 35.6900),
    ('Zanzibar', -6.1659, 39.2026), ('Kigoma', -4.8769, 29.6266), ('Tabora', -5.0167, 32.8000),
    ('Singida', -4.8163, 34.7430), ('Shinyanga', -3.6618, 33.4231), ('Musoma', -1.5000, 33.8000),
    ('Songea', -10.6833, 35.6500), ('Lindi', -9.9971, 39.7144), ('Mtwara', -10.2736, 40.1829),
    ('Bukoba', -1.3300, 31.8100), ('Sumbawanga', -7.9667, 31.6167), ('Kilimanjaro', -3.0674, 37.3556),
    ('Serengeti', -2.3333, 34.8333), ('Njombe', -9.3333, 34.7667), ('Katavi', -6.3667, 31.2667),
]
UNIT_SUFFIX = ['Meat Processors', 'Abattoir & Processing', 'Meat Works', 'Meat Plant', 'Meat Industries',
               'Prime Meats Processing']
SHOP_SUFFIX = ['Butchery', 'Quality Meats', 'Fresh Meat Shop', 'Meat Mart', 'Choma Supplies', 'Family Butchery',
               'Prime Cuts']
FIRST = ['Juma', 'Amina', 'Hassan', 'Neema', 'Baraka', 'Zawadi', 'Rashid', 'Fatuma', 'Emmanuel', 'Grace', 'Said',
         'Mariam', 'Joseph', 'Halima', 'Peter', 'Rehema', 'Daudi', 'Upendo', 'Salum', 'Esther', 'Elias', 'Witness',
         'Omari', 'Lucy', 'Kassim', 'Joyce', 'Abdallah', 'Happiness', 'Mussa', 'Anna', 'Ally', 'Agnes', 'Frank',
         'Mwajuma', 'Godfrey', 'Rose', 'Yusuph', 'Beatrice', 'Michael', 'Zainabu', 'Hamisi', 'Veronica', 'Issa',
         'Pendo', 'Gerald', 'Husna', 'Samwel', 'Tumaini', 'Bakari', 'Sofia']
LAST = ['Mwakyusa', 'Kimaro', 'Massawe', 'Mushi', 'Mrema', 'Shirima', 'Komba', 'Mbwambo', 'Lyimo', 'Msuya', 'Ngowi',
        'Mollel', 'Laizer', 'Kessy', 'Mwanga', 'Chacha', 'Wambura', 'Mtui', 'Sanga', 'Mapunda', 'Kihwele', 'Tarimo',
        'Swai', 'Urio', 'Macha', 'Minja', 'Mtey', 'Magesa', 'Bujiku', 'Mwaipopo', 'Mwaikambo', 'Nyoni', 'Mganga',
        'Mkumbo', 'Kisanga', 'Mdoe', 'Msangi', 'Ndunguru', 'Rwegasira', 'Kabongo']
STREETS = ['Uhuru Street', 'Market Road', 'Industrial Area', 'Kariakoo', 'Ilala', 'Kinondoni', 'Msasani', 'Sinza',
           'Njiro', 'Majengo', 'Airport Road', 'Stendi Kuu', 'Mjini', 'Kibaha Road', 'Samora Avenue']
B2B_CUSTOMERS = ['Mlimani Hotel', 'Serengeti Grill House', 'Msasani Catering', 'Baraka Restaurant', 'Kilimanjaro Lodge',
                 'Simba Canteen', 'Tumaini School Kitchen', 'Karibu Guest House', 'Pwani Grill & Seafood',
                 'Mama Lishe Foods', 'City Mall Food Court', 'Savanna Camp', 'Uhuru Hospital Kitchen',
                 'Tanga Beach Resort', 'Zanzibar Breeze Hotel', 'Mwanza Gold Restaurant', 'Dodoma Staff Canteen',
                 'Mbeya Highlands Hotel']
BANKS = ['CRDB Bank', 'NMB Bank', 'NBC Bank', 'Stanbic Bank']
MOBILE_PROVIDERS = ['M-Pesa', 'Tigo Pesa', 'Airtel Money', 'HaloPesa']
FARM_SUFFIX = ['Farm', 'Livestock', 'Ranch', 'Cattle Keepers', 'Agro Ventures']

# weight/age tuples are (min, most likely, max); weights in kg, ages in months, lag in days
SPECIES = {
    'cow': dict(label='Beef', weight=(220, 330, 560), age=(18, 30, 60), lag=(3, 40), yld=(0.50, 0.58), head=0.045,
                feet=0.022, organs=0.04, split=0.40, price=(9000, 14000), mix=0.34, cuts_n=(3, 6),
                breeds=['Zebu', 'Boran', 'Ankole', 'Friesian Cross', 'Mpwapwa', 'Tarime'],
                cuts=['Beef Fillet', 'Beef Sirloin', 'Beef Ribs', 'Beef Brisket', 'Beef Mince', 'Beef Stew Cubes',
                      'T-Bone Steak', 'Beef Shank']),
    'goat': dict(label='Goat', weight=(18, 28, 48), age=(8, 14, 36), lag=(1, 30), yld=(0.42, 0.50), head=0.07,
                 feet=0.03, organs=0.05, split=0.10, price=(12000, 17000), mix=0.25, cuts_n=(2, 4),
                 breeds=['Small East African', 'Galla', 'Boer Cross', 'Blended'],
                 cuts=['Goat Leg', 'Goat Ribs', 'Goat Shoulder', 'Goat Chops', 'Goat Stew Cubes', 'Goat Mince']),
    'sheep': dict(label='Mutton', weight=(20, 32, 60), age=(8, 14, 30), lag=(1, 30), yld=(0.44, 0.52), head=0.065,
                  feet=0.03, organs=0.05, split=0.10, price=(11000, 15500), mix=0.12, cuts_n=(2, 4),
                  breeds=['Blackhead Persian', 'Red Maasai', 'Dorper Cross'],
                  cuts=['Mutton Leg', 'Mutton Chops', 'Mutton Shoulder', 'Mutton Ribs', 'Mutton Cubes']),
    'pig': dict(label='Pork', weight=(70, 100, 170), age=(6, 8, 14), lag=(2, 40), yld=(0.72, 0.79), head=0.065,
                feet=0.02, organs=0.05, split=0.25, price=(8000, 11500), mix=0.15, cuts_n=(3, 5),
                breeds=['Large White', 'Landrace', 'Duroc Cross', 'Local'],
                cuts=['Pork Belly', 'Pork Chops', 'Pork Shoulder', 'Pork Ribs', 'Pork Loin', 'Pork Mince',
                      'Pork Sausage']),
    'chicken': dict(label='Chicken', weight=(1.2, 1.9, 3.2), age=(1.2, 1.8, 3.0), lag=(0.2, 14), yld=(0.64, 0.72),
                    head=0.04, feet=0.03, organs=0.0, split=0.0, price=(7000, 10500), mix=0.14, cuts_n=(1, 2),
                    breeds=['Broiler (Cobb)', 'Kuroiler', 'Local Kienyeji'],
                    cuts=['Whole Chicken', 'Chicken Breast', 'Chicken Drumsticks', 'Chicken Wings',
                          'Chicken Thighs']),
}
CATEGORY_OF = {'cow': 'Beef', 'goat': 'Goat Meat', 'sheep': 'Mutton', 'pig': 'Pork', 'chicken': 'Chicken'}
CATEGORY_NAMES = ['Beef', 'Goat Meat', 'Mutton', 'Pork', 'Chicken', 'Offal & Organs', 'Bones & Trimmings',
                  'Dairy & Eggs', 'Other Products']
ORGAN_NAMES = ['Liver', 'Kidney', 'Offal Mix']
EXTERNAL_PRODUCTS = [('milk', 'Fresh Milk', 'Dairy & Eggs'), ('milk', 'Fermented Milk (Maziwa Lala)', 'Dairy & Eggs'),
                     ('eggs', 'Eggs (Tray of 30)', 'Dairy & Eggs'), ('wool', 'Sheep Wool', 'Other Products'),
                     ('meat', 'Smoked Sausage (Imported)', 'Other Products')]
VENDORS = ['Msimbazi Dairy Farm', 'Kijenge Poultry Co-op', 'Highland Agro Supplies', 'Lake Zone Traders',
           'Pwani Wholesale Foods']

UNIT_ROLES = ['owner', 'manager', 'supervisor', 'worker', 'quality_control', 'worker', 'supervisor', 'worker']
SHOP_ROLES = ['owner', 'manager', 'salesperson', 'cashier', 'inventory_clerk', 'salesperson']
UNIT_PERMS = {'owner': 'admin', 'manager': 'admin', 'supervisor': 'write', 'worker': 'write',
              'quality_control': 'write'}
SHOP_PERMS = {'owner': 'admin', 'manager': 'admin', 'salesperson': 'write', 'cashier': 'write',
              'inventory_clerk': 'write'}

REJECTION_REASONS = {
    'quality': ['poor_condition', 'contamination', 'incorrect_weight', 'damage'],
    'documentation': ['missing_docs', 'invalid_docs', 'incomplete_records', 'wrong_animal'],
    'health_safety': ['disease_symptoms', 'parasites', 'temperature_issues'],
    'compliance': ['certification_missing', 'traceability_breach'],
    'logistics': ['transport_damage', 'delayed_delivery', 'packaging_issues'],
    'other': ['other'],
}
SHOP_REJECT_REASONS = ['Packaging damaged on arrival', 'Temperature above threshold on arrival',
                       'Weight does not match the delivery note', 'Product not as ordered']

HOURS = {
    'retail': [0, 0, 0, 0, 0, 0, 1, 3, 6, 8, 9, 9, 8, 8, 8, 9, 9, 8, 6, 3, 1, 0.3, 0, 0],
    'work': [0, 0, 0, 0, 0, 0.5, 2, 6, 9, 10, 10, 9, 6, 8, 9, 9, 7, 4, 2, 0.5, 0, 0, 0, 0],
    'farm': [0, 0, 0, 0, 0.5, 2, 6, 9, 10, 9, 7, 5, 4, 5, 6, 6, 5, 3, 1, 0.3, 0, 0, 0, 0],
    'any': [0.3, 0.2, 0.1, 0.1, 0.2, 0.6, 1.5, 3, 5, 6, 6, 6, 5, 5, 5, 5, 5, 5, 4, 3, 2, 1.5, 1, 0.6],
}
RETAIL_WEEKDAY = [0.9, 0.9, 0.95, 1.0, 1.2, 1.5, 1.1]   # Monday .. Sunday
APP_AGENTS = ['Dart/3.8 (dart:io)', 'okhttp/4.12.0']
BROWSER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0',
    'Mozilla/5.0 (Linux; Android 13; SM-A135F) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1',
]
PHOTO_COLORS = {'cow': (141, 110, 99), 'goat': (156, 163, 175), 'sheep': (203, 213, 225), 'pig': (244, 168, 184),
                'chicken': (250, 204, 21)}


class Rec:
    """Plain attribute bag. The generator works on these and builds model instances only at insert time."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def D(centi):
    """Integer hundredths -> Decimal."""
    return Decimal(int(centi)) / 100


def cum(weights):
    return list(accumulate(weights))


def roundto(x, step):
    return int(round(x / step) * step)


def money(x):
    return Decimal(int(x))


def latlon(lat, lon):
    return Decimal(f'{lat:.6f}'), Decimal(f'{lon:.6f}')


def cut_multiplier(name):
    n = name.lower()
    if any(k in n for k in ('fillet', 'sirloin', 't-bone', 'loin', 'chops', 'breast')):
        return 1.25
    if any(k in n for k in ('mince', 'stew', 'cubes', 'shank', 'brisket')):
        return 0.9
    if any(k in n for k in ('head', 'trotters', 'feet', 'liver', 'kidney', 'offal')):
        return 0.5
    return 1.0


# ---------------------------------------------------------------------------------------------
# The generator
# ---------------------------------------------------------------------------------------------
class World:
    def __init__(self, *, scale, months, seed, now, password_hash, site_url, featured, taken, first_ids, photos=True):
        self.scale = scale
        self.photos = photos
        self.rng = random.Random(seed)
        self.now = now
        self.start = now - timedelta(days=round(months * 30.44))
        self.tz = timezone.get_default_timezone()
        self.password_hash = password_hash
        self.site_url = site_url.rstrip('/')
        self.featured = featured
        self.taken = taken
        self.next_id = dict(first_ids)
        self.counts = defaultdict(int)
        self.phone_counter = 0

    # ---- small helpers ------------------------------------------------------------------
    def phone(self):
        self.phone_counter += 1
        return f'+255700{self.phone_counter:06d}'

    def person(self):
        return self.rng.choice(FIRST), self.rng.choice(LAST)

    def unique(self, base, taken):
        name, k = base, 2
        while name in taken:
            name = f'{base} {k}'
            k += 1
        taken.add(name)
        return name

    def jitter(self, lat, lon, spread=0.05):
        return lat + self.rng.uniform(-spread, spread), lon + self.rng.uniform(-spread, spread)

    def skew(self, lo, hi, power=0.6):
        """Random time in [lo, hi], thinner at the start and denser near `hi` (a growing business)."""
        span = (hi - lo).total_seconds()
        if span <= 0:
            return lo
        return lo + timedelta(seconds=span * (self.rng.random() ** power))

    def daypart(self, dt, hi, kind):
        """Move `dt` to a believable hour of its (local) day; never later than `hi`."""
        h = self.rng.choices(range(24), weights=HOURS[kind])[0]
        loc = dt.astimezone(self.tz).replace(hour=h, minute=self.rng.randint(0, 59), second=self.rng.randint(0, 59),
                                             microsecond=0)
        out = loc.astimezone(dt_timezone.utc)
        return out if out <= hi else hi - timedelta(minutes=self.rng.randint(1, 90))

    def advance(self, prev, days_lo, days_hi, kind):
        """A later event: `prev` plus a lag. Re-timed to working hours when the lag spans a day, never before prev."""
        t = prev + timedelta(days=self.rng.uniform(days_lo, days_hi))
        if t - prev >= timedelta(hours=18):
            t = self.daypart(t, t + timedelta(days=1), kind)
        return max(t, prev + timedelta(minutes=self.rng.randint(5, 45)))

    def assign(self, model, recs, key):
        n = self.next_id[model]
        for r in sorted(recs, key=key):
            r.id = n
            n += 1
        self.next_id[model] = n

    def ip_for(self, user):
        if self.rng.random() < 0.85:
            return self.rng.choice(user.ips)
        return self.rng.choice(IP_POOL)

    def agent_for(self, user):
        if self.rng.random() < user.app_share:
            return self.rng.choice(APP_AGENTS)
        return self.rng.choice(BROWSER_AGENTS)

    # ---- build ---------------------------------------------------------------------------
    def build(self):
        self._orgs()
        self._people()
        self._livestock()
        self._products()
        self._sales()
        self._invoices()
        self._waste()
        self._feeds()
        self._logins()

    # ---- organisations ---------------------------------------------------------------------
    def _created_for(self, rank, n):
        window = (self.now - self.start).total_seconds()
        if rank < max(2, int(n * 0.4)):
            return self.start - timedelta(days=self.rng.randint(5, 90))
        return self.start + timedelta(seconds=window * self.rng.uniform(0.02, 0.55))

    def _orgs(self):
        rng = self.rng
        sc = math.sqrt(self.scale)
        self.n_units = max(3, round(12 * sc))
        self.n_shops = max(4, round(25 * sc))
        self.n_ab = max(6, round(60 * sc))

        self.units, self.categories = [], []
        for i in range(self.n_units):
            region = REGIONS[i % len(REGIONS)]
            suffix = UNIT_SUFFIX[(i + i // len(REGIONS)) % len(UNIT_SUFFIX)]
            lat, lon = self.jitter(region[1], region[2])
            la, lo = latlon(lat, lon)
            u = Rec(idx=i + 1, name=self.unique(f'{region[0]} {suffix}', self.taken['unit_names']),
                    region=region[0], lat=la, lon=lo, weight=1 / (i + 1) ** 0.7,
                    created=self._created_for(i, self.n_units), members=[], partner_shops=[],
                    price_factor=rng.uniform(0.93, 1.1), cats={}, seq=defaultdict(int))
            u.email = f'unit{u.idx:03d}@mock.invalid'
            u.phone = self.phone()
            u.license = f'{MOCK_LICENSE_PREFIX}PU-{u.idx:03d}'
            u.species_base = {sp: rng.uniform(*p['price']) * u.price_factor for sp, p in SPECIES.items()}
            self.units.append(u)
            for name in CATEGORY_NAMES:
                c = Rec(name=name, unit=u, created=u.created + timedelta(minutes=rng.randint(1, 600)))
                u.cats[name] = c
                self.categories.append(c)

        self.shops = []
        for j in range(self.n_shops):
            region = REGIONS[(j * 5 + j // len(REGIONS)) % len(REGIONS)]
            suffix = SHOP_SUFFIX[(j + j // len(SHOP_SUFFIX)) % len(SHOP_SUFFIX)]
            lat, lon = self.jitter(region[1], region[2], 0.08)
            la, lo = latlon(lat, lon)
            s = Rec(idx=j + 1, name=self.unique(f'{region[0]} {suffix}', self.taken['shop_names']),
                    region=region[0], lat=la, lon=lo, weight=1 / (j + 1) ** 0.8,
                    created=self._created_for(j, self.n_shops), members=[], markup=rng.uniform(1.06, 1.22),
                    first_stock_at=None, inv=[], invoices=0)
            s.email = f'shop{s.idx:03d}@mock.invalid'
            s.phone = self.phone()
            s.license = f'{MOCK_LICENSE_PREFIX}SH-{s.idx:03d}'
            s.tin = f'{rng.randint(100, 999)}-{rng.randint(100, 999)}-{rng.randint(100, 999)}'
            self.shops.append(s)

        # every unit supplies a handful of shops; every shop is supplied by at least one unit
        shop_cum = cum([s.weight for s in self.shops])
        for u in self.units:
            want = min(len(self.shops), rng.randint(3, 8))
            chosen = []
            while len(chosen) < want:
                s = rng.choices(self.shops, cum_weights=shop_cum, k=1)[0]
                if s not in chosen:
                    chosen.append(s)
            u.partner_shops = chosen
        supplied = {s.idx for u in self.units for s in u.partner_shops}
        for s in self.shops:
            if s.idx not in supplied:
                rng.choice(self.units).partner_shops.append(s)

    # ---- people ----------------------------------------------------------------------------
    def _new_user(self, role, idx, created):
        first, last = self.person()
        n = {'Abbatoir': 'abbatoir', 'Processor': 'processor', 'ShopOwner': 'shop'}[role]
        username = f'{MOCK_USER_PREFIX}{n}_{idx:03d}'
        u = Rec(username=username, first=first, last=last, email=f'{username}@mock.invalid', phone=self.phone(),
                role=role, created=created, last_login=None, unit=None, shop=None, idx=idx,
                ips=self.rng.sample(IP_POOL, self.rng.randint(1, 3)), app_share=0.65, login_weight=1.0)
        self.taken['usernames'].add(username)
        self.users.append(u)
        return u

    def _profile_extras(self, u, region):
        rng = self.rng
        u.address = f'{rng.choice(STREETS)}, {region[0]}'
        lat, lon = self.jitter(region[1], region[2], 0.15)
        u.lat, u.lon = latlon(lat, lon)
        u.complete = rng.random() < 0.9
        u.email_verified = rng.random() < 0.7
        u.phone_verified = rng.random() < 0.5

    def _people(self):
        rng = self.rng
        self.users = []
        # farmers / abattoir operators
        self.abbatoirs = []
        spec_keys = list(SPECIES)
        spec_w = [SPECIES[s]['mix'] for s in spec_keys]
        for k in range(self.n_ab):
            region = rng.choice(REGIONS)
            created = self._created_for(k, self.n_ab)
            u = self._new_user('Abbatoir', k + 1, created)
            self._profile_extras(u, region)
            u.weight = 1 / (k + 1) ** 0.9
            u.region = region[0]
            u.farm = f'{u.last} {rng.choice(FARM_SUFFIX)}'
            u.tag = u.last[:3].upper()
            chosen = []
            for _ in range(rng.choice([1, 1, 2, 2, 3])):
                sp = rng.choices(spec_keys, weights=spec_w, k=1)[0]
                if sp not in chosen:
                    chosen.append(sp)
            u.species = chosen
            u.species_cum = cum([SPECIES[s]['mix'] for s in chosen])
            u.units = []
            u.login_weight = 0.5 + 4 * u.weight
            self.abbatoirs.append(u)

        unit_cum = cum([x.weight for x in self.units])
        for a in self.abbatoirs:
            want = 1 + (rng.random() < 0.45) + (rng.random() < 0.15)
            while len(a.units) < min(want, len(self.units)):
                x = rng.choices(self.units, cum_weights=unit_cum, k=1)[0]
                if x not in a.units:
                    a.units.append(x)

        # processing-unit staff: owners first, so mock_processor_001.. are the owners of the biggest units
        self.unit_members, self.shop_members = [], []
        counter = 0
        for u in self.units:
            counter += 1
            self._member_unit(u, 'owner', counter, None)
        for u in self.units:
            size = min(len(UNIT_ROLES), 3 + (4 if u.idx <= 3 else rng.randint(0, 3)))
            for role in UNIT_ROLES[1:size]:
                counter += 1
                self._member_unit(u, role, counter, u.members[0])
        counter = 0
        for s in self.shops:
            counter += 1
            self._member_shop(s, 'owner', counter, None)
        for s in self.shops:
            size = min(len(SHOP_ROLES), 2 + (3 if s.idx <= 3 else rng.randint(0, 2)))
            for role in SHOP_ROLES[1:size]:
                counter += 1
                self._member_shop(s, role, counter, s.members[0])

        # who can log in: the heaviest accounts of each role, plus the lightest one (an almost-empty account)
        for role in ('Abbatoir', 'Processor', 'ShopOwner'):
            group = sorted((u for u in self.users if u.role == role), key=lambda x: x.idx)
            for u in group:
                u.usable = u.idx <= self.featured
            if group:
                group[-1].usable = True
        for u in self.users:
            u.password = self.password_hash if u.usable else make_password(None)

        self.assign(User, self.users, key=lambda x: (x.created, x.username))
        self.assign(ProcessingUnit, self.units, key=lambda x: x.created)
        self.assign(Shop, self.shops, key=lambda x: x.created)
        self.assign(ProductCategory, self.categories, key=lambda x: x.created)

    def _member_user(self, org, role_in_org, idx, inviter, is_unit):
        rng = self.rng
        latest = self.now - timedelta(days=1)               # keeps tiny --months values from creating future dates
        created = min(org.created + timedelta(days=rng.uniform(0, 3 if inviter is None else 45)), latest)
        u = self._new_user('Processor' if is_unit else 'ShopOwner', idx, created)
        region = next(r for r in REGIONS if r[0] == org.region)
        self._profile_extras(u, region)
        invited_at = created
        joined = min(invited_at + timedelta(days=rng.uniform(0, 3)), self.now - timedelta(hours=1))
        if is_unit:
            u.unit = org
        else:
            u.shop = org
        perms = (UNIT_PERMS if is_unit else SHOP_PERMS)[role_in_org]
        if is_unit and role_in_org == 'worker' and rng.random() < 0.2:
            perms = 'read'
        active = inviter is None or rng.random() < 0.95
        m = Rec(user=u, org=org, role=role_in_org, perms=perms, inviter=inviter.user if inviter else None,
                invited_at=invited_at, joined_at=joined, active=active,
                suspended=bool(is_unit and inviter is not None and active and rng.random() < 0.02))
        u.joined = joined
        u.login_weight = (1.5 + 3 * org.weight) if role_in_org == 'owner' else (0.4 + 2 * org.weight)
        u.app_share = 0.5 if role_in_org in ('owner', 'manager') else 0.8
        org.members.append(m)
        (self.unit_members if is_unit else self.shop_members).append(m)
        return m

    def _member_unit(self, unit, role, idx, inviter):
        return self._member_user(unit, role, idx, inviter, True)

    def _member_shop(self, shop, role, idx, inviter):
        return self._member_user(shop, role, idx, inviter, False)

    def receiver(self, unit, t):
        ok = [m for m in unit.members if m.active and not m.suspended and m.perms != 'read' and m.joined_at <= t]
        return self.rng.choice(ok).user if ok else unit.members[0].user

    def seller(self, shop, t):
        ok = [m for m in shop.members if m.active and m.role != 'inventory_clerk' and m.joined_at <= t]
        return self.rng.choice(ok).user if ok else shop.members[0].user

    # ---- livestock -------------------------------------------------------------------------
    def _livestock(self):
        rng, now = self.rng, self.now
        n = max(1, round(3000 * self.scale))
        ab_cum = cum([a.weight for a in self.abbatoirs])
        self.animals, self.parts, self.rejections, self.carcasses = [], [], [], []
        taken_animals, taken_parts = self.taken['animal_ids'], self.taken['part_ids']

        def new_code(prefix, taken):
            while True:
                code = f'{prefix}_{rng.getrandbits(48):012X}'
                if code not in taken:
                    taken.add(code)
                    return code

        for seq in range(n):
            ab = rng.choices(self.abbatoirs, cum_weights=ab_cum, k=1)[0]
            lo = max(self.start, ab.created + timedelta(days=1))
            hi = now - timedelta(hours=3)
            if lo >= hi:
                lo = hi - timedelta(days=2)
            t0 = self.daypart(self.skew(lo, hi, 0.6), hi, 'farm')
            sp = rng.choices(ab.species, cum_weights=ab.species_cum, k=1)[0]
            P = SPECIES[sp]
            live0 = int(rng.triangular(P['weight'][0], P['weight'][2], P['weight'][1]) * 100)
            age = rng.triangular(P['age'][0], P['age'][2], P['age'][1])
            a = Rec(ab=ab, species=sp, t0=t0, breed=rng.choice(P['breeds']), gender=rng.choice(['male', 'female', 'unknown', 'male', 'female']),
                    age=Decimal(f'{age:.2f}'), birth=(t0 - timedelta(days=age * 30.44)).date(),
                    code=new_code('ANIMAL', taken_animals), tag=f'{ab.tag}-{seq + 1:04d}',
                    photo=None, health='healthy', slaughtered=False, slaughtered_at=None,
                    transferred_to=None, transferred_at=None, received_by=None, received_at=None,
                    parts=[], carcass=None, weights=[(t0, live0)], rej=None, appeal=None)
            if rng.random() < 0.35 and self.photos:
                a.photo = f'animal_photos/mock_{sp}_{rng.randint(1, 3)}.jpg'
            lag = rng.uniform(*P['lag'])
            t_sl = self.advance(t0, lag, lag, 'farm') if rng.random() < 0.84 else None
            if t_sl is not None and t_sl > now - timedelta(minutes=30):
                t_sl = None

            if t_sl is None:
                # still on the farm: periodic weigh-ins, occasional health events
                w = live0
                for k in range(1, min(6, int((now - t0).days // 21)) + 1):
                    w = min(int(w * (1 + rng.uniform(0, 0.04))), 99000)
                    a.weights.append((min(t0 + timedelta(days=21 * k + rng.uniform(-2, 2)), now - timedelta(hours=1)), w))
                r = rng.random()
                a.health = 'healthy' if r < 0.95 else rng.choice(['sick', 'sick', 'injured', 'quarantine'])
                a.live_c = a.weights[-1][1]
            else:
                a.slaughtered, a.slaughtered_at = True, t_sl
                final = live0
                if lag >= 7:
                    gain = rng.uniform(0.0, 0.05)
                    for u in sorted(rng.uniform(0.2, 0.8) for _ in range(rng.randint(0, 2))):
                        a.weights.append((t0 + (t_sl - t0) * u, int(live0 * (1 + gain * u))))
                    final = int(live0 * (1 + gain))
                    if final != live0:
                        a.weights.append((t_sl - timedelta(minutes=30), final))
                a.live_c = final
                self._carcass(a, P, t_sl)
                self._move(a, ab)
            self.animals.append(a)

        self.assign(Animal, self.animals, key=lambda x: (x.t0, x.code))
        self.assign(SlaughterPart, self.parts, key=lambda x: (x.animal.id, x.type))

    def _carcass(self, a, P, t_sl):
        rng = self.rng
        live = a.live_c
        total = int(live * rng.uniform(*P['yld']))
        head = max(1, int(live * P['head'] * rng.uniform(0.9, 1.1)))
        feet = max(1, int(live * P['feet'] * rng.uniform(0.9, 1.1)))
        specs = []
        if rng.random() < P['split']:
            ctype = 'split'
            organs = max(1, int(live * P['organs'] * rng.uniform(0.9, 1.1)))
            rest = total - head - feet - organs
            left = int(rest * rng.uniform(0.49, 0.51))
            right = rest - left
            specs = [('left_carcass', left), ('right_carcass', right), ('head', head), ('feet', feet),
                     ('internal_organs', organs)]
            c = Rec(animal=a, type=ctype, head=head, feet=feet, whole=None, left=left, right=right, organs=organs,
                    created=t_sl)
            meas = {'head_weight': head, 'feet_weight': feet, 'left_carcass_weight': left,
                    'right_carcass_weight': right, 'organs_weight': organs}
        else:
            ctype = 'whole'
            whole = total - head - feet
            specs = [('whole_carcass', whole), ('head', head), ('feet', feet)]
            c = Rec(animal=a, type=ctype, head=head, feet=feet, whole=whole, left=None, right=None, organs=None,
                    created=t_sl)
            meas = {'head_weight': head, 'feet_weight': feet, 'whole_carcass_weight': whole}
        c.total = total
        c.measurements = {k: {'value': float(D(v)), 'unit': 'kg'} for k, v in meas.items()}
        a.carcass = c
        self.carcasses.append(c)
        for ptype, w in specs:
            p = Rec(animal=a, type=ptype, weight_c=w, remaining_c=w, created=t_sl,
                    code=None, transferred_to=None, transferred_at=None, received_by=None, received_at=None,
                    used=False, rej=None, appeal=None, products=0)
            p.code = f'PART_{rng.getrandbits(48):012X}'
            while p.code in self.taken['part_ids']:
                p.code = f'PART_{rng.getrandbits(48):012X}'
            self.taken['part_ids'].add(p.code)
            a.parts.append(p)
            self.parts.append(p)

    def _pick_unit(self, ab, t):
        cands = [u for u in ab.units if u.created <= t] or [u for u in self.units if u.created <= t]
        if not cands:
            cands = self.units
        return self.rng.choices(cands, weights=[u.weight for u in cands], k=1)[0]

    def _move(self, a, ab):
        """Transfer / receive / reject for one slaughtered animal (or its parts)."""
        rng, now = self.rng, self.now
        t_sl = a.slaughtered_at
        if rng.random() > 0.93:
            return                                          # still waiting at the abattoir
        if rng.random() < 0.88 or len(a.parts) < 3:
            t_tr = self.advance(t_sl, 0.05, 3.0, 'farm')
            if t_tr > now:
                return
            unit = self._pick_unit(ab, t_tr)
            a.transferred_to, a.transferred_at = unit, t_tr
            for p in a.parts:
                p.transferred_to, p.transferred_at = unit, t_tr
            if rng.random() < 0.94:
                t_rc = self.advance(t_tr, 0.05, 2.5, 'work')
                if t_rc <= now:
                    rcv = self.receiver(unit, t_rc)
                    if rng.random() < 0.04:
                        self._reject(a, None, unit, rcv, t_rc)
                    else:
                        a.received_by, a.received_at = rcv, t_rc
                        for p in a.parts:
                            p.received_by, p.received_at = rcv, t_rc
                        if rng.random() < 0.01:
                            p = rng.choice(a.parts)
                            self._reject(a, p, unit, rcv, t_rc + timedelta(minutes=rng.randint(5, 90)))
            return
        # part-by-part transfer: some parts leave now, the rest later, somewhere else, or never
        shuffled = a.parts[:]
        rng.shuffle(shuffled)
        k = rng.randint(1, len(shuffled) - 1)
        groups = [shuffled[:k], shuffled[k:]]
        t_prev, all_moved, last = t_sl, True, (None, None)
        for gi, grp in enumerate(groups):
            if gi == 1 and rng.random() < 0.45:
                all_moved = False
                break
            t_tr = self.advance(t_prev, 0.05 if gi == 0 else 0.5, 3.0 if gi == 0 else 8.0, 'farm')
            if t_tr > now:
                all_moved = False
                break
            unit = self._pick_unit(ab, t_tr)
            for p in grp:
                p.transferred_to, p.transferred_at = unit, t_tr
            last, t_prev = (unit, t_tr), t_tr
            if rng.random() < 0.94:
                t_rc = self.advance(t_tr, 0.05, 2.5, 'work')
                if t_rc <= now:
                    rcv = self.receiver(unit, t_rc)
                    for p in grp:
                        if rng.random() < 0.03:
                            self._reject(a, p, unit, rcv, t_rc)
                        else:
                            p.received_by, p.received_at = rcv, t_rc
        if all_moved and last[0] is not None:
            a.transferred_to, a.transferred_at = last

    def _reject(self, a, part, unit, rcv, t):
        """Reject an animal (part=None) or one of its parts: it goes back to the abattoir, as in the real flow."""
        rng = self.rng
        t = min(t, self.now - timedelta(minutes=1))
        cat = rng.choices(list(REJECTION_REASONS), weights=[34, 18, 22, 10, 10, 6], k=1)[0]
        spec = rng.choice(REJECTION_REASONS[cat])
        notes = rng.choice(['Checked on arrival.', 'Does not match the delivery note.', 'Flagged by the inspector.',
                            'See attached photos.', ''])
        rej = Rec(category=cat, specific=spec, notes=notes, by=rcv, at=t, unit=unit)
        first = part if part is not None else a
        rej.sent_to, rej.sent_at = first.transferred_to, first.transferred_at   # the hand-over that is being undone
        targets = [part] if part is not None else [a] + a.parts
        for x in targets:
            x.transferred_to = x.transferred_at = x.received_by = x.received_at = None
        item = part if part is not None else a
        item.rej = rej
        if part is not None and a.transferred_to is not None and not any(p.transferred_to for p in a.parts):
            a.transferred_to = a.transferred_at = None
        self.rejections.append(Rec(animal=None if part is not None else a, part=part, rej=rej, abbatoir=a.ab))
        if rng.random() < 0.5:                              # the farmer appeals
            at = t + timedelta(days=rng.uniform(0.2, 3))
            if at <= self.now:
                ap = Rec(at=at, status='pending', resolved_at=None,
                         notes=rng.choice(['The animal was in good health when it left the farm.',
                                           'Documents were attached to the transfer.',
                                           'Please re-inspect, the weight was verified on site.']))
                if rng.random() < 0.7:
                    rt = at + timedelta(days=rng.uniform(1, 5))
                    if rt <= self.now:
                        ap.status = 'approved' if rng.random() < 0.4 else 'denied'
                        ap.resolved_at = rt
                item.appeal = ap

    # ---- products, stock ---------------------------------------------------------------------
    def _products(self):
        rng, now = self.rng, self.now
        self.products, self.inventory, self.waste_extra = [], [], []
        for p in self.parts:
            if p.received_at is None:
                continue
            age_days = (now - p.received_at).total_seconds() / 86400
            if rng.random() > (0.93 if age_days > 7 else 0.6 if age_days > 2 else 0.2):
                continue
            sp = p.animal.species
            P = SPECIES[sp]
            unit = p.transferred_to
            t_made = self.advance(p.received_at, 0.1, 3.0, 'work')
            if t_made > now:
                continue
            if p.type in ('whole_carcass', 'left_carcass', 'right_carcass'):
                k = rng.randint(*P['cuts_n']) if p.weight_c > 600 else rng.randint(1, 2)
                names = rng.sample(P['cuts'], min(k, len(P['cuts'])))
                cat = CATEGORY_OF[sp]
            else:
                label = P['label']
                if p.type == 'head':
                    names = [f'{label} Head']
                elif p.type == 'feet':
                    names = [f'{label} Feet' if sp == 'chicken' else f'{label} Trotters']
                else:
                    names = [f'{label} {rng.choice(ORGAN_NAMES)}']
                cat = 'Offal & Organs'
            use = p.weight_c if rng.random() < 0.7 else int(p.weight_c * rng.uniform(0.55, 0.95))
            names = names[:max(1, use // 20)]
            shares = [rng.uniform(0.5, 1.5) for _ in names]
            pieces = [max(1, int(use * s / sum(shares))) for s in shares]
            pieces[-1] = max(1, use - sum(pieces[:-1]))
            used = sum(pieces)
            if used > p.weight_c:                           # rounding guard
                pieces[-1] -= used - p.weight_c
                used = p.weight_c
            for i, (name, w) in enumerate(zip(names, pieces)):
                if w < 1:
                    continue
                created = t_made + timedelta(minutes=2 * i)
                day = created.astimezone(self.tz).date()
                unit.seq[day] += 1
                price = max(1500, roundto(unit.species_base[sp] * cut_multiplier(name) * rng.uniform(0.97, 1.03), 500))
                pr = Rec(unit=unit, animal=p.animal, part=p, ptype='meat', name=name, orig_c=w, sold_c=0,
                         price=price, created=created, category=unit.cats[cat],
                         batch=f'B{day:%y%m%d}-U{unit.idx:02d}-{unit.seq[day]:03d}', external=False,
                         shop=None, transferred_at=None, received_shop=None, received_at=None, received_c=0,
                         rej_status=None, rej_by=None, rej_at=None, rej_reason=None, rejected_c=0, inv=None,
                         qr=None)
                pr.description = (f'Fresh {name.lower()} from {sp} {p.animal.tag}, processed at {unit.name}.')
                self.products.append(pr)
                p.products += 1
                self._ship(pr, unit)
            p.remaining_c = p.weight_c - used
            p.used = p.remaining_c <= 0
            if p.used and p.type == 'whole_carcass' and rng.random() < 0.15:
                self.waste_extra.append(Rec(kind='trimming', stage='processing_unit', part=p, unit=unit,
                                            c=max(1, int(p.weight_c * rng.uniform(0.01, 0.04))), at=t_made,
                                            notes='Trimmed fat and sinew.', product=None, shop=None))

        # opening stock bought from outside vendors
        for _ in range(max(3, round(0.025 * len(self.products)))):
            unit = self.rng.choices(self.units, weights=[u.weight for u in self.units], k=1)[0]
            ptype, name, cat = rng.choice(EXTERNAL_PRODUCTS)
            created = self.daypart(self.skew(max(self.start, unit.created + timedelta(days=1)),
                                             now - timedelta(days=1), 0.8), now, 'work')
            w = rng.randint(2000, 50000)
            price = roundto(rng.uniform(2500, 9000), 100)
            pr = Rec(unit=unit, animal=None, part=None, ptype=ptype, name=name, orig_c=w, sold_c=0, price=price,
                     created=created, category=unit.cats[cat],
                     batch=f'EXT-{created:%y%m%d}-{rng.randint(1, 999):03d}', external=True,
                     vendor=rng.choice(VENDORS), vendor_id=rng.randint(1, 20), shop=None, transferred_at=None,
                     received_shop=None, received_at=None, received_c=0, rej_status=None, rej_by=None, rej_at=None,
                     rej_reason=None, rejected_c=0, inv=None, qr=None)
            pr.description = f'{name} bought from {pr.vendor}.'
            self.products.append(pr)
            self._ship(pr, unit)

        self.assign(Product, self.products, key=lambda x: (x.created, x.batch, x.name))

    def _ship(self, pr, unit):
        """Move a product to a shop and let the shop receive or reject it, as far as `now` allows."""
        rng, now = self.rng, self.now
        if rng.random() > 0.9:
            return
        t_x = self.advance(pr.created, 0.1, 3.0, 'work')
        if t_x > now:
            return
        shops = [s for s in unit.partner_shops if s.created <= t_x]
        if not shops:
            return
        shop = rng.choices(shops, weights=[s.weight for s in shops], k=1)[0]
        pr.shop, pr.transferred_at = shop, t_x
        roll = rng.random()
        if roll >= 0.965:                                   # sent, not received yet
            return
        t_r = self.advance(t_x, 0.05, 2.0, 'retail')
        if t_r > now:
            return
        if roll >= 0.93:                                    # the shop turns it down
            pr.rej_status, pr.rej_by, pr.rej_at = 'rejected', self.seller(shop, t_r), t_r
            pr.rej_reason = rng.choice(SHOP_REJECT_REASONS)
            pr.rejected_c = pr.orig_c
            return
        pr.received_shop, pr.received_at, pr.received_c = shop, t_r, pr.orig_c
        inv = Rec(shop=shop, product=pr, received_c=pr.orig_c, sold_c=0, at=t_r, last=t_r)
        pr.inv = inv
        self.inventory.append(inv)
        if shop.first_stock_at is None or t_r < shop.first_stock_at:
            shop.first_stock_at = t_r
        if rng.random() < 0.006:
            self.waste_extra.append(Rec(kind='spoilage', stage='shop', part=None, unit=None, shop=shop, product=pr,
                                        c=max(1, int(pr.orig_c * rng.uniform(0.05, 0.2))),
                                        at=t_r + timedelta(days=rng.uniform(1, 6)), notes='Spoiled in cold room.'))

    # ---- sales ---------------------------------------------------------------------------------
    def _sales(self):
        rng, now = self.rng, self.now
        self.sales = []
        stocked = [s for s in self.shops if s.first_stock_at is not None]
        if not stocked:
            return
        for inv in self.inventory:
            inv.shop.inv.append(inv)
        total = round(12000 * self.scale)
        shop_cum = cum([s.weight for s in stocked])
        times = defaultdict(list)
        for _ in range(total):
            shop = rng.choices(stocked, cum_weights=shop_cum, k=1)[0]
            lo = shop.first_stock_at + timedelta(hours=2)
            hi = now - timedelta(minutes=5)
            if lo >= hi:
                continue
            for _try in range(6):
                t = self.skew(lo, hi, 0.7)
                if rng.random() < RETAIL_WEEKDAY[t.astimezone(self.tz).weekday()] / 1.5:
                    break
            times[shop.idx].append(self.daypart(t, hi, 'retail'))

        sizes = [0.25, 0.5, 0.75, 1, 1.5, 2, 3, 5]
        size_w = [8, 18, 12, 24, 14, 12, 8, 4]
        for shop in stocked:
            items = sorted(shop.inv, key=lambda i: i.at)
            ptr, avail = 0, []
            for t in sorted(times[shop.idx]):
                while ptr < len(items) and items[ptr].at <= t:
                    avail.append(items[ptr])
                    ptr += 1
                avail = [i for i in avail if i.received_c - i.sold_c >= 25]
                if not avail:
                    continue
                n_items = rng.choices([1, 2, 3, 4, 5], weights=[40, 30, 18, 8, 4], k=1)[0]
                chosen = []
                for _i in range(min(n_items, len(avail))):
                    pool = avail[:max(1, int(len(avail) * 0.6))] if rng.random() < 0.7 else avail
                    inv = rng.choice(pool)
                    if inv not in chosen:
                        chosen.append(inv)
                lines = []
                for inv in chosen:
                    want = int(rng.choices(sizes, weights=size_w, k=1)[0] * 100)
                    want = min(want, inv.received_c - inv.sold_c)
                    if want < 1:
                        continue
                    price = max(500, roundto(inv.product.price * shop.markup, 100))
                    inv.sold_c += want
                    inv.last = t
                    inv.product.sold_c += want
                    lines.append(Rec(inv=inv, w=want, price=price, sub=Decimal(want * price) / 100))
                if not lines:
                    continue
                named = rng.random() < 0.3
                first, last = self.person()
                sale = Rec(shop=shop, by=self.seller(shop, t), created=t, lines=lines,
                           customer=f'{first} {last}' if named else None,
                           phone=self.phone() if named and rng.random() < 0.8 else None,
                           method=rng.choices(['cash', 'mobile_money', 'card'], weights=[70, 22, 8], k=1)[0],
                           uuid=uuid.UUID(int=rng.getrandbits(128), version=4), qr='')
                sale.total = sum((ln.sub for ln in lines), Decimal(0))
                self.sales.append(sale)
        self.assign(Sale, self.sales, key=lambda x: (x.created, x.shop.idx))

    # ---- invoices ------------------------------------------------------------------------------
    def _invoices(self):
        rng, now = self.rng, self.now
        self.invoices, self.payments = [], []
        stocked = [s for s in self.shops if s.inv]
        if not stocked:
            return
        total = round(0.06 * len(self.sales))
        shop_cum = cum([s.weight for s in stocked])
        terms = [('immediate', 0), ('net_7', 7), ('net_15', 15), ('net_30', 30), ('net_60', 60)]
        for _ in range(total):
            shop = rng.choices(stocked, cum_weights=shop_cum, k=1)[0]
            lo = shop.first_stock_at + timedelta(days=1)
            hi = now - timedelta(hours=2)
            if lo >= hi:
                continue
            created = self.daypart(self.skew(lo, hi, 0.75), hi, 'work')
            available = [i for i in shop.inv if i.at <= created]
            if not available:
                continue
            term, days = rng.choices(terms, weights=[15, 20, 20, 35, 10], k=1)[0]
            inv_date = created.astimezone(self.tz).date()
            customer = rng.choice(B2B_CUSTOMERS)
            tax_rate = Decimal('18.00')
            lines = []
            for _i in range(rng.randint(1, 5)):
                it = rng.choice(available)
                w = rng.randint(500, 6000)
                price = max(500, roundto(it.product.price * shop.markup * 0.95, 100))
                lines.append(Rec(product=it.product, w=w, price=price, sub=Decimal(w * price) / 100))
            subtotal = sum((ln.sub for ln in lines), Decimal(0))
            discount = Decimal(roundto(float(subtotal) * rng.choice([0, 0, 0, 0.03, 0.05]), 100))
            tax = ((subtotal - discount) * tax_rate / 100).quantize(Decimal('0.01'))
            total_amt = subtotal - discount + tax
            due = inv_date + timedelta(days=days)
            age = (now.astimezone(self.tz).date() - due).days
            if age > 15:
                status = rng.choices(['paid', 'partially_paid', 'overdue', 'cancelled', 'completed'],
                                     weights=[60, 8, 18, 4, 10], k=1)[0]
            else:
                status = rng.choices(['pending', 'sent', 'draft', 'paid', 'partially_paid', 'cancelled'],
                                     weights=[25, 25, 10, 25, 10, 5], k=1)[0]
            paid = Decimal(0)
            if status in ('paid', 'completed'):
                paid = total_amt
            elif status == 'partially_paid':
                paid = (total_amt * Decimal(str(round(rng.uniform(0.2, 0.8), 2)))).quantize(Decimal('0.01'))
            inv = Rec(shop=shop, by=self.seller(shop, created), customer=customer, status=status, terms=term,
                      days=days, created=created, date=inv_date, due=due, lines=lines, subtotal=subtotal,
                      discount=discount, tax_rate=tax_rate, tax=tax, total=total_amt, paid=paid,
                      tin=f'{rng.randint(100, 999)}-{rng.randint(100, 999)}-{rng.randint(100, 999)}',
                      phone=self.phone(), seq=0)
            self.invoices.append(inv)
            if paid > 0:
                parts = [paid] if rng.random() < 0.7 or status == 'partially_paid' else None
                if parts is None:
                    first_part = (paid * Decimal('0.5')).quantize(Decimal('0.01'))
                    parts = [first_part, paid - first_part]
                when = created
                for amount in parts:
                    when = min(now - timedelta(minutes=10), self.advance(when, 0.2, max(2, days + 6), 'work'))
                    method = rng.choices(['bank_transfer', 'mobile_money', 'cash', 'cheque'],
                                         weights=[40, 35, 20, 5], k=1)[0]
                    self.payments.append(Rec(invoice=inv, amount=amount, method=method, at=when,
                                             ref='' if method in ('cash', 'cheque') else f'TXN{rng.getrandbits(40):010X}'))
        self.assign(Invoice, self.invoices, key=lambda x: (x.created, x.shop.idx))
        numbered = defaultdict(int)                          # per-shop running number, in date order
        for v in sorted(self.invoices, key=lambda x: x.id):
            numbered[v.shop.idx] += 1
            v.seq = numbered[v.shop.idx]
        for s in self.shops:
            s.invoices = numbered[s.idx]

    # ---- waste ----------------------------------------------------------------------------------
    def _waste(self):
        self.waste = []
        for c in self.carcasses:
            a = c.animal
            delta = a.live_c - c.total
            if delta > 0:
                self.waste.append(dict(animal_id=a.id, slaughter_part_id=None, product_id=None,
                                       waste_type='evisceration', stage='abbatoir', weight_kg=D(delta),
                                       expected_weight_kg=D(a.live_c), actual_weight_kg=D(c.total),
                                       auto_generated=True, abbatoir_id=a.ab.id, processing_unit_id=None,
                                       recorded_by_id=None, recorded_at=c.created,
                                       notes='Auto-recorded: live weight minus calculated carcass total.'))
        for w in self.waste_extra:
            self.waste.append(dict(animal_id=w.part.animal.id if w.part else None,
                                   slaughter_part_id=w.part.id if w.part else None,
                                   product_id=w.product.id if w.product else None, waste_type=w.kind, stage=w.stage,
                                   weight_kg=D(w.c), expected_weight_kg=None, actual_weight_kg=None,
                                   auto_generated=False, abbatoir_id=None,
                                   processing_unit_id=w.unit.id if w.unit else None, recorded_by_id=None,
                                   recorded_at=min(w.at, self.now - timedelta(minutes=1)), notes=w.notes))

    # ---- activity feed, notifications, audit trail ----------------------------------------------
    def _feeds(self):
        rng, now = self.rng, self.now
        self.activities, self.notifications, self.audits, self.weight_rows = [], [], [], []
        self.rejections_rows = []

        def activity(user, kind, title, desc, t, entity, etype, meta, route):
            self.activities.append(dict(user_id=user.id, activity_type=kind, title=title, description=desc,
                                        entity_id=entity, entity_type=etype, metadata=meta, target_route=route,
                                        timestamp=t, created_at=t))

        def notify(user, ntype, title, message, t, priority='medium', action='none', data=None):
            read = rng.random() < (0.85 if (now - t).days > 3 else 0.35)
            self.notifications.append(dict(
                user_id=user.id, notification_type=ntype, title=title, message=message, data=data or {},
                priority=priority, action_type=action, is_read=read,
                read_at=min(now, t + timedelta(hours=rng.uniform(0.2, 40))) if read else None, created_at=t))

        for a in self.animals:
            for t, w in a.weights:
                self.weight_rows.append(dict(animal_id=a.id, weight=D(w), recorded_at=t, recorded_by_id=a.ab.id,
                                             note='' if (t, w) == a.weights[0] else 'Routine weigh-in'))
            route = f'/animals/{a.id}'
            activity(a.ab, 'registration', 'Animal registered', f'Registered {a.species} {a.tag} ({D(a.weights[0][1])} kg)',
                     a.t0, a.code, 'animal', {'species': a.species, 'tag': a.tag}, route)
            for t, w in a.weights[1:]:
                if rng.random() < 0.5:
                    activity(a.ab, 'weight_update', 'Weight updated', f'{a.tag} now weighs {D(w)} kg', t, a.code,
                             'animal', {'weight': float(D(w))}, route)
            if a.health != 'healthy':
                activity(a.ab, 'health_update', 'Health status changed', f'{a.tag} is {a.health}',
                         a.weights[-1][0], a.code, 'animal', {'health_status': a.health}, route)
            elif not a.slaughtered and rng.random() < 0.08:
                activity(a.ab, 'vaccination', 'Vaccination recorded', f'{a.tag} vaccinated',
                         a.t0 + timedelta(days=rng.uniform(1, 20)) if a.t0 + timedelta(days=20) < now else a.t0,
                         a.code, 'animal', {}, route)
            if a.slaughtered:
                activity(a.ab, 'slaughter', 'Animal slaughtered', f'{a.tag} slaughtered, carcass {D(a.carcass.total)} kg',
                         a.slaughtered_at, a.code, 'animal', {'carcass_kg': float(D(a.carcass.total))}, route)
            moves = {}
            for x in [a] + a.parts:
                if x.transferred_at is not None:
                    moves.setdefault((x.transferred_to.id, x.transferred_at), x.transferred_to)
            for (uid, t), unit in moves.items():
                activity(a.ab, 'transfer', 'Transferred to processing unit', f'{a.tag} sent to {unit.name}', t, a.code,
                         'animal', {'processing_unit': unit.name}, route)
            recvs = {}
            for x in [a] + a.parts:
                if x.received_at is not None:
                    recvs.setdefault((x.received_by.id, x.received_at), x.transferred_to)
            for (rid, t), unit in recvs.items():
                rcv = next(m.user for m in unit.members if m.user.id == rid)
                activity(rcv, 'receive', 'Received from abattoir', f'Received {a.tag} at {unit.name}', t, a.code,
                         'animal', {'abbatoir': a.ab.username}, route)

        for r in self.rejections:
            rej, ab = r.rej, r.abbatoir
            item = r.part or r.animal
            an = r.part.animal if r.part else r.animal
            label = f'part {r.part.type} of {an.tag}' if r.part else f'animal {an.tag}'
            if rej.sent_at is not None:                     # the transfer that the rejection then undid
                activity(ab, 'transfer', 'Transferred to processing unit', f'{an.tag} sent to {rej.sent_to.name}',
                         rej.sent_at, an.code, 'animal', {'processing_unit': rej.sent_to.name}, f'/animals/{an.id}')
            activity(rej.by, 'other', f'Rejected {label}', f'{rej.category}: {rej.specific}', rej.at,
                     str(item.id), 'slaughter_part' if r.part else 'animal',
                     {'category': rej.category, 'reason': rej.specific}, '')
            notify(ab, 'part_rejected' if r.part else 'animal_rejected',
                   'Slaughter part rejected' if r.part else 'Animal rejected',
                   f'Your {label} was rejected by {rej.unit.name} ({rej.category.replace("_", " ")}).',
                   rej.at, 'high', 'appeal', {'reason': rej.specific})
            ap = item.appeal
            if ap is not None:
                notify(rej.unit.members[0].user, 'appeal_submitted', 'Appeal submitted',
                       f'{ab.first} {ab.last} appealed the rejection of {label}.', ap.at, 'medium', 'respond')
                activity(ab, 'other', 'Appeal submitted', f'Appeal for {label}', ap.at, str(item.id),
                         'slaughter_part' if r.part else 'animal', {}, '')
                if ap.resolved_at is not None:
                    notify(ab, 'appeal_approved' if ap.status == 'approved' else 'appeal_denied',
                           f'Appeal {ap.status}', f'Your appeal for {label} was {ap.status}.', ap.resolved_at, 'high')
                    activity(rej.unit.members[0].user, 'other', f'Appeal {ap.status}', f'Appeal for {label} {ap.status}',
                             ap.resolved_at, str(item.id), 'slaughter_part' if r.part else 'animal', {}, '')
            self.rejections_rows.append(dict(
                animal_id=r.animal.id if r.animal else None, slaughter_part_id=r.part.id if r.part else None,
                category=rej.category, specific_reason=rej.specific, notes=rej.notes, rejected_by_id=rej.by.id,
                processing_unit_id=rej.unit.id, rejected_at=rej.at, metadata={}))

        # membership: invitations, joins, welcome notices
        ip_pool = IP_POOL
        for m in self.unit_members + self.shop_members:
            org_kw = dict(processing_unit_id=m.org.id) if hasattr(m.org, 'cats') else dict(shop_id=m.org.id)
            if m.inviter is not None:
                self.audits.append(dict(performed_by_id=m.inviter.id, affected_user_id=m.user.id, action='user_invited',
                                        description=f'{m.user.username} was invited to {m.org.name} as {m.role}',
                                        old_values={}, new_values={'role': m.role, 'permissions': m.perms},
                                        metadata={}, ip_address=rng.choice(ip_pool), user_agent=rng.choice(BROWSER_AGENTS),
                                        timestamp=m.invited_at, **org_kw))
                notify(m.user, 'invitation', f'Invitation to {m.org.name}',
                       f'You were invited to join {m.org.name} as {m.role}.', m.invited_at, 'medium', 'view')
            self.audits.append(dict(performed_by_id=m.user.id, affected_user_id=m.user.id, action='user_joined',
                                    description=f'{m.user.username} joined {m.org.name}', old_values={}, new_values={},
                                    metadata={}, ip_address=rng.choice(ip_pool), user_agent=rng.choice(BROWSER_AGENTS),
                                    timestamp=m.joined_at, **org_kw))
            if not m.user.complete:
                notify(m.user, 'profile_update', 'Complete your profile',
                       'Add your phone number and address to finish setting up your account.', m.joined_at, 'low', 'view')
        for u in self.users:
            if rng.random() < 0.08:
                self.audits.append(dict(performed_by_id=u.id, affected_user_id=u.id, action='password_changed',
                                        description=f'{u.username} changed their password', old_values={}, new_values={},
                                        metadata={}, ip_address=rng.choice(u.ips), user_agent=self.agent_for(u),
                                        timestamp=min(now - timedelta(hours=1), u.created + timedelta(days=rng.uniform(5, 200))),
                                        processing_unit_id=u.unit.id if u.unit else None,
                                        shop_id=u.shop.id if u.shop else None))
            if rng.random() < 0.15:
                self.audits.append(dict(performed_by_id=u.id, affected_user_id=u.id, action='profile_updated',
                                        description=f'{u.username} updated their profile', old_values={}, new_values={},
                                        metadata={}, ip_address=rng.choice(u.ips), user_agent=self.agent_for(u),
                                        timestamp=min(now - timedelta(hours=1), u.created + timedelta(days=rng.uniform(1, 120))),
                                        processing_unit_id=u.unit.id if u.unit else None,
                                        shop_id=u.shop.id if u.shop else None))

        # system-wide notices
        notices = [('maintenance', 'Scheduled maintenance', 'The system will be briefly unavailable on Sunday night.', 'medium'),
                   ('system_alert', 'New version available', 'Please update the app to get the latest improvements.', 'low'),
                   ('system_alert', 'Reminder: record weights at slaughter', 'Carcass weights are required before transfer.', 'medium')]
        for k, (ntype, title, msg, prio) in enumerate(notices):
            t = self.start + (now - self.start) * ((k + 1) / (len(notices) + 1))
            for u in self.users:
                if u.usable or rng.random() < 0.3:
                    notify(u, ntype, title, msg, max(t, u.created + timedelta(hours=1)), prio)

    # ---- sign-ins -------------------------------------------------------------------------------
    def _logins(self):
        rng, now = self.rng, self.now
        self.sec, self.last_seen = [], {}
        users = self.users
        u_cum = cum([u.login_weight * (2.0 if u.usable else 1.0) for u in users])
        n_login = round(11000 * self.scale)

        def log(user, ev, sev, desc, t, ip, agent, meta, resource='/api/v2/auth/login/', action='login'):
            self.sec.append(dict(user_id=user.id if user else None, event_type=ev, severity=sev, description=desc,
                                 ip_address=ip, user_agent=agent, resource=resource, action=action, metadata=meta,
                                 timestamp=t, processing_unit_id=user.unit.id if user and user.unit else None,
                                 shop_id=user.shop.id if user and user.shop else None))

        for _ in range(n_login):
            u = rng.choices(users, cum_weights=u_cum, k=1)[0]
            lo = u.joined if getattr(u, 'joined', None) else u.created
            hi = now - timedelta(minutes=2)
            if lo + timedelta(hours=1) >= hi:
                continue
            t = self.daypart(self.skew(lo + timedelta(hours=1), hi, 0.7), hi, 'any')
            ip, agent = self.ip_for(u), self.agent_for(u)
            log(u, 'login', 'low', f"Successful login for username '{u.username}'", t, ip, agent,
                {'success': True, 'method': 'password'})
            if rng.random() < 0.5:
                self.audits.append(dict(performed_by_id=u.id, affected_user_id=u.id, action='user_login',
                                        description=f'{u.username} logged in', old_values={}, new_values={}, metadata={},
                                        ip_address=ip, user_agent=agent, timestamp=t,
                                        processing_unit_id=u.unit.id if u.unit else None,
                                        shop_id=u.shop.id if u.shop else None))
            out_at = t + timedelta(minutes=rng.randint(3, 90))
            if rng.random() < 0.12 and out_at <= now:
                log(u, 'logout', 'low', f"User '{u.username}' logged out", out_at,
                    ip, agent, {'success': True}, '/api/v2/auth/logout/', 'logout')
            if self.last_seen.get(u.id, lo) <= t:
                self.last_seen[u.id] = t
            if t > (u.last_login or lo):
                u.last_login = t

        # mistyped credentials
        usernames = [u.username for u in users]
        for _ in range(round(0.045 * n_login)):
            known = rng.random() < 0.6
            u = rng.choices(users, cum_weights=u_cum, k=1)[0] if known else None
            lo = (u.joined if u is not None and getattr(u, 'joined', None) else self.start)
            hi = now - timedelta(minutes=2)
            if lo >= hi:
                continue
            t = self.daypart(self.skew(lo, hi, 0.7), hi, 'any')
            if known:
                typed, reason = u.username, 'wrong password'
                ip, agent = self.ip_for(u), self.agent_for(u)
            else:
                base = rng.choice(usernames)
                typed = rng.choice([base[:-1], base + '1', base.replace('mock_', ''), rng.choice(FIRST).lower()])
                reason = rng.choice(['user not found', 'no active account found with the given credentials'])
                ip, agent = rng.choice(IP_POOL), rng.choice(APP_AGENTS + BROWSER_AGENTS)
            log(u, 'failed_login', 'medium', f"failed login attempt for username '{typed}' reason: {reason}", t, ip,
                agent, {'success': False, 'reason': reason, 'username': typed}, action='login_failed')

        # a few brute-force bursts from a single address
        for _ in range(max(2, round(8 * self.scale))):
            ip = rng.choice(IP_POOL)
            t = min(self.daypart(self.skew(self.start, now - timedelta(days=1), 0.8), now, 'any'),
                    now - timedelta(hours=1))
            for k in range(rng.randint(6, 15)):
                typed = rng.choice(['admin', 'root', 'test', 'user1', 'manager', 'administrator'])
                log(None, 'failed_login', 'medium', f"failed login attempt for username '{typed}' reason: user not found",
                    t + timedelta(seconds=20 * k), ip, 'python-requests/2.32.3',
                    {'success': False, 'reason': 'user not found', 'username': typed}, action='login_failed')
            log(None, 'suspicious_activity', 'high', f'Multiple failed login attempts from {ip}',
                t + timedelta(minutes=6), ip, 'python-requests/2.32.3', {'attempts': k + 1}, action='brute_force')

        for u in rng.sample(users, max(1, len(users) // 12)):
            t = min(now - timedelta(hours=1), u.created + timedelta(days=rng.uniform(10, 250)))
            log(u, 'password_change', 'low', f"Password changed for '{u.username}'", t, rng.choice(u.ips),
                self.agent_for(u), {'success': True}, '/api/v2/auth/password/', 'password_change')


# ---------------------------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------------------------
class Command(BaseCommand):
    help = 'Create a large, coherent set of mock data (non-production environments only)'

    def add_arguments(self, parser):
        parser.add_argument('--scale', type=float, default=1.0,
                            help='Volume multiplier. 1.0 = about 3,000 animals, 6,000 products, 12,000 sales '
                                 '(roughly 120k rows, 40 MB). Default 1.0')
        parser.add_argument('--months', type=int, default=18, help='How far back the history reaches (default 18)')
        parser.add_argument('--seed', type=int, default=42, help='Random seed: same seed, same data (default 42)')
        parser.add_argument('--password', default='11111111',
                            help='Password of the sign-in accounts (the heaviest accounts of each role). '
                                 'All other mock accounts get an unusable password. Default 11111111')
        parser.add_argument('--featured', type=int, default=5,
                            help='How many of the heaviest accounts per role can sign in (default 5)')
        parser.add_argument('--qr-products', type=int, default=400, help='Write QR images for the newest N products')
        parser.add_argument('--qr-sales', type=int, default=200, help='Write QR images for the newest N sales')
        parser.add_argument('--no-photos', action='store_true', help='Do not create the placeholder animal photos')
        parser.add_argument('--min-free-mb', type=int, default=500, help='Refuse to run if less than this stays free')
        parser.add_argument('--reset', action='store_true', help='Delete the previous mock data first')
        parser.add_argument('--reset-only', action='store_true', help='Only delete the previous mock data')
        parser.add_argument('--dry-run', action='store_true', help='Generate in memory, write nothing')

    # ---- guards ------------------------------------------------------------------------------
    def _guard(self):
        if os.environ.get('ALLOW_MOCK_DATA') != '1':
            raise CommandError('Refusing to run: ALLOW_MOCK_DATA=1 is not set in this environment. '
                               'Only the staging / dev / demo environments set it; never production.')
        site = (getattr(settings, 'SITE_URL', '') or '').lower()
        if any(h in site for h in PRODUCTION_HOSTS):
            raise CommandError(f'Refusing to run: SITE_URL ({site}) is the production address.')

    def _check_disk(self, scale, min_free_mb):
        db = settings.DATABASES['default']['NAME']
        path = str(db)
        if not os.path.isfile(path):
            return
        free_mb = shutil.disk_usage(os.path.dirname(path)).free / 1048576
        need = 45 * scale + 10
        if free_mb - need < min_free_mb:
            raise CommandError(f'Not enough disk: {free_mb:.0f} MB free, this run needs about {need:.0f} MB and '
                               f'{min_free_mb} MB must stay free (--min-free-mb).')

    # ---- reset ---------------------------------------------------------------------------------
    def _reset(self):
        users = list(User.objects.filter(username__startswith=MOCK_USER_PREFIX).values_list('id', flat=True))
        units = list(ProcessingUnit.objects.filter(license_number__startswith=MOCK_LICENSE_PREFIX).values_list('id', flat=True))
        shops = list(Shop.objects.filter(business_license__startswith=MOCK_LICENSE_PREFIX).values_list('id', flat=True))
        doc_ip = Q()
        for p in DOC_IP_PREFIXES:
            doc_ip |= Q(ip_address__startswith=p)
        steps = [
            (Notification, Q(user__in=users)),
            (Activity, Q(user__in=users)),
            (SecurityLog, Q(user__in=users) | doc_ip),
            (UserAuditLog, Q(affected_user__in=users) | Q(performed_by__in=users) | doc_ip),
            (InvoicePayment, Q(invoice__shop__in=shops)),
            (InvoiceItem, Q(invoice__shop__in=shops)),
            (SaleItem, Q(sale__shop__in=shops)),
            (Sale, Q(shop__in=shops)),
            (Invoice, Q(shop__in=shops)),
            (Inventory, Q(shop__in=shops)),
            (Waste, Q(animal__abbatoir__in=users) | Q(processing_unit__in=units) | Q(abbatoir__in=users)
             | Q(product__processing_unit__in=units) | Q(slaughter_part__animal__abbatoir__in=users)),
            (RejectionReason, Q(animal__abbatoir__in=users) | Q(processing_unit__in=units)),
            (Product, Q(processing_unit__in=units) | Q(animal__abbatoir__in=users)),
            (SlaughterPart, Q(animal__abbatoir__in=users)),
            (CarcassMeasurement, Q(animal__abbatoir__in=users)),
            (AnimalWeightRecord, Q(animal__abbatoir__in=users)),
            (Animal, Q(abbatoir__in=users)),
            (ProductCategory, Q(processing_unit__in=units)),
            (ShopSettings, Q(shop__in=shops)),
            (ProcessingUnitUser, Q(user__in=users) | Q(processing_unit__in=units)),
            (ShopUser, Q(user__in=users) | Q(shop__in=shops)),
            (UserProfile, Q(user__in=users)),
            (User, Q(id__in=users)),
            (ProcessingUnit, Q(id__in=units)),
            (Shop, Q(id__in=shops)),
        ]
        with transaction.atomic():
            for model, cond in steps:
                qs = model.objects.filter(cond)
                n = qs.count()
                if n:
                    qs._raw_delete(qs.db)
                    self.stdout.write(f'  removed {n:>7} {model.__name__}')
            # Fail here, naming the offending table and row, if anything still points at a deleted row
            # (otherwise SQLite only reports "FOREIGN KEY constraint failed" at commit). Nothing is removed then.
            connection.check_constraints()
        self.stdout.write(self.style.SUCCESS('Previous mock data removed.'))

    # ---- main ----------------------------------------------------------------------------------
    def handle(self, *args, **o):
        self._guard()
        if not 0 < o['scale'] <= 10:
            raise CommandError('--scale must be above 0 and at most 10')
        dry = o['dry_run']
        if o['reset'] or o['reset_only']:
            if dry:
                self.stdout.write('(dry run: nothing removed)')
            else:
                self._reset()
            if o['reset_only']:
                return
        elif User.objects.filter(username__startswith=MOCK_USER_PREFIX).exists():
            raise CommandError('Mock data is already present. Use --reset to replace it, or --reset-only to remove it.')
        if not dry:
            self._check_disk(o['scale'], o['min_free_mb'])

        models = [User, ProcessingUnit, Shop, ProductCategory, Animal, SlaughterPart, Product, Sale, Invoice]
        first_ids = {m: (m.objects.aggregate(x=Max('id'))['x'] or 0) + 1 for m in models}
        taken = dict(unit_names=set(ProcessingUnit.objects.values_list('name', flat=True)),
                     shop_names=set(Shop.objects.values_list('name', flat=True)),
                     usernames=set(User.objects.values_list('username', flat=True)),
                     animal_ids=set(Animal.objects.values_list('animal_id', flat=True)),
                     part_ids=set(SlaughterPart.objects.values_list('part_id', flat=True)))
        world = World(scale=o['scale'], months=o['months'], seed=o['seed'], now=timezone.now(),
                      password_hash=make_password(o['password']), site_url=settings.SITE_URL,
                      featured=o['featured'], taken=taken, first_ids=first_ids, photos=not o['no_photos'])
        t0 = time.time()
        self.stdout.write(f'Generating (scale {o["scale"]}, {o["months"]} months, seed {o["seed"]}) ...')
        world.build()
        self.stdout.write(f'  built in {time.time() - t0:.1f}s')
        if not dry:
            t1 = time.time()
            self._insert(world, o)
            if not o['no_photos']:
                self._make_photos()
            self.stdout.write(f'  inserted in {time.time() - t1:.1f}s')
        else:
            self._count_only(world)
        self._report(world, o, dry)

    # ---- insertion -----------------------------------------------------------------------------
    def _put(self, world, label, model, rows, make, chunk=2000):
        world.counts[label] += len(rows)
        # One short transaction per chunk, so the environment's own requests are never blocked behind a long
        # write lock. If a run is interrupted, --reset removes the partial data.
        for i in range(0, len(rows), chunk):
            with transaction.atomic():
                model.objects.bulk_create([make(r) for r in rows[i:i + chunk]], batch_size=500)

    def _count_only(self, w):
        for label, rows in (('users', w.users), ('processing units', w.units), ('shops', w.shops),
                            ('animals', w.animals), ('slaughter parts', w.parts), ('products', w.products),
                            ('inventory', w.inventory), ('sales', w.sales), ('invoices', w.invoices),
                            ('activity feed', w.activities), ('notifications', w.notifications),
                            ('security log', w.sec), ('audit log', w.audits), ('waste records', w.waste)):
            w.counts[label] = len(rows)

    def _insert(self, w, o):
        put = lambda *a, **k: self._put(w, *a, **k)

        put('processing units', ProcessingUnit, w.units, lambda u: ProcessingUnit(
            id=u.id, name=u.name, description=f'Mock processing unit in {u.region}.', location=f'{u.region}, Tanzania',
            latitude=u.lat, longitude=u.lon, contact_email=u.email, contact_phone=u.phone,
            license_number=u.license, is_active=True, created_at=u.created))
        put('shops', Shop, w.shops, lambda s: Shop(
            id=s.id, name=s.name, description=f'Mock shop in {s.region}.', location=f'{s.region}, Tanzania',
            latitude=s.lat, longitude=s.lon, contact_email=s.email, contact_phone=s.phone,
            business_license=s.license, tax_id=s.tin, is_active=True, created_at=s.created))
        put('shop settings', ShopSettings, w.shops, lambda s: ShopSettings(
            shop_id=s.id, tax_enabled=True, tax_rate=Decimal('18.00'), tax_label='VAT', currency='TZS',
            company_name=s.name, company_header=s.name, company_footer='Thank you for shopping with us.',
            invoice_prefix='INV', next_invoice_number=s.invoices + 1, receipt_prefix='RCP', next_receipt_number=1,
            business_email=s.email, business_phone=s.phone, business_address=f'{s.region}, Tanzania', tax_id=s.tin,
            bank_name=w.rng.choice(BANKS), bank_account_name=s.name, bank_account_number=f'MOCK-ACCT-{s.idx:04d}',
            mobile_money_number=s.phone, mobile_money_provider=w.rng.choice(MOBILE_PROVIDERS)))
        put('product categories', ProductCategory, w.categories, lambda c: ProductCategory(
            id=c.id, name=c.name, description=f'{c.name} products', processing_unit_id=c.unit.id, created_at=c.created))

        put('users', User, w.users, lambda u: User(
            id=u.id, username=u.username, first_name=u.first, last_name=u.last, email=u.email, password=u.password,
            is_active=True, is_staff=False, is_superuser=False, date_joined=u.created, last_login=u.last_login))
        put('user profiles', UserProfile, w.users, lambda u: UserProfile(
            user_id=u.id, role=u.role, processing_unit_id=u.unit.id if u.unit else None,
            shop_id=u.shop.id if u.shop else None, is_profile_complete=u.complete,
            profile_completion_step=5 if u.complete else 2, phone=u.phone, address=u.address, bio='',
            latitude=u.lat, longitude=u.lon, preferred_species=getattr(u, 'species', []),
            notification_preferences={'email': True, 'push': True, 'sms': False},
            is_email_verified=u.email_verified, is_phone_verified=u.phone_verified, created_at=u.created))
        put('unit memberships', ProcessingUnitUser, w.unit_members, lambda m: ProcessingUnitUser(
            user_id=m.user.id, processing_unit_id=m.org.id, role=m.role, permissions=m.perms, granular_permissions={},
            invited_by_id=m.inviter.id if m.inviter else None, invited_at=m.invited_at, joined_at=m.joined_at,
            is_active=m.active, is_suspended=m.suspended, suspension_date=m.joined_at + timedelta(days=30) if m.suspended else None,
            suspension_reason='Pending document review.' if m.suspended else None,
            last_active=w.last_seen.get(m.user.id)))
        put('shop memberships', ShopUser, w.shop_members, lambda m: ShopUser(
            user_id=m.user.id, shop_id=m.org.id, role=m.role, permissions=m.perms,
            invited_by_id=m.inviter.id if m.inviter else None, invited_at=m.invited_at, joined_at=m.joined_at,
            is_active=m.active))

        put('animals', Animal, w.animals, lambda a: Animal(
            id=a.id, abbatoir_id=a.ab.id, species=a.species, age=a.age, birth_date=a.birth, live_weight=D(a.live_c),
            remaining_weight=Decimal(0) if a.parts else D(a.live_c), gender=a.gender, notes=None, created_at=a.t0,
            slaughtered=a.slaughtered, slaughtered_at=a.slaughtered_at,
            transferred_to_id=a.transferred_to.id if a.transferred_to else None, transferred_at=a.transferred_at,
            received_by_id=a.received_by.id if a.received_by else None, received_at=a.received_at,
            animal_id=a.code, animal_name=a.tag, breed=a.breed, abbatoir_name=a.ab.farm, health_status=a.health,
            processed=False, photo=a.photo,
            rejection_status='rejected' if a.rej else None, rejection_reason_category=a.rej.category if a.rej else None,
            rejection_reason_specific=a.rej.specific if a.rej else None, rejection_notes=a.rej.notes if a.rej else None,
            rejected_by_id=a.rej.by.id if a.rej else None, rejected_at=a.rej.at if a.rej else None,
            appeal_status=a.appeal.status if a.appeal else None, appeal_notes=a.appeal.notes if a.appeal else None,
            appealed_at=a.appeal.at if a.appeal else None,
            appeal_resolved_at=a.appeal.resolved_at if a.appeal else None))
        put('weight records', AnimalWeightRecord, w.weight_rows, lambda r: AnimalWeightRecord(**r))
        put('carcass measurements', CarcassMeasurement, w.carcasses, lambda c: CarcassMeasurement(
            animal_id=c.animal.id, carcass_type=c.type, head_weight=D(c.head), feet_weight=D(c.feet),
            whole_carcass_weight=D(c.whole) if c.whole is not None else None,
            left_carcass_weight=D(c.left) if c.left is not None else None,
            right_carcass_weight=D(c.right) if c.right is not None else None,
            organs_weight=D(c.organs) if c.organs is not None else None, weight_unit='kg',
            measurements=c.measurements, created_at=c.created))
        put('slaughter parts', SlaughterPart, w.parts, lambda p: SlaughterPart(
            id=p.id, part_id=p.code, animal_id=p.animal.id, part_type=p.type, weight=D(p.weight_c),
            remaining_weight=D(p.remaining_c), weight_unit='kg', created_at=p.created,
            transferred_to_id=p.transferred_to.id if p.transferred_to else None, transferred_at=p.transferred_at,
            received_by_id=p.received_by.id if p.received_by else None, received_at=p.received_at,
            used_in_product=p.used, is_selected_for_transfer=False,
            rejection_status='rejected' if p.rej else None,
            rejection_reason_category=p.rej.category if p.rej else None,
            rejection_reason_specific=p.rej.specific if p.rej else None,
            rejection_notes=p.rej.notes if p.rej else None, rejected_by_id=p.rej.by.id if p.rej else None,
            rejected_at=p.rej.at if p.rej else None, appeal_status=p.appeal.status if p.appeal else None,
            appeal_notes=p.appeal.notes if p.appeal else None, appealed_at=p.appeal.at if p.appeal else None,
            appeal_resolved_at=p.appeal.resolved_at if p.appeal else None))
        put('rejection reasons', RejectionReason, w.rejections_rows, lambda r: RejectionReason(**r))

        # QR images: only for the newest rows, the rest keep an empty qr_code (the app draws QR codes itself)
        site = w.site_url
        newest_products = sorted(w.products, key=lambda x: x.created)[-max(0, o['qr_products']):] if o['qr_products'] else []
        for pr in newest_products:
            pr.qr = write_qr_png(f'{site}/api/v2/product-info/view/{pr.id}/', f'product_qr_{pr.id}.png')
        newest_sales = sorted(w.sales, key=lambda x: x.created)[-max(0, o['qr_sales']):] if o['qr_sales'] else []
        for s in newest_sales:
            s.qr = write_qr_png(f'{site}/api/v2/product-info/view/receipt/{s.uuid}/', f'sale_qr_{s.id}.png')

        def make_product(p):
            sold = p.sold_c
            weight = p.orig_c - sold
            return Product(
                id=p.id, processing_unit_id=p.unit.id, animal_id=p.animal.id if p.animal else None,
                slaughter_part_id=p.part.id if p.part else None, product_type=p.ptype, quantity=D(weight),
                created_at=p.created, name=p.name, batch_number=p.batch, weight=D(weight), weight_unit='kg',
                price=money(p.price), description=p.description, manufacturer=p.unit.name,
                category_id=p.category.id, qr_code=p.qr, is_external_source=p.external,
                external_vendor_id=getattr(p, 'vendor_id', None) if p.external else None,
                external_vendor_name=getattr(p, 'vendor', None) if p.external else None,
                acquisition_price=Decimal(p.orig_c * p.price * 0.8 / 100).quantize(Decimal('0.01')) if p.external else None,
                remaining_weight=D(weight) if p.external else None,
                transferred_to_id=p.shop.id if p.shop else None, transferred_at=p.transferred_at,
                received_by_shop_id=p.received_shop.id if p.received_shop else None, received_at=p.received_at,
                quantity_received=D(p.received_c), weight_received=D(p.received_c),
                rejection_status=p.rej_status, rejection_reason=p.rej_reason, quantity_rejected=D(p.rejected_c),
                weight_rejected=D(p.rejected_c), rejected_by_id=p.rej_by.id if p.rej_by else None,
                rejected_at=p.rej_at)
        put('products', Product, w.products, make_product)
        put('inventory', Inventory, w.inventory, lambda i: Inventory(
            shop_id=i.shop.id, product_id=i.product.id, quantity=D(i.received_c - i.sold_c),
            weight=D(i.received_c - i.sold_c), weight_unit='kg', min_stock_level=Decimal(5),
            last_updated=i.last))

        put('sales', Sale, w.sales, lambda s: Sale(
            id=s.id, shop_id=s.shop.id, sold_by_id=s.by.id, customer_name=s.customer, customer_phone=s.phone,
            total_amount=s.total, payment_method=s.method, created_at=s.created, qr_code=s.qr,
            receipt_uuid=s.uuid))
        sale_items = [(s, ln) for s in w.sales for ln in s.lines]
        put('sale items', SaleItem, sale_items, lambda t: SaleItem(
            sale_id=t[0].id, product_id=t[1].inv.product.id, quantity=D(t[1].w), weight=D(t[1].w), weight_unit='kg',
            unit_price=money(t[1].price), subtotal=t[1].sub))

        put('invoices', Invoice, w.invoices, lambda v: Invoice(
            id=v.id, invoice_number=f'SHP{v.shop.id:03d}-INV-{v.seq:04d}', shop_id=v.shop.id, created_by_id=v.by.id,
            customer_name=v.customer, customer_phone=v.phone, customer_email=f'accounts+{v.id}@mock.invalid',
            customer_address=f'{w.rng.choice(STREETS)}, {v.shop.region}', customer_tin=v.tin,
            customer_ref=f'PO-{v.id:05d}', status=v.status, payment_terms=v.terms, subtotal=v.subtotal,
            tax_rate=v.tax_rate, tax_amount=v.tax, discount_amount=v.discount, total_amount=v.total,
            amount_paid=v.paid, invoice_date=v.date, due_date=v.due, notes='',
            terms_and_conditions='Goods remain the property of the seller until paid in full.',
            created_at=v.created))
        invoice_items = [(v, ln) for v in w.invoices for ln in v.lines]
        put('invoice items', InvoiceItem, invoice_items, lambda t: InvoiceItem(
            invoice_id=t[0].id, product_id=t[1].product.id, description=t[1].product.name, quantity=D(t[1].w),
            weight=D(t[1].w), weight_unit='kg', unit_price=money(t[1].price), subtotal=t[1].sub, notes=''))
        put('invoice payments', InvoicePayment, w.payments, lambda p: InvoicePayment(
            invoice_id=p.invoice.id, amount=p.amount, payment_method=p.method, payment_date=p.at,
            transaction_reference=p.ref, notes=''))

        put('waste records', Waste, w.waste, lambda r: Waste(**r))
        put('activity feed', Activity, w.activities, lambda r: Activity(**r))
        put('notifications', Notification, w.notifications, lambda r: Notification(**r))
        put('security log', SecurityLog, w.sec, lambda r: SecurityLog(**r))
        put('audit log', UserAuditLog, w.audits, lambda r: UserAuditLog(**r))

        # auto_now / auto_now_add columns were stamped with "now" on insert; put the real time back
        for model in (ProcessingUnit, Shop, UserProfile, CarcassMeasurement, Invoice):
            model.objects.filter(**self._marker_filter(model)).update(updated_at=F('created_at'))
        InvoicePayment.objects.filter(invoice__shop__business_license__startswith=MOCK_LICENSE_PREFIX) \
            .update(created_at=F('payment_date'))
        for s in w.shops:
            ShopSettings.objects.filter(shop_id=s.id).update(created_at=s.created, updated_at=s.created)

    @staticmethod
    def _marker_filter(model):
        return {
            ProcessingUnit: dict(license_number__startswith=MOCK_LICENSE_PREFIX),
            Shop: dict(business_license__startswith=MOCK_LICENSE_PREFIX),
            UserProfile: dict(user__username__startswith=MOCK_USER_PREFIX),
            CarcassMeasurement: dict(animal__abbatoir__username__startswith=MOCK_USER_PREFIX),
            Invoice: dict(shop__business_license__startswith=MOCK_LICENSE_PREFIX),
        }[model]

    # ---- report --------------------------------------------------------------------------------
    def _report(self, w, o, dry):
        self.stdout.write('')
        self.stdout.write(self.style.SUCCESS('Dry run, nothing written.' if dry else 'Mock data created.'))
        total = 0
        for label, n in w.counts.items():
            self.stdout.write(f'  {label:<22}{n:>8,}')
            total += n
        self.stdout.write(f'  {"TOTAL ROWS":<22}{total:>8,}')
        self.stdout.write('')
        self.stdout.write(f'Sign in with password "{o["password"]}" as one of:')
        for role, label in (('Abbatoir', 'farmers / abattoir'), ('Processor', 'processing units'), ('ShopOwner', 'shops')):
            group = sorted((u for u in w.users if u.role == role and u.usable), key=lambda x: x.idx)
            names = ', '.join(u.username for u in group)
            self.stdout.write(f'  {label:<20}{names}')
        self.stdout.write('  (the first of each is the busiest account, the last the emptiest; every other mock '
                          'account has no password)')
        try:                                                # Linux only; reported in KB there
            import resource
            self.stdout.write(f'Peak memory of this run: {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB')
        except Exception:
            pass

    def _make_photos(self):
        """A few small placeholder pictures that many animals share (so photos exist without using disk)."""
        try:
            from PIL import Image, ImageDraw
        except Exception:
            return
        folder = os.path.join(str(settings.MEDIA_ROOT), 'animal_photos')
        os.makedirs(folder, exist_ok=True)
        for sp, colour in PHOTO_COLORS.items():
            for k in (1, 2, 3):
                path = os.path.join(folder, f'mock_{sp}_{k}.jpg')
                if os.path.exists(path):
                    continue
                shade = tuple(max(0, min(255, c + (k - 2) * 18)) for c in colour)
                img = Image.new('RGB', (480, 360), shade)
                d = ImageDraw.Draw(img)
                d.rectangle([20, 20, 460, 340], outline=(255, 255, 255), width=3)
                d.text((40, 160), f'{sp.upper()}  (mock photo {k})', fill=(255, 255, 255))
                img.save(path, 'JPEG', quality=70)
