"""What the telescope is doing, in words that are fine for everyone with an account.

Someone without access to web-admin sees here whether the roof is open and whether an observation is running. An
observation of a project the user may not see is only "another project": no name, no project, no target.
"""

import time
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone

from . import webadmin
from .models import Observation, ObservationState, Reservation

# The end of a running observation is what the mastermind estimated at its start, and it may take longer. The same as in
# the app (OBSERVATION_GRACE_MS in pyobs-web-client).
_OBSERVATION_GRACE = timedelta(minutes=30)

_ROOFS_KEY = "pyobs_portal.api.site_status.roofs"
_ROOFS_TTL = 30  # seconds
# Where the roof modules are changes rarely. Kept for a day, so that a roof is "unknown" and not missing while web-admin
# is down, but looked up again after ten minutes.
_PLACES_KEY = "pyobs_portal.api.site_status.roof_places"
_PLACES_TTL = 86400
_PLACES_REFRESH = 600

# pyobs-core's MotionStatus as the state of a roof, the same as in the app (roofApi.ts in pyobs-web-client). "tracking"
# is a dome that follows the telescope.
_MOTION_TO_ROOF = {
    "parked": "closed",
    "positioned": "open",
    "idle": "open",
    "tracking": "open",
    "initializing": "moving",
    "parking": "moving",
    "slewing": "moving",
    "aborting": "moving",
    "calibrating": "moving",
    "error": "error",
}


def telescope(user: User) -> dict[str, Any]:
    """{"state": "observing" | "reserved" | "idle", "until": end, "task": {"id", "name"} or None}.

    "task" is only there while observing, and None if the user may not see its project. "until" is an estimate then, and can
    have passed already.
    """
    now = timezone.now()
    # Not only the state: a mastermind that crashed can leave an observation in_progress forever.
    obs = (
        Observation.objects.filter(state=ObservationState.IN_PROGRESS, start__lte=now, end__gt=now - _OBSERVATION_GRACE)
        .select_related("task__project")
        .order_by("-start")
        .first()
    )
    if obs is not None:
        project = obs.task.project
        visible = user.is_superuser or project.public or project.users.filter(pk=user.pk).exists()
        task = {"id": obs.task.code, "name": obs.task.name} if visible else None
        return {"state": "observing", "until": obs.end, "task": task}

    if settings.RESERVATIONS_ENABLED:
        reservation = Reservation.objects.filter(start__lte=now, end__gt=now).order_by("-end").first()
        if reservation is not None:
            return {"state": "reserved", "until": reservation.end}
    return {"state": "idle"}


def roofs() -> list[dict[str, Any]] | None:
    """[{"name", "state", "updated"}, ...] for the roof modules, cached briefly.

    "state" is open, closed, moving, error or unknown, "updated" is when the module published it. Empty if there is no
    roof module or no web-admin, None if web-admin doesn't answer and it isn't known whether there is one.
    """
    if not settings.WEBADMIN_URL or not settings.WEBADMIN_TOKEN:
        return []
    cached = cache.get(_ROOFS_KEY)
    if cached is None:
        # In a dict, since the answer itself can be None.
        cached = {"roofs": _read_roofs()}
        cache.set(_ROOFS_KEY, cached, _ROOFS_TTL)
    return cached["roofs"]


def _read_roofs() -> list[dict[str, Any]] | None:
    places = _roof_places()
    if places is None:
        return None
    # The known ones first: one that isn't running has no state, but it is still there.
    found = {(host, name): _roof(name, {}) for host, name in places["roofs"]}
    for host in places["hosts"]:
        for module in webadmin.get_motion_states(host) or []:
            name = module.get("name")
            if isinstance(name, str) and _is_roof(module):
                found[host, name] = _roof(name, module)
    return list(found.values())


def _roof_places() -> dict[str, Any] | None:
    """The roof modules as (host, name), and the hosts to ask. None if web-admin never answered."""
    known = cache.get(_PLACES_KEY)
    if known is not None and time.time() - known["at"] < _PLACES_REFRESH:
        return known
    modules = webadmin.get_module_classes_quickly()
    if modules is None:
        return known
    # A web-admin that doesn't know the interfaces of a module (yet) can't tell whether it is a roof, but the module can.
    unclear = {m["host"] for m in modules if not isinstance(m.get("interfaces"), list)}
    found = [(m["host"], m["name"]) for m in modules if _is_roof(m)]
    places = {"at": time.time(), "roofs": found, "hosts": sorted(unclear | {host for host, _ in found})}
    cache.set(_PLACES_KEY, places, _PLACES_TTL)
    return places


def _is_roof(module: dict[str, Any]) -> bool:
    interfaces = module.get("interfaces")
    return isinstance(interfaces, list) and "IRoof" in interfaces


def _part(module: dict[str, Any], key: str) -> Any:
    values = module.get(key)
    return values.get("IMotion") if isinstance(values, dict) else None


def _roof(name: str, module: dict[str, Any]) -> dict[str, Any]:
    motion, updated = _part(module, "states"), _part(module, "updated")
    status = motion.get("status") if isinstance(motion, dict) else None
    try:
        published = datetime.fromtimestamp(updated, dt_timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        published = None
    return {
        "name": name,
        "state": _MOTION_TO_ROOF.get(status, "unknown") if isinstance(status, str) else "unknown",
        "updated": published,
    }
