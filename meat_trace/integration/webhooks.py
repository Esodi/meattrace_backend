"""Outbound webhooks: MeatTrace -> host app.

Events are written to the WebhookEvent outbox inside the transaction that caused
them, then delivered with retries. Delivery is at-least-once: the host must
de-duplicate on ``id`` (the event id) and should not rely on ordering (use
``occurred_at``).

Configuration (per host, matching the integration key name):
    INTEGRATION_WEBHOOK_URLS="name=https://host.example/hooks/meattrace,..."
    INTEGRATION_WEBHOOK_SECRETS="name=signing-secret,..."   (optional; defaults to
                                                              the key's API secret)
"""
import hashlib
import hmac
import json
import logging
import threading
import uuid
from datetime import timedelta
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from ..models import WebhookEvent
from .authentication import configured_keys

logger = logging.getLogger(__name__)

SIGNATURE_VERSION = 'v1'
# Seconds to wait after the 1st, 2nd, ... failed attempt.
RETRY_DELAYS = (60, 300, 900, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 24 * 3600)
EVENT_TYPES = (
    'webhook.ping',
    'animal.slaughtered', 'animal.transferred', 'animal.received', 'animal.rejected',
    'part.transferred', 'part.received',
    'product.created', 'product.transferred', 'product.received', 'product.sold',
)


def _pairs(text):
    out = {}
    for item in (text or '').split(','):
        name, sep, value = item.strip().partition('=')
        if sep and name.strip() and value.strip():
            out[name.strip()] = value.strip()
    return out


def endpoint(source):
    """(url, secret) for a host, or None when it has no webhook configured."""
    url = _pairs(getattr(settings, 'INTEGRATION_WEBHOOK_URLS', '')).get(source)
    if not url or urlparse(url).scheme not in ('http', 'https'):
        return None
    secret = _pairs(getattr(settings, 'INTEGRATION_WEBHOOK_SECRETS', '')).get(source) \
        or configured_keys().get(source)
    if not secret:
        return None
    return url, secret


def is_configured(source):
    return bool(source) and endpoint(source) is not None


def sign(secret, timestamp, body):
    """Hex HMAC-SHA256 over ``"<timestamp>.<raw body>"``."""
    return hmac.new(secret.encode(), f'{timestamp}.'.encode() + body, hashlib.sha256).hexdigest()


def _body(event):
    return json.dumps(event.payload, separators=(',', ':'), sort_keys=True, default=str).encode()


# -- emitting ----------------------------------------------------------------

def emit(source, event_type, animal_id='', data=None, inline=True):
    """Queue an event for a host. No-op when that host has no webhook configured.
    Call inside the transaction of the change being announced."""
    if not is_configured(source):
        return None
    now = timezone.now()
    event_id = uuid.uuid4()
    links = {}
    if animal_id:
        base = getattr(settings, 'SITE_URL', '').rstrip('/')
        links['traceability'] = f'{base}/api/v2/integration/animals/{animal_id}/traceability/'
    event = WebhookEvent.objects.create(
        event_id=event_id, source=source, event_type=event_type, animal_id=animal_id or '',
        created_at=now, next_attempt_at=now,
        payload={'id': str(event_id), 'type': event_type, 'source': source, 'occurred_at': now.isoformat(),
                 'animal_id': animal_id or None, 'data': data or {}, 'links': links},
    )
    if inline and getattr(settings, 'INTEGRATION_WEBHOOK_INLINE', False):
        transaction.on_commit(lambda: _deliver_in_background(event.pk))
    return event


def _deliver_in_background(pk):
    def run():
        try:
            deliver_pk(pk)
        finally:
            connection.close()
    threading.Thread(target=run, name=f'webhook-{pk}', daemon=True).start()


# -- delivering --------------------------------------------------------------

def _claim(event):
    """Take a short lease so the inline thread and the worker command never send
    the same attempt twice."""
    lease = timezone.now() + timedelta(seconds=int(getattr(settings, 'INTEGRATION_WEBHOOK_TIMEOUT', 10)) * 3 + 30)
    return WebhookEvent.objects.filter(
        pk=event.pk, status=WebhookEvent.STATUS_PENDING, attempts=event.attempts,
        next_attempt_at__lte=timezone.now(),
    ).update(next_attempt_at=lease) == 1


def deliver(event):
    """Make one delivery attempt. Returns True when the host acknowledged (2xx)."""
    if event.status != WebhookEvent.STATUS_PENDING or not _claim(event):
        return False
    target = endpoint(event.source)
    status_code, error = None, ''
    if target is None:
        error = 'no webhook configured'
    else:
        url, secret = target
        body = _body(event)
        timestamp = str(int(timezone.now().timestamp()))
        try:
            response = requests.post(
                url, data=body, allow_redirects=False,
                timeout=int(getattr(settings, 'INTEGRATION_WEBHOOK_TIMEOUT', 10)),
                headers={
                    'Content-Type': 'application/json',
                    'User-Agent': 'MeatTrace-Webhook/1',
                    'X-MeatTrace-Event': event.event_type,
                    'X-MeatTrace-Event-Id': str(event.event_id),
                    'X-MeatTrace-Delivery-Attempt': str(event.attempts + 1),
                    'X-MeatTrace-Timestamp': timestamp,
                    'X-MeatTrace-Signature': f'{SIGNATURE_VERSION}={sign(secret, timestamp, body)}',
                })
            status_code = response.status_code
            if not 200 <= status_code < 300:
                error = f'HTTP {status_code}'
        except requests.RequestException as exc:
            error = type(exc).__name__  # the message can contain the URL

    event.attempts += 1
    event.last_status_code = status_code
    event.last_error = error
    if not error:
        event.status = WebhookEvent.STATUS_DELIVERED
        event.delivered_at = timezone.now()
    elif event.attempts >= int(getattr(settings, 'INTEGRATION_WEBHOOK_MAX_ATTEMPTS', 8)) or target is None:
        event.status = WebhookEvent.STATUS_FAILED
    else:
        delay = RETRY_DELAYS[min(event.attempts - 1, len(RETRY_DELAYS) - 1)]
        event.next_attempt_at = timezone.now() + timedelta(seconds=delay)
    event.save(update_fields=['attempts', 'last_status_code', 'last_error', 'status',
                              'delivered_at', 'next_attempt_at'])
    if error:
        logger.warning('[WEBHOOK] %s %s attempt %s failed: %s', event.event_type, event.event_id,
                       event.attempts, error)
    return not error


def deliver_pk(pk):
    close_old_connections()
    event = WebhookEvent.objects.filter(pk=pk).first()
    return bool(event) and deliver(event)


def deliver_due(limit=100):
    """Attempt every pending event whose retry time has come, oldest first.
    Returns (delivered, failed_attempts)."""
    due = list(WebhookEvent.objects.filter(
        status=WebhookEvent.STATUS_PENDING, next_attempt_at__lte=timezone.now()
    ).order_by('created_at', 'id')[:limit])
    ok = sum(1 for event in due if deliver(event))
    return ok, len(due) - ok


def requeue(event):
    """Put a delivered/failed event back in the queue (used by the redeliver endpoint)."""
    event.status = WebhookEvent.STATUS_PENDING
    event.attempts = 0
    event.next_attempt_at = timezone.now()
    event.last_error = ''
    event.save(update_fields=['status', 'attempts', 'next_attempt_at', 'last_error'])
    return event
