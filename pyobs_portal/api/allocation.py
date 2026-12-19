"""Project allocation: used observing time and the hard stop (issue #251).

Used time is the slot time `end - start` of the observations that occupied the telescope, always
computed from the observations when it is read, never kept in a counter:

- `completed`, `aborted`, `failed`: counted.
- `in_progress`: `min(now, end) - start`. `end` is the ETA while running, so an observation left
  stuck by a crashed mastermind stops counting at its ETA.
- `pending`, `canceled`, `window_expired`: not counted.

A project is exhausted when its used time reaches its allocation. Exhausted projects are left out
of `/api/tasks/?schedulable=true`; their task rows stay untouched, so raising the allocation makes
them schedulable again without any user interaction.
"""

import logging
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Case, DateTimeField, DurationField, ExpressionWrapper, F, Q, Sum, Value, When
from django.db.models.functions import Greatest, Least
from django.utils import timezone

from .models import Allocation, Observation, ObservationState, Project

log = logging.getLogger(__name__)

COUNTED_STATES = [
    ObservationState.COMPLETED,
    ObservationState.ABORTED,
    ObservationState.FAILED,
    ObservationState.IN_PROGRESS,
]

# (allocated hours or None for unlimited, used hours, exhausted)
Usage = tuple[float | None, float, bool]


def _slot_duration(now: datetime):
    """Counted duration of one observation, clamped at zero (clock skew, broken rows)."""
    end = Case(
        When(state=ObservationState.IN_PROGRESS, then=Least(F("end"), Value(now, output_field=DateTimeField()))),
        default=F("end"),
        output_field=DateTimeField(),
    )
    duration = ExpressionWrapper(end - F("start"), output_field=DurationField())
    return Greatest(duration, Value(timedelta(0), output_field=DurationField()), output_field=DurationField())


def _counted(now: datetime, allocation: Allocation | None = None):
    queryset = Observation.objects.filter(state__in=COUNTED_STATES).order_by()
    if allocation is not None and allocation.period_start is not None:
        queryset = queryset.filter(start__gte=allocation.period_start)
    if allocation is not None and allocation.period_end is not None:
        queryset = queryset.filter(start__lt=allocation.period_end)
    return queryset


def current_allocation(project: Project | str, now: datetime | None = None) -> Allocation | None:
    """The allocation whose period contains `now`, else the one without a period, else None."""
    now = now or timezone.now()
    project_id = project.pk if isinstance(project, Project) else project
    allocations = Allocation.objects.filter(project_id=project_id)
    in_period = allocations.filter(
        Q(period_start__isnull=True) | Q(period_start__lte=now),
        Q(period_end__isnull=True) | Q(period_end__gt=now),
    ).exclude(period_start__isnull=True, period_end__isnull=True)
    return in_period.order_by("period_start").first() or allocations.filter(
        period_start__isnull=True, period_end__isnull=True
    ).first()


def used_hours(project: Project | str, allocation: Allocation | None = None, now: datetime | None = None) -> float:
    now = now or timezone.now()
    project_id = project.pk if isinstance(project, Project) else project
    total = (
        _counted(now, allocation)
        .filter(task__project_id=project_id)
        .aggregate(total=Sum(_slot_duration(now)))["total"]
    )
    return total.total_seconds() / 3600 if total else 0.0


def _usage(allocation: Allocation | None, used: float) -> Usage:
    if allocation is None:
        return None, used, False
    return allocation.hours, used, used >= allocation.hours


def usage_for_project(project: Project | str, now: datetime | None = None) -> Usage:
    now = now or timezone.now()
    allocation = current_allocation(project, now)
    return _usage(allocation, used_hours(project, allocation, now))


def usage_by_project(projects, now: datetime | None = None) -> dict[str, Usage]:
    """Usage for many projects with a fixed number of queries (for list endpoints)."""
    now = now or timezone.now()
    codes = [p.pk if isinstance(p, Project) else p for p in projects]
    totals = dict(
        _counted(now)
        .filter(task__project_id__in=codes)
        .values_list("task__project_id")
        .annotate(total=Sum(_slot_duration(now)))
    )
    allocations = {
        a.project_id: a
        for a in Allocation.objects.filter(project_id__in=codes, period_start__isnull=True, period_end__isnull=True)
    }
    has_period = set(
        Allocation.objects.filter(project_id__in=codes)
        .exclude(period_start__isnull=True, period_end__isnull=True)
        .values_list("project_id", flat=True)
    )
    result = {}
    for code in codes:
        if code in has_period:
            # Periods are not exposed yet; fall back to the exact per-project computation.
            result[code] = usage_for_project(code, now)
            continue
        total = totals.get(code)
        result[code] = _usage(allocations.get(code), total.total_seconds() / 3600 if total else 0.0)
    return result


def exhausted_project_codes(now: datetime | None = None) -> set[str]:
    """Codes of all projects whose allocation is used up, derived live (not from `exhausted_at`)."""
    codes = Allocation.objects.values_list("project_id", flat=True).distinct()
    return {code for code, (_, _, exhausted) in usage_by_project(list(codes), now).items() if exhausted}


def format_usage(hours: float | None, used: float, exhausted: bool) -> str:
    text = f"{used:.1f} h" if hours is None else f"{used:.1f} / {hours:g} h"
    return f"{text} (exhausted)" if exhausted else text


def cancel_pending_observations_for_project(project_id: str, now: datetime) -> int:
    # QuerySet.update() bypasses auto_now, so stamp updated_at explicitly to keep the
    # last_observation_update marker accurate (same pattern as signals.cancel_pending_observations).
    count = Observation.objects.filter(task__project_id=project_id, state=ObservationState.PENDING).update(
        state=ObservationState.CANCELED, updated_at=now
    )
    if count:
        log.info("Canceled %d pending observation(s) of exhausted project %s.", count, project_id)
    return count


def bump_project(project_id: str, now: datetime | None = None) -> None:
    """Move the project's updated_at, and with it /api/last_task_update/, so pyobs-core re-polls."""
    Project.objects.filter(pk=project_id).update(updated_at=now or timezone.now())


def sync_exhaustion(project: Project | str, now: datetime | None = None) -> bool:
    """Act on the project's exhausted state; returns it.

    While exhausted, cancels the project's pending observations: they are already planned and the
    mastermind would otherwise still run them (also covers sites whose pyobs-core does not request
    `schedulable=true` yet). When the state flips, bumps the project so the scheduler re-polls.
    In-progress observations keep running (soft limit). The last state acted on is kept in
    `Allocation.exhausted_at`, because usage crosses the limit while an observation runs, not at a
    write, so a before/after comparison around a write would miss the flip.
    """
    now = now or timezone.now()
    project_id = project.pk if isinstance(project, Project) else project
    with transaction.atomic():
        allocation = current_allocation(project_id, now)
        if allocation is None:
            return False
        allocation = Allocation.objects.select_for_update().get(pk=allocation.pk)
        exhausted = used_hours(project_id, allocation, now) >= allocation.hours
        if exhausted:
            cancel_pending_observations_for_project(project_id, now)
        if exhausted != (allocation.exhausted_at is not None):
            Allocation.objects.filter(pk=allocation.pk).update(exhausted_at=now if exhausted else None)
            bump_project(project_id, now)
            log.info("Project %s is %s.", project_id, "exhausted" if exhausted else "no longer exhausted")
    return exhausted
