"""Full-chain traceability report for one animal: host-supplied birth data
through slaughter, carcass parts, transfers, products and consumer sales."""
from datetime import date, datetime, time
from decimal import Decimal

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from ..models import (
    Animal, ExternalReference, Product, ProductIngredient, SaleItem,
)

REPORT_SCHEMA_VERSION = 1
_TO_KG = {'kg': Decimal('1'), 'g': Decimal('0.001'), 'lbs': Decimal('0.45359237')}


def _n(value):
    """Decimal -> float for JSON (None passes through)."""
    return None if value is None else float(value)


def _kg(value, unit):
    if value is None:
        return Decimal('0')
    return Decimal(value) * _TO_KG.get(unit or 'kg', Decimal('1'))


def _iso(value):
    return value.isoformat() if value else None


def _as_datetime(value):
    """Coerce a datetime/date/ISO string to an aware datetime, or None."""
    if value is None or value == '':
        return None
    if isinstance(value, str):
        parsed = parse_datetime(value)
        if parsed is None:
            d = parse_date(value)
            parsed = datetime.combine(d, time.min) if d else None
        value = parsed
    elif isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    if value is None:
        return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value)
    return value


class _People:
    """Resolves users to {id, external_id, name, role}, caching lookups."""

    def __init__(self):
        self._cache = {}

    def __call__(self, user):
        if user is None or user.username.startswith('svc_'):
            return None  # svc_<source> only holds animals that have no slaughterhouse yet
        if user.pk not in self._cache:
            ext = ExternalReference.objects.filter(
                kind=ExternalReference.KIND_USER, local_id=user.pk
            ).values_list('external_id', flat=True).first()
            profile = getattr(user, 'profile', None)
            self._cache[user.pk] = {
                'id': user.pk,
                'external_id': ext,
                'name': user.get_full_name() or user.username,
                'role': profile.role if profile else None,
            }
        return self._cache[user.pk]


def _unit(unit):
    return None if unit is None else {'id': unit.pk, 'name': unit.name, 'location': unit.location}


def build_animal_report(animal, include_customer_details=False):
    people = _People()
    timeline = []

    def event(at, stage, description, actor=None, location=None, details=None, category='chain'):
        timeline.append({
            '_sort': _as_datetime(at),
            'at': _iso(_as_datetime(at)),
            'stage': stage,
            'category': category,
            'description': description,
            'actor': actor,
            'location': location,
            'details': details or {},
        })

    # -- pre-slaughter (host supplied) ------------------------------------
    host_data = animal.host_data or {}
    weights = [{'weight_kg': _n(w.weight), 'recorded_at': _iso(w.recorded_at), 'note': w.note}
               for w in animal.weight_history.all()]
    if animal.birth_date:
        event(animal.birth_date, 'Birth', f'Born {animal.birth_date.isoformat()}', category='host')
    for ev in host_data.get('events') or []:
        if isinstance(ev, dict):
            event(ev.get('date') or ev.get('at'), (ev.get('type') or 'Event').replace('_', ' ').title(),
                  ev.get('description') or '', location=ev.get('location'), details=ev, category='host')
    event(animal.host_synced_at or animal.created_at, 'Registered at slaughterhouse',
          f'Animal {animal.animal_id} registered', actor=people(animal.abbatoir), category='host')

    # -- slaughter and carcass ---------------------------------------------
    cm = getattr(animal, 'carcass_measurement', None)
    carcass = None
    if cm is not None:
        carcass = {
            'type': cm.carcass_type,
            'unit': cm.weight_unit,
            'whole_carcass_weight': _n(cm.whole_carcass_weight),
            'left_carcass_weight': _n(cm.left_carcass_weight),
            'right_carcass_weight': _n(cm.right_carcass_weight),
            'head_weight': _n(cm.head_weight),
            'feet_weight': _n(cm.feet_weight),
            'organs_weight': _n(cm.organs_weight),
            'total_weight': _n(cm.calculated_total_weight),
            'measured_at': _iso(cm.created_at),
        }
        event(cm.created_at, 'Carcass measured', f'{cm.carcass_type} carcass, '
              f'total {_n(cm.calculated_total_weight)} {cm.weight_unit}', details=carcass)

    parts = list(animal.slaughter_parts.select_related('transferred_to', 'received_by'))
    parts_out = [{
        'part_id': p.part_id, 'type': p.part_type, 'label': p.get_part_type_display(),
        'weight': _n(p.weight), 'remaining_weight': _n(p.remaining_weight), 'weight_unit': p.weight_unit,
        'transferred_to': _unit(p.transferred_to), 'transferred_at': _iso(p.transferred_at),
        'received_by': people(p.received_by), 'received_at': _iso(p.received_at),
        'rejection_status': p.rejection_status, 'rejection_notes': p.rejection_notes,
    } for p in parts]

    waste = [{
        'type': w.waste_type, 'stage': w.stage, 'weight_kg': _n(w.weight_kg),
        'expected_weight_kg': _n(w.expected_weight_kg), 'actual_weight_kg': _n(w.actual_weight_kg),
        'recorded_at': _iso(w.recorded_at), 'notes': w.notes, 'auto_generated': w.auto_generated,
    } for w in animal.waste_records.all()]

    if animal.slaughtered:
        event(animal.slaughtered_at, 'Slaughter', f'Animal {animal.animal_id} slaughtered',
              actor=people(animal.abbatoir), location=animal.abbatoir_name,
              details={'live_weight_kg': _n(animal.live_weight)})
    if parts:
        event(parts[0].created_at, 'Carcass breakdown', f'Carcass divided into {len(parts)} part(s)',
              details={'parts': [p['label'] for p in parts_out]})

    # -- transfer / reception / rejection ----------------------------------
    if animal.transferred_at:
        event(animal.transferred_at, 'Transfer to processing unit',
              f'Transferred to {animal.transferred_to.name if animal.transferred_to else "processing unit"}',
              actor=people(animal.abbatoir), location=animal.transferred_to.name if animal.transferred_to else None)
    for p in parts:
        if p.transferred_at and not animal.transferred_at:
            event(p.transferred_at, 'Part transferred', f'{p.get_part_type_display()} sent to '
                  f'{p.transferred_to.name if p.transferred_to else "processing unit"}',
                  location=p.transferred_to.name if p.transferred_to else None)
    if animal.received_at:
        event(animal.received_at, 'Received at processing unit', 'Received and inspected',
              actor=people(animal.received_by),
              location=animal.transferred_to.name if animal.transferred_to else None)
    for p in parts:
        if p.received_at and not animal.received_at:
            event(p.received_at, 'Part received', f'{p.get_part_type_display()} received',
                  actor=people(p.received_by), location=p.transferred_to.name if p.transferred_to else None)
    rejection = None
    if animal.rejection_status:
        rejection = {
            'status': animal.rejection_status, 'category': animal.rejection_reason_category,
            'reason': animal.rejection_reason_specific, 'notes': animal.rejection_notes,
            'rejected_by': people(animal.rejected_by), 'rejected_at': _iso(animal.rejected_at),
            'appeal_status': animal.appeal_status, 'appeal_notes': animal.appeal_notes,
            'appealed_at': _iso(animal.appealed_at), 'appeal_resolved_at': _iso(animal.appeal_resolved_at),
        }
        if animal.rejected_at:
            event(animal.rejected_at, 'Rejected', animal.rejection_notes or 'Rejected on inspection',
                  actor=people(animal.rejected_by))
        if animal.appealed_at:
            event(animal.appealed_at, 'Appeal', animal.appeal_notes or 'Appeal lodged')

    # -- products and sales -------------------------------------------------
    product_qs = Product.objects.filter(
        Q(animal=animal) | Q(slaughter_part__animal=animal)
        | Q(pk__in=ProductIngredient.objects.filter(slaughter_part__animal=animal).values('product'))
    ).select_related('processing_unit', 'category', 'slaughter_part', 'transferred_to', 'received_by_shop'
                     ).prefetch_related('ingredients__slaughter_part').distinct().order_by('created_at', 'id')
    products = list(product_qs)

    items_by_product = {}
    for item in SaleItem.objects.filter(product__in=products).select_related(
            'sale', 'sale__shop', 'sale__sold_by').order_by('sale__created_at', 'id'):
        items_by_product.setdefault(item.product_id, []).append(item)

    site = (getattr(settings, 'SITE_URL', '') or '').rstrip('/')
    products_out = []
    sales_count = 0
    revenue = Decimal('0')
    sold_kg = Decimal('0')
    for pr in products:
        sales_out = []
        for it in items_by_product.get(pr.pk, []):
            sale = it.sale
            sales_count += 1
            revenue += it.subtotal or Decimal('0')
            sold_kg += _kg(it.weight, it.weight_unit)
            entry = {
                'sale_id': sale.pk, 'receipt_uuid': str(sale.receipt_uuid),
                'receipt_url': f'{site}{sale.get_public_receipt_url()}',
                'shop': {'id': sale.shop_id, 'name': sale.shop.name},
                'sold_by': people(sale.sold_by), 'sold_at': _iso(sale.created_at),
                'weight': _n(it.weight), 'weight_unit': it.weight_unit,
                'unit_price': _n(it.unit_price), 'subtotal': _n(it.subtotal),
                'payment_method': sale.payment_method,
            }
            if include_customer_details:
                entry['customer_name'] = sale.customer_name
                entry['customer_phone'] = sale.customer_phone
            sales_out.append(entry)
            event(sale.created_at, 'Sold to consumer', f'{pr.name} sold at {sale.shop.name}',
                  actor=people(sale.sold_by), location=sale.shop.name,
                  details={'receipt_uuid': str(sale.receipt_uuid), 'weight': _n(it.weight),
                           'weight_unit': it.weight_unit, 'subtotal': _n(it.subtotal)}, category='sale')
        products_out.append({
            'id': pr.pk, 'name': pr.name, 'batch_number': pr.batch_number, 'product_type': pr.product_type,
            'category': pr.category.name if pr.category else None,
            'weight_in_stock': _n(pr.weight), 'weight_unit': pr.weight_unit,
            'weight_received': _n(pr.weight_received), 'weight_rejected': _n(pr.weight_rejected),
            'slaughter_part': pr.slaughter_part.get_part_type_display() if pr.slaughter_part else None,
            'ingredients': [{'part': i.slaughter_part.get_part_type_display(), 'quantity_used': _n(i.quantity_used),
                             'unit': i.quantity_unit, 'animal_id': i.slaughter_part.animal.animal_id}
                            for i in pr.ingredients.all()],
            'processing_unit': _unit(pr.processing_unit),
            'created_at': _iso(pr.created_at),
            'transferred_to_shop': pr.transferred_to.name if pr.transferred_to else None,
            'transferred_at': _iso(pr.transferred_at),
            'received_by_shop': pr.received_by_shop.name if pr.received_by_shop else None,
            'received_at': _iso(pr.received_at),
            'rejection_status': pr.rejection_status, 'rejection_reason': pr.rejection_reason,
            'trace_url': pr.trace_url,
            'sales': sales_out,
        })
        event(pr.created_at, 'Product created', f'{pr.name} (batch {pr.batch_number})',
              location=pr.processing_unit.name if pr.processing_unit else None,
              details={'product_id': pr.pk, 'weight': _n(pr.weight), 'weight_unit': pr.weight_unit})
        if pr.transferred_at and pr.transferred_to:
            event(pr.transferred_at, 'Product dispatched', f'{pr.name} sent to {pr.transferred_to.name}',
                  location=pr.transferred_to.name)
        if pr.received_at and pr.received_by_shop:
            event(pr.received_at, 'Received at shop', f'{pr.name} stocked at {pr.received_by_shop.name}',
                  location=pr.received_by_shop.name)

    # -- assemble -----------------------------------------------------------
    timeline.sort(key=lambda e: (e['_sort'] is not None, e['_sort'] or timezone.now()))
    for e in timeline:
        del e['_sort']

    carcass_weight = animal.slaughter_weight
    dressing = None
    if carcass_weight and animal.live_weight:
        dressing = round(float(carcass_weight / animal.live_weight * 100), 1)

    return {
        'report': {
            'schema_version': REPORT_SCHEMA_VERSION,
            'generated_at': timezone.now().isoformat(),
            'customer_details_included': include_customer_details,
        },
        'animal': {
            'id': animal.pk, 'animal_id': animal.animal_id,
            'external_source': animal.external_source or None,
            'name': animal.animal_name, 'species': animal.species,
            'species_label': animal.get_species_display(), 'gender': animal.gender,
            'breed': animal.breed, 'birth_date': _iso(animal.birth_date),
            'age_months': _n(animal.current_age_months), 'health_status': animal.health_status,
            'live_weight_kg': _n(animal.live_weight), 'lifecycle_status': animal.lifecycle_status,
            'notes': animal.notes, 'slaughterhouse_operator': people(animal.abbatoir),
        },
        'pre_slaughter': {'host_data': host_data, 'weight_history': weights,
                          'host_synced_at': _iso(animal.host_synced_at)},
        'slaughter': {
            'slaughtered': animal.slaughtered, 'slaughtered_at': _iso(animal.slaughtered_at),
            'live_weight_kg': _n(animal.live_weight), 'carcass_weight_kg': _n(carcass_weight),
            'dressing_percentage': dressing, 'carcass_measurement': carcass,
            'parts': parts_out, 'waste': waste,
        },
        'transfer': {
            'transferred_to': _unit(animal.transferred_to), 'transferred_at': _iso(animal.transferred_at),
            'received_by': people(animal.received_by), 'received_at': _iso(animal.received_at),
            'rejection': rejection,
        },
        'products': products_out,
        'timeline': timeline,
        'summary': {
            'products': len(products_out), 'sales': sales_count,
            'weight_sold_kg': float(round(sold_kg, 2)), 'revenue': float(revenue), 'currency': 'TZS',
            'waste_kg': float(sum((w['weight_kg'] or 0) for w in waste)),
        },
    }
