"""Turns chain events on host-registered animals into outbound webhook events.

Only animals registered by a host (Animal.external_source set) whose host has a
webhook configured produce events; with no INTEGRATION_WEBHOOK_URLS these
handlers return immediately and touch nothing.
"""
import logging

from django.conf import settings
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from ..models import (
    Animal, ExternalReference, Product, ProductIngredient, SaleItem, SlaughterPart, WebhookEvent,
)
from . import webhooks

logger = logging.getLogger(__name__)


def _enabled():
    return bool(getattr(settings, 'INTEGRATION_WEBHOOK_URLS', ''))


def _external(source, kind, local_id):
    return ExternalReference.objects.filter(
        source=source, kind=kind, local_id=local_id).values_list('external_id', flat=True).first()


def _org(source, kind, obj):
    if obj is None:
        return None
    return {'id': obj.pk, 'external_id': _external(source, kind, obj.pk), 'name': obj.name}


def _unit(source, unit):
    return _org(source, ExternalReference.KIND_PROCESSING_UNIT, unit)


def _shop(source, shop):
    return _org(source, ExternalReference.KIND_SHOP, shop)


def _user(source, user):
    if user is None or user.username.startswith('svc_'):
        return None
    return {'id': user.pk, 'external_id': _external(source, ExternalReference.KIND_USER, user.pk),
            'name': user.get_full_name() or user.username}


def _iso(value):
    return value.isoformat() if value else None


def _num(value):
    """Decimal as a fixed 2-place string, so the host always sees "60000.00"."""
    return f'{value:.2f}' if value is not None else None


def _guard(fn):
    """A webhook problem must never break the business operation that triggered it."""
    def wrapper(*args, **kwargs):
        if not _enabled():
            return
        try:
            fn(*args, **kwargs)
        except Exception:
            logger.exception('[WEBHOOK] could not queue event from %s', fn.__name__)
    wrapper.__name__ = fn.__name__
    return wrapper


def _host_animal(animal):
    return animal is not None and bool(animal.external_source) and webhooks.is_configured(animal.external_source)


# -- animals -----------------------------------------------------------------

@receiver(pre_save, sender=Animal)
@_guard
def animal_before_save(sender, instance, **kwargs):
    instance._wh_old = None
    if instance.pk and _host_animal(instance):
        instance._wh_old = Animal.objects.filter(pk=instance.pk).values(
            'slaughtered', 'transferred_to_id', 'received_at', 'rejection_status').first()


@receiver(post_save, sender=Animal)
@_guard
def animal_after_save(sender, instance, created, **kwargs):
    old = getattr(instance, '_wh_old', None)
    if created or not old:
        return
    src, aid = instance.external_source, instance.animal_id
    base = {'species': instance.species}
    if instance.slaughtered and not old['slaughtered']:
        webhooks.emit(src, 'animal.slaughtered', aid, {
            **base, 'slaughtered_at': _iso(instance.slaughtered_at),
            'live_weight_kg': _num(instance.live_weight),
            'slaughterhouse': _user(src, instance.abbatoir)})
    if instance.transferred_to_id and instance.transferred_to_id != old['transferred_to_id']:
        webhooks.emit(src, 'animal.transferred', aid, {
            **base, 'transferred_at': _iso(instance.transferred_at),
            'processing_unit': _unit(src, instance.transferred_to)})
    if instance.received_at and not old['received_at']:
        webhooks.emit(src, 'animal.received', aid, {
            **base, 'received_at': _iso(instance.received_at),
            'received_by': _user(src, instance.received_by),
            'processing_unit': _unit(src, instance.transferred_to)})
    if instance.rejection_status == 'rejected' and old['rejection_status'] != 'rejected':
        webhooks.emit(src, 'animal.rejected', aid, {
            **base, 'rejected_at': _iso(instance.rejected_at),
            'category': instance.rejection_reason_category,
            'reason': instance.rejection_reason_specific, 'notes': instance.rejection_notes,
            'processing_unit': _unit(src, instance.transferred_to)})


# -- carcass parts -----------------------------------------------------------

@receiver(pre_save, sender=SlaughterPart)
@_guard
def part_before_save(sender, instance, **kwargs):
    instance._wh_old = None
    if instance.pk and _host_animal(instance.animal):
        instance._wh_old = SlaughterPart.objects.filter(pk=instance.pk).values(
            'transferred_to_id', 'received_at').first()


@receiver(post_save, sender=SlaughterPart)
@_guard
def part_after_save(sender, instance, created, **kwargs):
    old = getattr(instance, '_wh_old', None)
    if created or not old:
        return
    animal = instance.animal
    src = animal.external_source
    base = {'part_id': instance.part_id, 'part_type': instance.part_type,
            'weight': _num(instance.weight), 'weight_unit': instance.weight_unit,
            'processing_unit': _unit(src, instance.transferred_to)}
    if instance.transferred_to_id and instance.transferred_to_id != old['transferred_to_id']:
        webhooks.emit(src, 'part.transferred', animal.animal_id,
                      {**base, 'transferred_at': _iso(instance.transferred_at)})
    if instance.received_at and not old['received_at']:
        webhooks.emit(src, 'part.received', animal.animal_id, {
            **base, 'received_at': _iso(instance.received_at),
            'received_by': _user(src, instance.received_by)})


# -- products and sales ------------------------------------------------------

def _product_animals(product):
    """Host animals a product was made from: directly, or through its ingredients."""
    animals = {}
    if product.animal_id:
        animals[product.animal_id] = product.animal
    for part in product.ingredients.select_related('slaughter_part__animal'):
        animal = part.slaughter_part.animal
        animals[animal.pk] = animal
    return [a for a in animals.values() if _host_animal(a)]


def _product_data(source, product):
    return {
        'id': product.pk, 'name': product.name, 'batch_number': product.batch_number,
        'product_type': product.product_type, 'weight': _num(product.weight),
        'weight_unit': product.weight_unit,
        'processing_unit': _unit(source, product.processing_unit),
        'trace_url': product.trace_url,
    }


@receiver(pre_save, sender=Product)
@_guard
def product_before_save(sender, instance, **kwargs):
    instance._wh_old = None
    if instance.pk:
        instance._wh_old = Product.objects.filter(pk=instance.pk).values(
            'transferred_to_id', 'received_by_shop_id').first()


@receiver(post_save, sender=Product)
@_guard
def product_after_save(sender, instance, created, **kwargs):
    old = getattr(instance, '_wh_old', None)
    if created:
        if instance.animal_id and _host_animal(instance.animal):
            webhooks.emit(instance.animal.external_source, 'product.created', instance.animal.animal_id,
                          {'product': _product_data(instance.animal.external_source, instance),
                           'created_at': _iso(instance.created_at)})
        return
    if not old:
        return
    transferred = instance.transferred_to_id and instance.transferred_to_id != old['transferred_to_id']
    received = instance.received_by_shop_id and instance.received_by_shop_id != old['received_by_shop_id']
    if not (transferred or received):
        return
    for animal in _product_animals(instance):
        src = animal.external_source
        data = {'product': _product_data(src, instance)}
        if transferred:
            webhooks.emit(src, 'product.transferred', animal.animal_id, {
                **data, 'shop': _shop(src, instance.transferred_to), 'transferred_at': _iso(instance.transferred_at)})
        if received:
            webhooks.emit(src, 'product.received', animal.animal_id, {
                **data, 'shop': _shop(src, instance.received_by_shop), 'received_at': _iso(instance.received_at),
                'weight_received': _num(instance.weight_received)})


@receiver(post_save, sender=ProductIngredient)
@_guard
def ingredient_after_save(sender, instance, created, **kwargs):
    """Products made from carcass parts (no direct animal link) become known to
    the animal's host once their ingredients exist."""
    if not created:
        return
    product = instance.product
    animal = instance.slaughter_part.animal
    if not _host_animal(animal) or product.animal_id == animal.pk:
        return
    already = WebhookEvent.objects.filter(
        source=animal.external_source, event_type='product.created', animal_id=animal.animal_id,
        payload__data__product__id=product.pk).exists()
    if not already:
        webhooks.emit(animal.external_source, 'product.created', animal.animal_id, {
            'product': _product_data(animal.external_source, product), 'created_at': _iso(product.created_at)})


@receiver(post_save, sender=SaleItem)
@_guard
def sale_item_after_save(sender, instance, created, **kwargs):
    if not created:
        return
    sale = instance.sale
    for animal in _product_animals(instance.product):
        src = animal.external_source
        # No customer name/phone: webhooks carry no personal data; the host reads
        # the report (Admin) when it needs them.
        webhooks.emit(src, 'product.sold', animal.animal_id, {
            'sale_id': sale.pk, 'receipt_uuid': str(sale.receipt_uuid),
            'receipt_url': f"{getattr(settings, 'SITE_URL', '').rstrip('/')}{sale.get_public_receipt_url()}",
            'sold_at': _iso(sale.created_at), 'shop': _shop(src, sale.shop),
            'product': _product_data(src, instance.product),
            'weight': _num(instance.weight), 'weight_unit': instance.weight_unit,
            'unit_price': _num(instance.unit_price), 'subtotal': _num(instance.subtotal),
            'currency': 'TZS'})
