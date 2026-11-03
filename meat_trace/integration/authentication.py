"""Service-to-service authentication for the host app.

The host app proves who it is with a shared secret in ``X-Integration-Key``.
Optionally it adds ``X-Act-As-User: <host user id>`` to make the request run as
that (already synced) user, so every existing endpoint applies the normal
role-based rules for that person. Without the act-as header the request runs as
a per-key service account holding the Admin role.

Keys come from the ``INTEGRATION_API_KEYS`` setting: ``name=secret`` pairs,
comma-separated. The name doubles as the ``source`` stored on synced records.
"""
import hmac

from django.conf import settings
from django.contrib.auth.models import User
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

KEY_HEADER = 'HTTP_X_INTEGRATION_KEY'
ACT_AS_HEADER = 'HTTP_X_ACT_AS_USER'


class HostCredentials:
    """request.auth for a request authenticated with an integration key."""

    def __init__(self, source, acting_as_external_id=None):
        self.source = source
        self.acting_as_external_id = acting_as_external_id

    def __str__(self):
        return f'HostCredentials({self.source})'


def configured_keys():
    """Parse INTEGRATION_API_KEYS into {name: secret}."""
    keys = {}
    for pair in (getattr(settings, 'INTEGRATION_API_KEYS', '') or '').split(','):
        name, sep, secret = pair.strip().partition('=')
        if sep and name.strip() and secret.strip():
            keys[name.strip()] = secret.strip()
    return keys


def _match_key(presented):
    """Constant-time lookup of the presented secret; returns the key name or None."""
    match = None
    for name, secret in configured_keys().items():
        if hmac.compare_digest(presented.encode(), secret.encode()):
            match = name
    return match


def get_service_user(source):
    """The per-key service account (Admin role, no usable password)."""
    from ..models import UserProfile
    user, created = User.objects.get_or_create(username=f'svc_{source}')
    if created:
        user.set_unusable_password()
        user.save(update_fields=['password'])
    profile = user.profile
    if profile.role != 'Admin':
        profile.role = 'Admin'
        profile.save(update_fields=['role'])
    return user


def resolve_external_user(source, external_id):
    from ..models import ExternalReference
    ref = ExternalReference.objects.filter(
        source=source, kind=ExternalReference.KIND_USER, external_id=str(external_id)
    ).first()
    if ref is None:
        return None
    return User.objects.filter(pk=ref.local_id).first()


class HostServiceAuthentication(BaseAuthentication):
    def authenticate(self, request):
        presented = request.META.get(KEY_HEADER)
        if not presented:
            return None
        source = _match_key(presented)
        if source is None:
            raise AuthenticationFailed('Invalid integration key.')

        act_as = request.META.get(ACT_AS_HEADER)
        if act_as:
            user = resolve_external_user(source, act_as)
            if user is None:
                raise AuthenticationFailed(f'Unknown host user "{act_as}". Sync the user first.')
            if not user.is_active:
                raise AuthenticationFailed('Host user is inactive.')
            return user, HostCredentials(source, acting_as_external_id=act_as)
        return get_service_user(source), HostCredentials(source)


try:
    from drf_spectacular.extensions import OpenApiAuthenticationExtension

    class HostServiceAuthenticationScheme(OpenApiAuthenticationExtension):
        """Shows the integration key in the generated OpenAPI document."""
        target_class = 'meat_trace.integration.authentication.HostServiceAuthentication'
        name = 'IntegrationKey'

        def get_security_definition(self, auto_schema):
            return {
                'type': 'apiKey', 'in': 'header', 'name': 'X-Integration-Key',
                'description': 'Host-app secret from INTEGRATION_API_KEYS. Add X-Act-As-User: <host user id> '
                               'to run the request as a synced user.',
            }
except ImportError:  # drf-spectacular is only needed for docs
    pass
