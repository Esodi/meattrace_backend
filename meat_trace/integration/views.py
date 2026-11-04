"""Endpoints the host app calls: sync (users, organizations, animals), token
minting, id lookup, and the animal API addressed by the host's own animal id."""
import logging

from django.contrib.auth.models import User
from django.http import HttpResponse
from django.shortcuts import render
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from ..models import Animal, ExternalReference, WebhookEvent
from ..role_utils import ROLE_ADMIN, ROLE_SHOPOWNER, normalize_role
from ..views import AnimalViewSet, _get_user_shop_ids
from . import services, webhooks
from .authentication import resolve_external_user
from .permissions import IsHostService
from .portal_content import WALKTHROUGH
from .report import build_animal_report
from .serializers import (
    AnimalSyncSerializer, OrganizationSyncSerializer, TokenRequestSerializer, UserSyncSerializer,
)

logger = logging.getLogger(__name__)

MAX_BATCH = 500


def _example(step_id, name):
    """A request example taken from the portal's walkthrough, with {{run}} filled in."""
    import json
    step = next(s for s in WALKTHROUGH if s['id'] == step_id)
    return OpenApiExample(name, value=json.loads(json.dumps(step['body']).replace('{{run}}', 'DEMO1')),
                          request_only=True)


_SyncResult = inline_serializer('SyncResult', {
    'summary': inline_serializer('SyncSummary', {
        'created': serializers.IntegerField(), 'updated': serializers.IntegerField(),
        'unchanged': serializers.IntegerField(), 'error': serializers.IntegerField(),
    }),
    'results': serializers.ListField(child=serializers.DictField()),
})


class _SyncView(APIView):
    """Accepts one object, a list, or {"items": [...]}; every item is applied
    independently and reported back in input order."""
    permission_classes = [IsHostService]
    item_serializer = None
    handler = None

    def post(self, request):
        payload = request.data
        items = payload.get('items') if isinstance(payload, dict) and 'items' in payload else payload
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list) or not items:
            return Response({'detail': 'Send an object, a list of objects, or {"items": [...]}.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if len(items) > MAX_BATCH:
            return Response({'detail': f'At most {MAX_BATCH} items per request.'},
                            status=status.HTTP_400_BAD_REQUEST)

        source = request.auth.source
        results = []
        counts = {'created': 0, 'updated': 0, 'unchanged': 0, 'error': 0}
        for raw in items:
            ser = self.item_serializer(data=raw if isinstance(raw, dict) else {})
            if ser.is_valid():
                entry = services.apply_one(self.handler, source, ser.validated_data)
            else:
                entry = {'external_id': raw.get('external_id') if isinstance(raw, dict) else None,
                         'status': 'error', 'errors': ser.errors}
            counts[entry['status']] += 1
            results.append(entry)
        return Response({'summary': counts, 'results': results})


@extend_schema(request=OrganizationSyncSerializer(many=True), responses=_SyncResult,
               examples=[_example('organizations', 'A processing unit and a shop')],
               summary='Upsert processing units / shops from the host app')
class OrganizationSyncView(_SyncView):
    item_serializer = OrganizationSyncSerializer
    handler = staticmethod(services.upsert_organization)


@extend_schema(request=UserSyncSerializer(many=True), responses=_SyncResult,
               examples=[_example('users', 'Slaughterhouse, processor and shop owner')],
               summary='Upsert users (any role, admins included) from the host app')
class UserSyncView(_SyncView):
    item_serializer = UserSyncSerializer
    handler = staticmethod(services.upsert_user)


@extend_schema(request=AnimalSyncSerializer(many=True), responses=_SyncResult,
               examples=[_example('animal', 'An animal with its pre-slaughter record')],
               summary='Register/update animals from the host app, keeping the host animal id')
class AnimalSyncView(_SyncView):
    item_serializer = AnimalSyncSerializer
    handler = staticmethod(services.upsert_animal)


class IntegrationStatusView(APIView):
    permission_classes = [IsHostService]

    @extend_schema(responses=inline_serializer('IntegrationStatus', {
        'status': serializers.CharField(), 'source': serializers.CharField(),
        'host_managed_identity': serializers.BooleanField(),
        'acting_as': serializers.CharField(allow_null=True),
        'counts': serializers.DictField(),
        'webhook': serializers.DictField(),
    }), summary='Check the integration key and see what has been synced')
    def get(self, request):
        from django.conf import settings
        source = request.auth.source
        refs = ExternalReference.objects.filter(source=source)
        events = WebhookEvent.objects.filter(source=source)
        return Response({
            'status': 'ok',
            'source': source,
            'host_managed_identity': bool(getattr(settings, 'HOST_MANAGED_IDENTITY', False)),
            'acting_as': request.auth.acting_as_external_id,
            'counts': {
                'users': refs.filter(kind=ExternalReference.KIND_USER).count(),
                'processing_units': refs.filter(kind=ExternalReference.KIND_PROCESSING_UNIT).count(),
                'shops': refs.filter(kind=ExternalReference.KIND_SHOP).count(),
                'animals': Animal.objects.filter(external_source=source).count(),
            },
            'webhook': {
                'configured': webhooks.is_configured(source),
                'pending': events.filter(status=WebhookEvent.STATUS_PENDING).count(),
                'failed': events.filter(status=WebhookEvent.STATUS_FAILED).count(),
            },
        })


class TokenView(APIView):
    """Lets the host's backend mint a MeatTrace JWT for one of its synced users,
    so that user's app can call MeatTrace directly with normal role rules."""
    permission_classes = [IsHostService]

    @extend_schema(request=TokenRequestSerializer, summary='Mint a JWT for a synced host user',
                   responses=inline_serializer('IntegrationToken', {
                       'access': serializers.CharField(), 'refresh': serializers.CharField(),
                       'user': serializers.DictField()}))
    def post(self, request):
        ser = TokenRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        user = resolve_external_user(request.auth.source, ser.validated_data['external_user_id'])
        if user is None:
            return Response({'detail': 'Unknown host user. Sync the user first.'},
                            status=status.HTTP_404_NOT_FOUND)
        if not user.is_active:
            return Response({'detail': 'Host user is inactive.'}, status=status.HTTP_403_FORBIDDEN)
        refresh = RefreshToken.for_user(user)
        profile = user.profile
        return Response({
            'access': str(refresh.access_token),
            'refresh': str(refresh),
            'user': {
                'id': user.pk, 'username': user.username, 'email': user.email,
                'first_name': user.first_name, 'last_name': user.last_name, 'role': profile.role,
                'processing_unit': {'id': profile.processing_unit_id, 'name': profile.processing_unit.name}
                if profile.processing_unit_id else None,
                'shop': {'id': profile.shop_id, 'name': profile.shop.name} if profile.shop_id else None,
            },
        })


class ReferenceLookupView(APIView):
    """Translate between host ids and MeatTrace ids."""
    permission_classes = [IsHostService]

    @extend_schema(parameters=[
        OpenApiParameter('kind', str, description='user | processing_unit | shop'),
        OpenApiParameter('external_id', str), OpenApiParameter('local_id', int)],
        responses=inline_serializer('ReferenceList', {'results': serializers.ListField(child=serializers.DictField())}),
        summary='Look up host id <-> MeatTrace id mappings (animals use the host id directly)')
    def get(self, request):
        qs = ExternalReference.objects.filter(source=request.auth.source)
        for param in ('kind', 'external_id', 'local_id'):
            if request.query_params.get(param):
                qs = qs.filter(**{param: request.query_params[param]})
        return Response({'results': list(qs.order_by('kind', 'id').values(
            'kind', 'external_id', 'local_id', 'updated_at')[:MAX_BATCH])})


_WebhookEventOut = inline_serializer('WebhookEventOut', {
    'event_id': serializers.UUIDField(), 'event_type': serializers.CharField(),
    'animal_id': serializers.CharField(), 'status': serializers.CharField(),
    'attempts': serializers.IntegerField(), 'last_status_code': serializers.IntegerField(allow_null=True),
    'last_error': serializers.CharField(), 'created_at': serializers.DateTimeField(),
    'delivered_at': serializers.DateTimeField(allow_null=True),
    'next_attempt_at': serializers.DateTimeField(),
})
_EVENT_FIELDS = ('event_id', 'event_type', 'animal_id', 'status', 'attempts', 'last_status_code',
                 'last_error', 'created_at', 'delivered_at', 'next_attempt_at')


def _event_out(event):
    return {f: getattr(event, f) for f in _EVENT_FIELDS}


class WebhookEventListView(APIView):
    """Delivery log of the events sent to the host (also the place to spot failures)."""
    permission_classes = [IsHostService]

    @extend_schema(parameters=[
        OpenApiParameter('status', str, description='pending | delivered | failed'),
        OpenApiParameter('event_type', str), OpenApiParameter('animal_id', str),
        OpenApiParameter('limit', int, description='Default 50, max 200')],
        responses=inline_serializer('WebhookEventList', {'results': serializers.ListField(child=_WebhookEventOut)}),
        summary='List outbound webhook events and their delivery state')
    def get(self, request):
        qs = WebhookEvent.objects.filter(source=request.auth.source)
        for param in ('status', 'event_type', 'animal_id'):
            if request.query_params.get(param):
                qs = qs.filter(**{param: request.query_params[param]})
        try:
            limit = max(1, min(int(request.query_params.get('limit', 50)), 200))
        except ValueError:
            limit = 50
        return Response({'results': [_event_out(e) for e in qs[:limit]]})


class WebhookPingView(APIView):
    """Sends a signed webhook.ping so the host can verify its receiver and signature check."""
    permission_classes = [IsHostService]

    @extend_schema(request=None, responses=_WebhookEventOut, summary='Send a test webhook.ping to the host')
    def post(self, request):
        event = webhooks.emit(request.auth.source, 'webhook.ping', data={'message': 'ping'}, inline=False)
        if event is None:
            return Response({'detail': 'No webhook is configured for this key '
                                       '(INTEGRATION_WEBHOOK_URLS).', 'code': 'webhook_not_configured'},
                            status=status.HTTP_400_BAD_REQUEST)
        webhooks.deliver(event)
        event.refresh_from_db()
        return Response(_event_out(event))


class WebhookRedeliverView(APIView):
    permission_classes = [IsHostService]

    @extend_schema(request=None, responses=_WebhookEventOut,
                   summary='Resend a webhook event (delivered, failed or still pending)')
    def post(self, request, event_id):
        event = WebhookEvent.objects.filter(source=request.auth.source, event_id=event_id).first()
        if event is None:
            return Response({'detail': 'Unknown event.'}, status=status.HTTP_404_NOT_FOUND)
        webhooks.requeue(event)
        webhooks.deliver(event)
        event.refresh_from_db()
        return Response(_event_out(event))


class ExternalAnimalViewSet(AnimalViewSet):
    """The regular animal API, addressed by the host's animal id instead of the
    internal primary key: slaughter, transfer, receive, reject, ... all work
    unchanged. Animals are created/updated through ``animals/sync/`` only."""
    lookup_field = 'animal_id'
    lookup_value_regex = '[^/]+'

    def create(self, request, *args, **kwargs):
        raise MethodNotAllowed('POST', detail='Register animals with POST animals/sync/.')

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed('DELETE', detail='Animals are owned by the host app.')

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        profile = getattr(user, 'profile', None)
        if profile is not None and normalize_role(profile.role) == ROLE_SHOPOWNER:
            # The base viewset leaves shop owners unfiltered; limit them to
            # animals whose products reached one of their shops.
            qs = qs.filter(products__received_by_shop_id__in=_get_user_shop_ids(user)).distinct()
        return qs

    # The base action is declared with a ``pk`` argument; ours is routed by
    # animal_id, so re-declare it and delegate.
    @extend_schema(summary='Mark the animal as slaughtered')
    @action(detail=True, methods=['patch'], url_path='slaughter')
    def slaughter_animal(self, request, animal_id=None):
        return super().slaughter_animal(request, pk=animal_id)

    def _report(self, request, animal_id):
        animal = self.get_object()
        profile = getattr(request.user, 'profile', None)
        is_admin = profile is not None and normalize_role(profile.role) == ROLE_ADMIN
        return build_animal_report(animal, include_customer_details=is_admin)

    @extend_schema(summary='Full-chain traceability report (JSON): host data, slaughter, parts, products, sales')
    @action(detail=True, methods=['get'], url_path='traceability')
    def traceability(self, request, animal_id=None):
        return Response(self._report(request, animal_id))

    @extend_schema(summary='Printable HTML traceability report', responses={200: str})
    @action(detail=True, methods=['get'], url_path='traceability/print')
    def traceability_print(self, request, animal_id=None):
        return render(request._request, 'meat_trace/animal_traceability_report.html',
                      {'r': self._report(request, animal_id)})

    @extend_schema(summary='Traceability report as a PDF download', responses={200: bytes})
    @action(detail=True, methods=['get'], url_path='traceability/pdf')
    def traceability_pdf(self, request, animal_id=None):
        from ..utils.pdf_utils import render_to_pdf
        pdf = render_to_pdf('meat_trace/animal_traceability_report.html', {'r': self._report(request, animal_id)})
        if pdf is None:
            return Response({'detail': 'PDF generation failed.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        response = HttpResponse(pdf, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="traceability-{animal_id}.pdf"'
        return response
