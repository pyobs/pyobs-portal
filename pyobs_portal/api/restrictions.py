"""Restricted users (issue #198).

With ``RESTRICTIONS_ENABLED``, every authenticated user except superusers and members of the
Django group ``unrestricted`` is restricted. For restricted users, task writes must:

- contain, for every entry of ``RESTRICTED_CONSTRAINTS``, a constraint of the same type that is at
  least as strict. Which direction is stricter comes from pyobs-core (``Constraint.stricter_fields``,
  the ``x-pyobs-stricter`` schema key). Extra constraints of any type are allowed: constraints are
  ANDed, so an extra one can only make a task harder to schedule;
- only use merits whose ``Merit.max_value()`` is at most ``MAX_MERIT`` (merits are multiplied, so a
  larger value would raise the task's ranking);
- have a target;
- keep the priority at or below ``RESTRICTED_MAX_PRIORITY``;
- only use scripts from ``RESTRICTED_SCRIPTS`` (exact classes, nested scripts included). ``None``
  means no restriction on scripts, ``[]`` allows none.

The rules are checked when a task is saved and apply to whoever saves it, so an unrestricted user
may loosen a task a restricted user created. This is intended.
"""

from __future__ import annotations

import functools
import inspect
from typing import Any

from django.conf import settings
from pydantic import BaseModel

import pyobs.robotic.scheduler.constraints as constraints_module
import pyobs.robotic.scheduler.merits as merits_module
from pyobs.robotic.scheduler.constraints import Constraint
from pyobs.robotic.scheduler.merits import Merit
from pyobs.robotic.scripts.script import Script

from . import schema
from .schema import (
    _container_kind,
    _fqcn,
    _nested_model_for,
    _polymorphic_field_base,
    _subclasses,
    _unwrap_container,
)

UNRESTRICTED_GROUP = "unrestricted"
CONSTRAINT_PREFIX = "pyobs.robotic.scheduler.constraints."
MAX_MERIT = 1.0
NOT_CHECKED: Any = object()


def is_restricted(user: Any) -> bool:
    """Whether the rules apply to this user. Memoised on the user object."""
    if not getattr(settings, "RESTRICTIONS_ENABLED", False):
        return False
    if user is None or not user.is_authenticated or user.is_superuser:
        return False
    cached = getattr(user, "_pyobs_restricted", None)
    if cached is None:
        cached = not user.groups.filter(name=UNRESTRICTED_GROUP).exists()
        user._pyobs_restricted = cached
    return cached


def _type_and_params(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Accept the API form {"class": "...X", **params} and the stored form {type, params}."""
    if "class" not in data and "type" in data:
        return str(data["type"]), dict(data.get("params") or {})
    params = dict(data)
    cls = params.pop("class", None)
    if not cls:
        raise ValueError('missing "class"')
    return str(cls).split(".")[-1], params


def _parse(data: dict[str, Any], classes: dict[str, type[BaseModel]]) -> tuple[str, Any]:
    typ, params = _type_and_params(data)
    if typ not in classes:
        raise ValueError(f"unknown type {typ}")
    return typ, classes[typ].model_validate(params)


def parse_constraint(data: dict[str, Any]) -> tuple[str, Constraint]:
    return _parse(data, _subclasses(constraints_module, Constraint))


def parse_merit(data: dict[str, Any]) -> tuple[str, Merit]:
    return _parse(data, _subclasses(merits_module, Merit))


def global_constraints() -> list[tuple[str, Constraint]]:
    return [parse_constraint(c) for c in getattr(settings, "RESTRICTED_CONSTRAINTS", None) or []]


def _fmt(value: Any) -> str:
    if value is None:
        return "no limit"
    isot = getattr(value, "isot", None)
    if isot is not None:
        return str(isot)
    return f"{value:g}" if isinstance(value, float) else str(value)


def _bounds_text(model: Constraint) -> str:
    return ", ".join(
        f"{field} {'<=' if direction == 'lower' else '>='} {_fmt(getattr(model, field))}"
        for field, direction in model.stricter_fields().items()
        if getattr(model, field) is not None
    )


def _looser(typ: str, submitted: Constraint, glob: Constraint) -> list[str]:
    errors = []
    for field, direction in glob.stricter_fields().items():
        value, bound = getattr(submitted, field), getattr(glob, field)
        # None means "no limit" (e.g. an optional SolarElevationConstraint side): a global without
        # a limit on this field accepts anything, a submitted "no limit" is looser than any bound.
        if bound is None:
            continue
        ok = value is not None and (value <= bound if direction == "lower" else value >= bound)
        if not ok:
            op = "<=" if direction == "lower" else ">="
            errors.append(
                f"{typ}.{field}={_fmt(value)} is looser than the global limit (must be {op} {_fmt(bound)})."
            )
    return errors


def check_constraints(constraints: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    parsed: list[tuple[str, Constraint]] = []
    for data in constraints:
        try:
            parsed.append(parse_constraint(data))
        except Exception as exc:
            errors.append(f"Invalid constraint: {exc}")

    # Constraints are ANDed, so one submitted constraint at least as strict as a global covers it.
    for gtyp, gmodel in global_constraints():
        candidates = [model for typ, model in parsed if typ == gtyp]
        if not candidates:
            errors.append(f"Missing required constraint {gtyp} ({_bounds_text(gmodel)}).")
            continue
        problems = [_looser(gtyp, m, gmodel) for m in candidates]
        if all(problems):
            errors.extend(problems[0])
    return errors


def check_merits(merits: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    for data in merits:
        try:
            typ, model = parse_merit(data)
        except Exception as exc:
            errors.append(f"Invalid merit: {exc}")
            continue
        value = model.max_value()
        if value > MAX_MERIT:
            errors.append(
                f"{typ} can raise the task's merit by a factor of up to {_fmt(float(value))} "
                f"(must be <= {_fmt(MAX_MERIT)})."
            )
    return errors


def resolve_script_entry(entry: str) -> type[Script] | None:
    """The concrete script class a ``RESTRICTED_SCRIPTS`` entry names, or None.

    Entries come from the trusted setting, so importing them is fine. A short re-exported path is
    mapped to the canonical one first, like the script builder does.
    """
    name = schema.script_tree().get("$aliases", {}).get(entry, entry)
    try:
        cls = schema.get_class_from_string(name)
    except Exception:
        return None
    if inspect.isclass(cls) and issubclass(cls, Script) and cls is not Script and not inspect.isabstract(cls):
        return cls
    return None


@functools.cache
def _build_allowed_scripts(entries: tuple[str, ...]) -> dict[str, type[Script]]:
    aliases: dict[str, str] = schema.script_tree().get("$aliases", {})
    allowed: dict[str, type[Script]] = {}
    for entry in entries:
        cls = resolve_script_entry(entry)
        if cls is None:
            continue
        canonical = _fqcn(cls)
        allowed[canonical] = cls
        allowed.update({alias: cls for alias, target in aliases.items() if target == canonical})
    return allowed


def allowed_scripts() -> dict[str, type[Script]] | None:
    """{accepted class name: class} for ``RESTRICTED_SCRIPTS``, or None if scripts are not restricted.

    The accepted names are the canonical name of each allowed class and its re-exported short
    paths. A submitted name is only ever looked up here and never imported, so any other spelling
    is rejected. An invalid setting value allows nothing (the system check reports it).
    """
    value = getattr(settings, "RESTRICTED_SCRIPTS", None)
    if value is None:
        return None
    entries = tuple(e for e in value if isinstance(e, str)) if isinstance(value, (list, tuple)) else ()
    return _build_allowed_scripts(entries)


def _script_problems(
    data: Any, allowed: dict[str, type[Script]], loc: list[Any], base: type[Script]
) -> list[tuple[list[Any], str]]:
    """Violations in one script node, and in the scripts nested in it."""
    name = data.get("class") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not name:
        return [(loc, "no script class selected.")]
    cls = allowed.get(name) if isinstance(name, str) else None
    if cls is None or not issubclass(cls, base):
        return [(loc + ["class"], f"{name} is not allowed for your account.")]
    return _field_problems(cls, data, allowed, loc)


def _field_problems(
    cls: type[BaseModel], data: dict[str, Any], allowed: dict[str, type[Script]], loc: list[Any]
) -> list[tuple[list[Any], str]]:
    """Walk the fields of ``cls`` that hold nested scripts, also through plain nested models.

    Driven by the annotations (like ``schema._check_fields_for_classless_nodes``) rather than by
    looking for ``class`` keys: provider nodes (exposure time, pointing, ...) carry one too, but
    are not scripts.
    """
    problems: list[tuple[list[Any], str]] = []
    for field_name, info in cls.model_fields.items():
        if field_name not in data:
            continue
        value = data[field_name]
        container = _container_kind(info.annotation)
        classified = _polymorphic_field_base(info.annotation)
        if classified is not None:
            base = classified[1]
            if not issubclass(base, Script):
                continue
            if container == "array" and isinstance(value, list):
                items = list(enumerate(value))
            elif container == "map" and isinstance(value, dict):
                items = list(value.items())
            else:
                items = [(None, item) for item in _unwrap_container(value, container)]
            for key, item in items:
                item_loc = loc + [field_name] + ([] if key is None else [key])
                problems.extend(_script_problems(item, allowed, item_loc, base))
            continue
        nested = _nested_model_for(info.annotation)
        if nested is None:
            continue
        for item in _unwrap_container(value, container):
            if isinstance(item, dict):
                problems.extend(_field_problems(nested, item, allowed, loc + [field_name]))
    return problems


def script_problems(script: Any) -> list[tuple[list[Any], str]]:
    """``(loc, message)`` for every script of a task that is not allowed, empty if all are.

    ``loc`` is the path inside the script, like pydantic's. Not checked (empty) when
    ``RESTRICTED_SCRIPTS`` is None.
    """
    allowed = allowed_scripts()
    if allowed is None:
        return []
    return _script_problems(script, allowed, [], Script)


def _loc_text(loc: list[Any]) -> str:
    text = "script"
    for part in loc:
        if isinstance(part, str) and part.isidentifier():
            text += f".{part}"
        else:
            text += f"[{part!r}]"
    return text


def check_script(script: Any) -> list[str]:
    """Messages for the scripts of a task that restricted users may not use."""
    return [f"{_loc_text(loc)}: {msg}" for loc, msg in script_problems(script)]


def filter_script_tree(tree: dict[str, Any]) -> dict[str, Any]:
    """Copy of a ``schema.script_tree()`` result with only the allowed scripts.

    Empty folders are pruned. The candidates of script fields in ``$polymorphic`` are filtered the
    same way, provider candidates and ``$aliases`` stay.
    """
    allowed = allowed_scripts()
    if allowed is None:
        return tree

    def walk(node: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in node.items():
            if not isinstance(value, dict):
                result[key] = value
            elif "class" in value and "schema" in value:
                if value["class"] in allowed:
                    result[key] = value
            else:
                sub = walk(value)
                if sub:
                    result[key] = sub
        return result

    result = walk({k: v for k, v in tree.items() if not k.startswith("$")})
    for key, value in tree.items():
        if not key.startswith("$"):
            continue
        if key == "$polymorphic":
            value = {base: _filter_candidates(base, entry, allowed) for base, entry in value.items()}
        result[key] = value
    return result


def _filter_candidates(base: str, entry: dict[str, Any], allowed: dict[str, type[Script]]) -> dict[str, Any]:
    try:
        base_cls = schema.get_class_from_string(base)
    except Exception:
        return entry
    if not (inspect.isclass(base_cls) and issubclass(base_cls, Script)):
        return entry
    return {**entry, "candidates": [c for c in entry.get("candidates", []) if c.get("class") in allowed]}


def check_task(
    constraints: list[dict[str, Any]],
    merits: list[dict[str, Any]],
    has_target: bool,
    priority: float | None,
    script: Any = NOT_CHECKED,
) -> dict[str, list[str]]:
    """All rule violations for a restricted user's task, keyed like the serializer fields.

    The script is only checked if one is given (``None`` is a script that is not an object).
    """
    errors = {
        "constraints": check_constraints(constraints),
        "merits": check_merits(merits),
        "target": [] if has_target else ["A target is required for your account."],
        "priority": [],
        "script": [] if script is NOT_CHECKED else check_script(script),
    }
    max_priority = float(getattr(settings, "RESTRICTED_MAX_PRIORITY", 1.0))
    if priority is not None and priority > max_priority:
        errors["priority"].append(f"Priority {_fmt(float(priority))} exceeds the maximum of {_fmt(max_priority)}.")
    return {key: value for key, value in errors.items() if value}


def merit_allowed_by_default(cls: type[Merit]) -> bool:
    """Whether a merit type is usable at all: its default instance stays within MAX_MERIT.

    Used to hide e.g. RandomMerit from the editor. Types that need parameters to be built are
    kept; the write check still rejects bad values.
    """
    try:
        return cls().max_value() <= MAX_MERIT
    except Exception:
        return True


def _api_form(data: dict[str, Any]) -> dict[str, Any]:
    typ, params = _type_and_params(data)
    return {"class": CONSTRAINT_PREFIX + typ, **params}


def frontend_config(user: Any) -> dict[str, Any] | None:
    """The `restrictions` block of /api/site/, or None for unrestricted users.

    The stricter direction per field and the merit-factor fields come with the JSON schemas.
    """
    if not is_restricted(user):
        return None
    allowed = allowed_scripts()
    return {
        "global_constraints": [_api_form(c) for c in getattr(settings, "RESTRICTED_CONSTRAINTS", None) or []],
        "allowed_scripts": None if allowed is None else sorted({_fqcn(cls) for cls in allowed.values()}),
        "max_merit": MAX_MERIT,
        "max_priority": float(getattr(settings, "RESTRICTED_MAX_PRIORITY", 1.0)),
    }
