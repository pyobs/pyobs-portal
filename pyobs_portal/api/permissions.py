from rest_framework.permissions import BasePermission


class IsSuperUser(BasePermission):
    """Portal admins are superusers.

    Not DRF's IsAdminUser, which checks `is_staff`: Keycloak admins only get `is_superuser`
    (see authentication/keycloak.py).
    """

    def has_permission(self, request, view) -> bool:
        return bool(request.user and request.user.is_superuser)
