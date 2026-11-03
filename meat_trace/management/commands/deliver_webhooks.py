"""Send queued webhook events to the host app and retry failed ones.

Events are also sent right after the change that caused them (when
INTEGRATION_WEBHOOK_INLINE is on); this command is the safety net that retries
failures with backoff. Run it every minute (cron / systemd timer) or as a
service with --loop.
"""
import time

from django.core.management.base import BaseCommand

from meat_trace.integration import webhooks
from meat_trace.models import WebhookEvent


class Command(BaseCommand):
    help = 'Deliver pending outbound webhook events to the host app (with retries).'

    def add_arguments(self, parser):
        parser.add_argument('--loop', action='store_true', help='Keep running instead of exiting after one pass.')
        parser.add_argument('--interval', type=int, default=30, help='Seconds between passes with --loop (default 30).')
        parser.add_argument('--limit', type=int, default=100, help='Events per pass (default 100).')
        parser.add_argument('--retry-failed', action='store_true',
                            help='First put events that exhausted their retries back in the queue.')

    def handle(self, *args, **opts):
        if opts['retry_failed']:
            for event in WebhookEvent.objects.filter(status=WebhookEvent.STATUS_FAILED):
                webhooks.requeue(event)
        while True:
            ok, failed = webhooks.deliver_due(opts['limit'])
            if ok or failed or not opts['loop']:
                self.stdout.write(f'webhooks: {ok} delivered, {failed} failed attempt(s)')
            if not opts['loop']:
                return
            time.sleep(opts['interval'])
