"""System checks for the restricted-users settings (issue #198)."""

from __future__ import annotations

import re
from typing import Any

from django.conf import settings
from django.core.checks import Error, Warning, register

from pyobs.utils.time import Time


@register()
def check_restricted_constraints(app_configs: Any = None, **kwargs: Any) -> list[Any]:
    from .restrictions import _type_and_params, parse_constraint

    if not getattr(settings, "RESTRICTIONS_ENABLED", False):
        return []

    messages: list[Any] = []
    for i, data in enumerate(getattr(settings, "RESTRICTED_CONSTRAINTS", None) or []):
        where = f"RESTRICTED_CONSTRAINTS[{i}]"
        try:
            typ, model = parse_constraint(data)
        except Exception as exc:
            messages.append(Error(f"{where} does not parse: {exc}", id="api.E001"))
            continue
        if not model.stricter_fields():
            messages.append(
                Error(
                    f"{where}: {typ} cannot be used as a global limit (no field marked as stricter in pyobs-core).",
                    id="api.E002",
                )
            )
            continue
        if typ == "TimeConstraint":
            _, params = _type_and_params(data)
            if "start" not in params or "end" not in params:
                messages.append(
                    Error(f"{where}: TimeConstraint needs explicit start and end (defaults to now).", id="api.E003")
                )
            elif Time(model.end) < Time.now():
                messages.append(
                    Warning(
                        f"{where}: TimeConstraint end is in the past, so no task of a restricted user can be "
                        "scheduled.",
                        id="api.W001",
                    )
                )
    return messages


@register()
def check_restricted_scripts(app_configs: Any = None, **kwargs: Any) -> list[Any]:
    from pyobs.robotic.scripts.script import Script

    from . import restrictions
    from .schema import _container_kind, _polymorphic_field_base

    if not getattr(settings, "RESTRICTIONS_ENABLED", False):
        return []

    value = getattr(settings, "RESTRICTED_SCRIPTS", None)
    if value is None:
        return [
            Warning(
                "RESTRICTED_SCRIPTS is not set: restricted users can use any script, including CallModuleScript "
                "and the runners that evaluate Python expressions.",
                id="api.W006",
            )
        ]
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        return [Error("RESTRICTED_SCRIPTS must be a list of class names.", id="api.E006")]
    if not value:
        return [
            Warning(
                "RESTRICTED_SCRIPTS is empty: restricted users cannot save any task.",
                id="api.W004",
            )
        ]

    messages: list[Any] = []
    classes: list[type[Script]] = []
    for entry in value:
        cls = restrictions.resolve_script_entry(entry)
        if cls is None:
            messages.append(
                Warning(f"RESTRICTED_SCRIPTS: {entry} is not a concrete script class.", id="api.W003")
            )
        else:
            classes.append(cls)

    # A required nested script field needs at least one allowed class to put into it.
    for cls in classes:
        for name, info in cls.model_fields.items():
            classified = _polymorphic_field_base(info.annotation)
            if classified is None or not issubclass(classified[1], Script):
                continue
            base = classified[1]
            if _container_kind(info.annotation) == "single" and not any(
                issubclass(c, base) and c is not base for c in classes
            ):
                messages.append(
                    Warning(
                        f"RESTRICTED_SCRIPTS: {cls.__name__}.{name} needs a {base.__name__}, but none is allowed.",
                        id="api.W005",
                    )
                )
    return messages


SITEID_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,8}[a-z0-9])?$")


@register()
def check_siteid(app_configs: Any = None, **kwargs: Any) -> list[Any]:
    """SITEID is the optional prefix of generated task codes (issue #250)."""
    siteid = getattr(settings, "SITEID", "")
    if not siteid:
        return [
            Warning(
                "SITEID is not set: generated task codes have no site prefix (<project>-NNN).",
                id="api.W002",
            )
        ]
    if not SITEID_RE.match(siteid):
        return [
            Error(
                f"SITEID {siteid!r} is invalid: use 1 to 10 lowercase letters, digits or '-', "
                "not starting or ending with '-'.",
                id="api.E005",
            )
        ]
    return []
