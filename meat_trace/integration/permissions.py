from rest_framework.permissions import BasePermission

from .authentication import HostCredentials


class IsHostService(BasePermission):
    """Only callers presenting a valid integration key (the host app's backend)."""

    def has_permission(self, request, view):
        return isinstance(request.auth, HostCredentials)
