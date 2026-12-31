from django.conf import settings
from rest_framework.permissions import SAFE_METHODS, BasePermission

# Django group whose members may manage reservations, synced from Keycloak (authentication/keycloak.py)
RESERVATIONS_GROUP = "reservations"


def can_manage_reservations(user) -> bool:
    if not settings.RESERVATIONS_ENABLED or not user or not user.is_authenticated:
        return False
    return user.is_superuser or user.groups.filter(name=RESERVATIONS_GROUP).exists()


class ReservationPermission(BasePermission):
    """Every authenticated user may read reservations, only some may change them."""

    def has_permission(self, request, view) -> bool:
        if request.method in SAFE_METHODS:
            return bool(request.user and request.user.is_authenticated)
        return can_manage_reservations(request.user)


class IsSuperUser(BasePermission):
    """Portal admins are superusers.

    Not DRF's IsAdminUser, which checks `is_staff`: Keycloak admins only get `is_superuser`
    (see authentication/keycloak.py).
    """

    def has_permission(self, request, view) -> bool:
        return bool(request.user and request.user.is_superuser)
