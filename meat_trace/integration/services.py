"""Idempotent upserts that turn host-app payloads into MeatTrace records."""
import logging
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from ..models import (
    Animal, ExternalReference, ProcessingUnit, ProcessingUnitUser, Shop, ShopUser,
)
from ..role_utils import ROLE_ABBATOIR, ROLE_ADMIN, ROLE_PROCESSOR, ROLE_SHOPOWNER, normalize_role
from .authentication import get_service_user

logger = logging.getLogger(__name__)

VALID_ROLES = {ROLE_ABBATOIR, ROLE_PROCESSOR, ROLE_SHOPOWNER, ROLE_ADMIN}
DAYS_PER_MONTH = Decimal('30.44')

# Once an animal is slaughtered or transferred these are facts of the carcass
# chain and the host may no longer rewrite them; everything else (host_data,
# breed, ...) can still be corrected.
LOCKED_AFTER_SLAUGHTER = ('species', 'live_weight', 'abbatoir')


class SyncError(Exception):
    """A single payload item could not be applied; carries a client-facing message."""


def _ref(source, kind, external_id):
    return ExternalReference.objects.filter(
        source=source, kind=kind, external_id=str(external_id)
    ).first()


def _link(source, kind, external_id, local_id):
    ExternalReference.objects.update_or_create(
        source=source, kind=kind, external_id=str(external_id),
        defaults={'local_id': local_id},
    )


def _require_local(source, kind, external_id, model, label):
    ref = _ref(source, kind, external_id)
    obj = model.objects.filter(pk=ref.local_id).first() if ref else None
    if obj is None:
        raise SyncError(f'Unknown {label} "{external_id}". Sync it first.')
    return obj


def _apply(obj, data, fields):
    """Copy the listed keys that are present in data onto obj; True if anything changed."""
    changed = False
    for field in fields:
        if field in data and getattr(obj, field) != data[field]:
            setattr(obj, field, data[field])
            changed = True
    return changed


def _result(created, changed, local_id):
    return {'status': 'created' if created else ('updated' if changed else 'unchanged'),
            'local_id': local_id}


# -- organizations -----------------------------------------------------------

@transaction.atomic
def upsert_organization(source, data):
    kind = data['kind']
    model = ProcessingUnit if kind == 'processing_unit' else Shop
    ref = _ref(source, kind, data['external_id'])
    obj = model.objects.filter(pk=ref.local_id).first() if ref else None
    created = obj is None

    if created:
        if model.objects.filter(name__iexact=data['name']).exists():
            raise SyncError(f'A local {kind.replace("_", " ")} named "{data["name"]}" already exists '
                            'and is not linked to this host id.')
        obj = model(name=data['name'])

    fields = ['name', 'description', 'location', 'latitude', 'longitude',
              'contact_email', 'contact_phone', 'is_active']
    changed = _apply(obj, data, fields)
    if 'license_number' in data:
        licence_field = 'license_number' if kind == 'processing_unit' else 'business_license'
        changed |= _apply(obj, {licence_field: data['license_number']}, [licence_field])
    if kind == 'shop':
        changed |= _apply(obj, data, ['tax_id'])

    if created or changed:
        obj.save()
    _link(source, kind, data['external_id'], obj.pk)
    return _result(created, changed, obj.pk)


# -- users -------------------------------------------------------------------

@transaction.atomic
def upsert_user(source, data):
    role = normalize_role(data['role'])
    if role not in VALID_ROLES:
        raise SyncError(f'Unknown role "{data["role"]}".')

    ref = _ref(source, ExternalReference.KIND_USER, data['external_id'])
    user = User.objects.filter(pk=ref.local_id).first() if ref else None
    created = user is None

    username = data.get('username') or (user.username if user else f'{source}_{data["external_id"]}')
    if (created or username != user.username) and User.objects.filter(
            username__iexact=username).exclude(pk=getattr(user, 'pk', None)).exists():
        raise SyncError(f'Username "{username}" is already taken by another account.')

    if created:
        user = User(username=username)
        user.set_unusable_password()  # the host owns authentication
    changed = _apply(user, {**data, 'username': username}, ['username', 'email', 'first_name', 'last_name'])
    wanted = {'is_staff': role == ROLE_ADMIN}
    if 'is_active' in data:  # absent on an update means "leave as is"
        wanted['is_active'] = data['is_active']
    for attr, value in wanted.items():
        if getattr(user, attr) != value:
            setattr(user, attr, value)
            changed = True
    if created or changed:
        user.save()
    _link(source, ExternalReference.KIND_USER, data['external_id'], user.pk)

    profile = user.profile
    profile_changed = _apply(profile, {**data, 'role': role}, ['role', 'phone', 'address'])

    unit = shop = None
    if data.get('processing_unit_external_id'):
        unit = _require_local(source, ExternalReference.KIND_PROCESSING_UNIT,
                              data['processing_unit_external_id'], ProcessingUnit, 'processing unit')
    if data.get('shop_external_id'):
        shop = _require_local(source, ExternalReference.KIND_SHOP,
                              data['shop_external_id'], Shop, 'shop')
    if unit and profile.processing_unit_id != unit.pk:
        profile.processing_unit = unit
        profile_changed = True
    if shop and profile.shop_id != shop.pk:
        profile.shop = shop
        profile_changed = True
    if not profile.is_profile_complete:
        profile.is_profile_complete = True  # the host already collected the profile
        profile_changed = True
    if profile_changed:
        profile.save()

    is_active = user.is_active
    if unit:
        ProcessingUnitUser.objects.update_or_create(
            user=user, processing_unit=unit,
            defaults={'role': data.get('membership_role', 'worker'), 'is_active': is_active,
                      'joined_at': timezone.now()},
        )
    if shop:
        shop_role = data.get('membership_role')
        ShopUser.objects.update_or_create(
            user=user, shop=shop,
            defaults={'role': shop_role if shop_role in dict(ShopUser.ROLE_CHOICES) else 'owner',
                      'is_active': is_active, 'joined_at': timezone.now()},
        )
    return _result(created, changed or profile_changed, user.pk)


# -- animals -----------------------------------------------------------------

def is_unassigned(animal):
    """True while the animal is only held by its host's service account, i.e. no
    slaughterhouse has been named for it yet."""
    return bool(animal.external_source) and animal.abbatoir.username == f'svc_{animal.external_source}'


def _get_or_create_placeholder_user(source, external_id, role):
    """Resolve a host user id, creating a bare placeholder when the host has not
    synced that user yet. A later users/sync for the same id fills the placeholder
    in (name, email, memberships...), so the host may send users and animals in
    any order. Returns (user, created)."""
    ref = _ref(source, ExternalReference.KIND_USER, external_id)
    user = User.objects.filter(pk=ref.local_id).first() if ref else None
    if user is not None:
        return user, False
    username = f'{source}_{external_id}'
    if User.objects.filter(username__iexact=username).exists():
        raise SyncError(f'Cannot create a placeholder user: username "{username}" is already taken. '
                        'Sync the user first.')
    user = User(username=username)
    user.set_unusable_password()
    user.save()
    profile = user.profile
    profile.role = role
    profile.is_profile_complete = True
    profile.save()
    _link(source, ExternalReference.KIND_USER, external_id, user.pk)
    return user, True


def _age_at(birth_date, as_of):
    days = (as_of - birth_date).days
    return max(Decimal('0'), (Decimal(days) / DAYS_PER_MONTH).quantize(Decimal('0.01')))


@transaction.atomic
def upsert_animal(source, data):
    external_id = data['external_id']
    animal = Animal.objects.filter(animal_id=external_id).first()
    created = animal is None
    if not created and animal.external_source != source:
        raise SyncError(f'animal_id "{external_id}" already exists as a locally registered animal.')

    abbatoir = None
    placeholder_users = []
    if data.get('abbatoir_external_id'):
        abbatoir, made = _get_or_create_placeholder_user(source, data['abbatoir_external_id'], ROLE_ABBATOIR)
        if made:
            placeholder_users.append(data['abbatoir_external_id'])
    if created:
        if 'species' not in data:
            raise SyncError('species is required the first time an animal is pushed.')
        # The host registers animals from birth, long before a slaughterhouse is
        # chosen. Until one is named the animal is held by the key's service
        # account, so it stays out of every slaughterhouse's lists.
        animal = Animal(animal_id=external_id, external_source=source,
                        abbatoir=abbatoir or get_service_user(source), age=Decimal('0'))

    updates = dict(data)
    if abbatoir is not None:
        updates['abbatoir'] = abbatoir
    if 'age_months' in updates:
        updates['age'] = updates.pop('age_months')
    if updates.get('birth_date'):
        updates['age'] = _age_at(updates['birth_date'], timezone.now().date())

    locked = LOCKED_AFTER_SLAUGHTER if (not created and (animal.slaughtered or animal.transferred_to_id)) else ()
    ignored = [f for f in locked if f in updates and updates[f] != getattr(animal, f)]
    updates = {k: v for k, v in updates.items() if k not in locked}

    old_live = animal.live_weight
    changed = _apply(animal, updates, ['species', 'gender', 'breed', 'animal_name', 'birth_date', 'age',
                                       'live_weight', 'health_status', 'notes', 'abbatoir'])
    if 'host_data' in updates and animal.host_data != updates['host_data']:
        animal.host_data = updates['host_data']
        changed = True
    # Animal.save only seeds remaining_weight when empty; keep it in step while
    # nothing has been taken from the animal yet.
    if not created and 'live_weight' in updates and animal.remaining_weight in (None, old_live):
        animal.remaining_weight = animal.live_weight

    if created or changed:
        animal.host_synced_at = timezone.now()
        animal.save()
    result = _result(created, changed, animal.pk)
    result['animal_id'] = animal.animal_id
    result['unassigned'] = is_unassigned(animal)
    if placeholder_users:
        result['placeholder_users'] = placeholder_users
    if ignored:
        result['ignored_fields'] = ignored
    return result


# -- batching ----------------------------------------------------------------

def apply_one(handler, source, data):
    """Apply one validated item; failures become an error entry instead of
    raising, so one bad row cannot sink the rest of a batch."""
    entry = {'external_id': data.get('external_id')}
    try:
        entry.update(handler(source, data))
    except SyncError as exc:
        entry.update(status='error', errors=[str(exc)])
    except Exception:
        logger.exception('[INTEGRATION] sync failed for %s', entry['external_id'])
        entry.update(status='error', errors=['Unexpected server error; see server logs.'])
    return entry
