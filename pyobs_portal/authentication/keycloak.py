"""pyobs-auth USER_RESOLVER for pyobs-portal.

Mirrors pyobs-archive's resolver: Keycloak's `sub` claim is the join key (see pyobs-core's
shared-auth design doc), stored on KeycloakIdentity. First Keycloak login for an existing local
User (matched by email, falling back to username) links the two rather than minting a second,
disconnected User. Staff, superusers and accounts without a password are only matched by email: a
login that merely has their username is refused. Newly-minted accounts are active by default:
authorization is now the PYOBS_AUTH['REQUIRED_GROUPS'] claims gate (Keycloak group membership), not
local activation - see pyobs-core's specs/design/shared-authz-keycloak.md.

`is_superuser` is synced from the `portal-admin` Keycloak client role on every resolve (login and
- once pyobs-auth's session-refresh middleware is wired in - token refresh), so portal's existing
`is_superuser`-gated endpoints (pyobs_portal/api/views.py, pyobs_portal/frontend/views.py) keep
working without rewriting them, and a role revoked in Keycloak is picked up here too. `portal-admin`
does NOT set `is_staff` - that's the separate flag that unlocks the raw Django admin backend
(`/admin/`, every registered model, no scoping), a bigger grant than portal's own business-logic
superuser checks. It has a role of its own, `django-admin` (see pyobs_auth.roles), which sets both
flags, since staff without superuser gets an empty admin.

The `portal-reservations` client role is synced the same way, into the Django group "reservations".

Sharp edge, by design: since `is_superuser` is unconditionally re-derived from the role on every
resolve, a locally-promoted superuser (`createsuperuser`, Django admin) who also has a linked
Keycloak identity gets demoted at their next login/refresh if they hold neither role in
Keycloak - Keycloak is the source of truth here, not whichever flag happened to be set locally.
"""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings as django_settings
from django.contrib.auth.models import Group, User
from pyobs_auth.roles import DJANGO_ADMIN_ROLE, has_client_role, issued_to_this_service

from pyobs_portal.authentication.models import KeycloakIdentity

PORTAL_ADMIN_CLIENT_ROLE = "portal-admin"
RESERVATIONS_CLIENT_ROLE = "portal-reservations"

_logger = logging.getLogger(__name__)


def _is_protected(user: User) -> bool:
    """Whether `user` must not be linked just because a Keycloak username matches.

    True for staff, superusers and accounts without a password, e.g. those of other services, which
    only use an API token. Whoever gets that username in Keycloak would take over the account, and
    the role sync would strip its rights.
    """
    return (
        user.is_staff
        or user.is_superuser
        or not user.password
        or not user.has_usable_password()
    )


def resolve_user(claims: dict[str, Any]) -> User | None:
    sub = claims["sub"]

    try:
        user = KeycloakIdentity.objects.get(keycloak_sub=sub).user
    except KeycloakIdentity.DoesNotExist:
        user = None

    if user is None:
        email = claims.get("email")
        username = claims.get("preferred_username") or sub

        user = User.objects.filter(email=email).first() if email else None
        if user is None:
            # Falls back to username since email matching alone misses accounts that predate
            # having an email address set (e.g. an admin-created local User) - without this,
            # User.objects.create() below hits a UNIQUE constraint on username instead of linking
            # the existing account.
            user = User.objects.filter(username=username).first()
            if user is not None and _is_protected(user):
                _logger.warning(
                    "Keycloak login refused: the username %r belongs to a local account that is staff, superuser or "
                    "has no password. To link it, set its email address to the one in Keycloak.",
                    username,
                )
                return None
        if user is None:
            user = User.objects.create(
                username=username, email=email or "", is_active=True
            )

        KeycloakIdentity.objects.update_or_create(
            user=user, defaults={"keycloak_sub": sub}
        )

    is_django_admin = has_client_role(claims, DJANGO_ADMIN_ROLE)
    is_superuser = is_django_admin or has_client_role(claims, PORTAL_ADMIN_CLIENT_ROLE)
    is_staff = is_django_admin if issued_to_this_service(claims) else user.is_staff
    if (user.is_superuser, user.is_staff) != (is_superuser, is_staff):
        user.is_superuser = is_superuser
        user.is_staff = is_staff
        user.save(update_fields=["is_superuser", "is_staff"])

    _sync_unrestricted_group(user, claims)
    _sync_reservations_group(user, claims)
    return user


def _sync_reservations_group(user: User, claims: dict[str, Any]) -> None:
    """Mirror the `portal-reservations` client role into the Django group "reservations".

    Tokens issued to another client may lack the role without it having been revoked, so they change
    nothing.
    """
    from pyobs_portal.api.permissions import RESERVATIONS_GROUP

    if not issued_to_this_service(claims):
        return
    group, _ = Group.objects.get_or_create(name=RESERVATIONS_GROUP)
    if has_client_role(claims, RESERVATIONS_CLIENT_ROLE):
        user.groups.add(group)
    else:
        user.groups.remove(group)


def _sync_unrestricted_group(user: User, claims: dict[str, Any]) -> None:
    """Mirror KEYCLOAK_UNRESTRICTED_GROUP into the Django group "unrestricted" (issue #198).

    Exact path match, like pyobs-auth's REQUIRED_GROUPS. Not configured -> membership is left
    alone, so it can be managed in the Django admin instead.
    """
    from pyobs_portal.api.restrictions import UNRESTRICTED_GROUP

    keycloak_group = getattr(django_settings, "KEYCLOAK_UNRESTRICTED_GROUP", "")
    if not keycloak_group:
        return
    group, _ = Group.objects.get_or_create(name=UNRESTRICTED_GROUP)
    if keycloak_group in (claims.get("groups") or []):
        user.groups.add(group)
    else:
        user.groups.remove(group)
