# Project allocation: maximum observing time with hard stop

Status: implemented, unreleased (one PR); deploy only after pyobs-core#1200 is on every site
Repos: pyobs-portal (this plan), pyobs-core (pyobs/pyobs-core#1200: `schedulable=true` and `extra="ignore"` when validating portal payloads, see correction 4)
Issue: [pyobs/pyobs-portal#251](https://github.com/pyobs/pyobs-portal/issues/251)
Date: 2026-12-19
Baseline: pyobs-portal `develop`, latest migration `0014_task_code_30_project_task_counter.py`

Draft written from the issue and a read-only pass over the portal and pyobs-core code. "Verified" means read in the code, not run.

## Corrections to the issue

1. **"Raising the allocation is a project edit and bumps it anyway" is wrong for the chosen model.** The issue picks a separate `Allocation` table. Saving an `Allocation` row does not save the `Project` row, so `Project.updated_at` (`auto_now`, `api/models.py:29`) does not move and neither does `/api/last_task_update/`. The allocation write path must bump the project explicitly (step 4).
2. **Edge detection on the observation write misses most flips.** The issue says terminal-state writes should bump the project "when the exhausted state flips". But `in_progress` already counts `min(now, end) - start`, so usage crosses the limit while the observation runs, not at the write. The terminal write sets `end = now` (pyobs-core `modules/robotic/mastermind.py:325,334`), which leaves usage almost unchanged. A before/after comparison around that write sees "exhausted" on both sides and never bumps. Fix: remember the last synced state per project (`Allocation.exhausted_at`) and compare against that (step 3).
3. **A crashed mastermind never writes again.** An observation stuck in `in_progress` keeps counting up to its ETA, so the project can become exhausted with no write at all. A periodic sweep is needed next to `mark_window_expired` (`pyobs_portal/task_scheduler.py`).
4. **Adding fields to `/api/projects/` breaks every pyobs-core poll.** pyobs-core's `Project` (`pyobs/robotic/task.py:158`) inherits `extra="forbid"` from `pyobs/utils/serialization.py:28`, and `PortalTaskArchive._get_projects` validates every row. A new `used_hours` field would raise a `ValidationError` on every poll (same footgun as `updated_at` in `2026-09-01-last-task-update-marker-includes-projects.md`). Decided fix: pyobs-core's portal archives validate portal payloads with `extra="ignore"`, passed per call through one helper (`validate_portal_payload`, used by `PortalTaskArchive` and `PortalObservationArchive`), not set on the `Task`/`Project`/`Observation` classes. Per call because `YamlTaskArchive` validates hand-written task files into the same `Task` class and should keep `forbid` there. Top level only: nested targets, constraints and merits are polymorphic pyobs-core types that the portal builds from core's `model_json_schema()`, so the portal never sends nested fields core does not know, and they keep `forbid` (passing `extra` into them would need a context flag in `PolymorphicBaseModel`, rejected as hidden coupling). `pyobs/robotic/instruments.py:19` (`_ForwardCompatibleModel`) solves the same problem at class level, where no other reader shares the models. Core then declares only the fields it uses, and once a site runs that core, the portal can add fields without breaking it. Rejected: opt-in `?usage=true` (the API grows a second shape per feature, and core's models drift from the payload) and round-tripping the fields in core (more core code, the existing "carried only so `forbid` accepts it" fields such as `Project.updated_at` show where that leads). Task YAML files, scripts and module configs keep `forbid`, where it catches typos. Ignored fields never reach the model, and `_update()` compares `model_dump()` (`taskarchive.py:139`, verified), so `used_hours` changing on every observation does not fire `on_tasks_changed`.
5. **Deleting a task lowers usage.** `Observation.task` is `on_delete=CASCADE` (`api/models.py:100`). Deleting a task (or an observation in the Django admin) removes counted observations and can un-exhaust a project. `delete_old_observations` (`api/tasks.py:22`) only deletes `canceled`/`window_expired`, which are not counted, so it is safe. See open question 4.

## Verified facts

- `Project` has `updated_at = DateTimeField(auto_now=True)` (`api/models.py:29`, migration `0009`). The issue's assumption holds.
- `/api/last_task_update/` (`api/views.py:337`) is `max(Max(Task.updated_at), Max(Project.updated_at))` over the user's accessible projects. Observations are not included; they have their own marker `/api/last_observation_update/` (`views.py:349`).
- pyobs-core `PortalTaskArchive._poll` (`taskarchive.py:75`) re-downloads only when `last_task_update` increased, then `_update()` compares project and task content (excluding `updated_at`) and calls `on_tasks_changed`. A changed task set triggers a reschedule.
- `_get_tasks` (`taskarchive.py:168`) requests `/api/tasks/` without parameters. pyobs-core#1200 (open) adds `schedulable=true`.
- `TaskList.get_queryset` (`views.py:102`) filters by accessibility and `active=True` unless `?all=true`. Default pagination is `PageNumberPagination`, `PAGE_SIZE` 100 (`settings.py:186`).
- Observation writes: POST `/api/observations/` (`ObservationList`, `views.py:133`, bulk via `many=True`, any authenticated user) and PUT `/api/observations/<pk>/` (`ObservationDetail`, `views.py:157`). pyobs-core's mastermind uses PUT for `in_progress` (start = now, end = ETA, `mastermind.py:292`) and for terminal states. Both go through `ObservationSerializer.save()`, so `post_save` fires.
- Bulk state changes bypass signals: `CancelObservation` (`views.py:253`), `CancelObservations` (`views.py:282`), `mark_window_expired` (`api/tasks.py:12`) and `cancel_pending_observations` (`api/signals.py:12`) use `QuerySet.update()`. They only produce `canceled`/`window_expired`, which are not counted, so they cannot flip a project to exhausted.
- `signals.cancel_pending_observations(task)` already cancels pending observations per task with an explicit `updated_at` stamp. In-progress observations are left alone.
- `ProjectList` POST and `ProjectDetail` (GET/PUT/PATCH) are `IsSuperUser` (`views.py:58`, `:71`). `ProjectSerializer` is `fields="__all__"` (`serializers.py:112`). Django admin `ProjectAdmin` is in `api/admin.py`.
- `TIME_ZONE = "UTC"`, `USE_TZ = True` (`settings.py:263,267`). All `DateTimeField`s are stored as aware UTC.
- Frontend: `admin_projects.js` edits projects with PATCH `projects/<code>/`, `tasks.js` groups tasks by project (`projectsByCode`), `dashboard.js:260` renders "Your projects", `taskeditor.js:664` loads projects for the dropdown. All use `apiList("projects/")`.
- Tests: `api/tests.py` (incl. `UpdateMarkerApiTests:281`, `CascadeTaskDeactivationTests:526`) plus topic files `api/test_*.py`. CI runs `makemigrations --check` and `manage.py test`.

## Design

### 1. Model and migration (`api/models.py`, new `api/migrations/0015_allocation.py`)

```python
class Allocation(models.Model):
    project = models.ForeignKey(Project, related_name="allocations", on_delete=models.CASCADE)
    hours = models.FloatField(validators=[validate_finite, MinValueValidator(0)])
    period_start = models.DateTimeField(null=True, blank=True)  # UTC, inclusive
    period_end = models.DateTimeField(null=True, blank=True)    # UTC, exclusive
    # Edge memory for the marker bump and the cancel, set by sync_exhaustion(). Not the source of
    # truth: the API always derives `exhausted` live from hours and usage.
    exhausted_at = models.DateTimeField(null=True, blank=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
```

- Constraints: `UniqueConstraint(fields=["project"], condition=Q(period_start__isnull=True, period_end__isnull=True), name="allocation_one_total_per_project")`, `CheckConstraint(hours__gte=0)`, `CheckConstraint(Q(period_start__isnull=True) | Q(period_end__isnull=True) | Q(period_start__lt=F("period_end")))`.
- No row means unlimited (the issue's "null"). `hours = 0` means "no time", exhausted immediately.
- No `site` field yet. Hub mode needs a site on `Observation` first, which does not exist. Adding a nullable `site` later is an additive migration.
- For now only period-less rows are created (serializer and admin reject periods, see open question 2). The usage code already filters by `start` in `[period_start, period_end)` when a period is set, so semesters need no rework.
- Migration `0015`, after the auto task code migration `0014`. Pure `CreateModel`, no data migration.

### 2. Usage computation (new `api/allocation.py`)

One aggregate query, no counter:

```python
COUNTED = [COMPLETED, ABORTED, FAILED, IN_PROGRESS]

def _slot_seconds(now):
    end = Case(When(state=IN_PROGRESS, then=Least(F("end"), Value(now))), default=F("end"))
    return Greatest(ExpressionWrapper(end - F("start"), output_field=DurationField()), Value(timedelta(0)))

def used_hours(project, allocation=None, now=None) -> float
def usage_by_project(projects, now=None) -> dict[str, tuple[float | None, float, bool]]  # code -> (hours, used, exhausted)
def current_allocation(project, now=None) -> Allocation | None
def is_exhausted(project, now=None) -> bool
def exhausted_project_codes(now=None) -> set[str]
```

- Per-state rules exactly as in the issue. `pending`, `canceled`, `window_expired` are excluded by the `state__in` filter.
- `Greatest(..., 0)` guards against `start > now` (clock skew) and broken rows with `end < start`.
- Period filter: `start__gte=period_start`, `start__lt=period_end` when set (issue: "observations whose start lies in it").
- `current_allocation`: the row whose period contains `now`, else the period-less row, else `None`. With only period-less rows this is a single lookup.
- `usage_by_project` uses `values("task__project").annotate(Sum(...))` so the project list costs one query, not one per project.
- `exhausted` is `used >= hours` (so `hours = 0` is exhausted).
- Inferred, not verified: `Least`/`Greatest` with a datetime `Value` and `DurationField` sums work on SQLite (Django maps them to `MIN()`/`MAX()` and `django_timestamp_diff`). Tests run on SQLite and cover this. Run the suite once against PostgreSQL too.

### 3. Exhaustion sync: cancel pending observations and bump the marker (`api/allocation.py`, `api/signals.py`, `api/tasks.py`)

`sync_exhaustion(project, now=None) -> bool`:

```python
with transaction.atomic():
    alloc = current allocation, select_for_update()
    exhausted = is_exhausted(project, now)
    was = alloc is not None and alloc.exhausted_at is not None
    if exhausted:
        cancel pending observations of the project (state=PENDING -> CANCELED, updated_at=now)
    if exhausted != was:
        Allocation.objects.filter(pk=alloc.pk).update(exhausted_at=now if exhausted else None)
        Project.objects.filter(pk=project.pk).update(updated_at=now)   # moves last_task_update
    return exhausted
```

- Cancel on every sync while exhausted, not only on the flip. Old cores without `schedulable=true` keep planning the project; this cancels those plans at the next sync. It does not reject the POST (the issue rejects that).
- `QuerySet.update()` bypasses `auto_now`, so `updated_at` is set explicitly, same pattern as `CancelObservations` and `cancel_pending_observations`.
- Factor a project-level `cancel_pending_observations_for_project(project)` next to the existing per-task helper in `signals.py`.
- In-progress observations are left running (soft limit, decided).
- When the allocation row is deleted, `was` is read before the delete in `pre_delete`; on delete the project becomes unlimited, so bump if `exhausted_at` was set.

Triggers:

| Where | Why |
|---|---|
| `post_save` on `Observation` when `state` is in `COUNTED` | Start (`in_progress`) and terminal writes from the mastermind. Cheap: skip when the project has no allocation row. |
| `post_save` / `post_delete` on `Allocation` | Allocation created, raised, lowered, removed. Always bump `Project.updated_at` on save too (issue: an allocation edit is a project edit), not only on a flip. |
| `post_delete` on `Task` | Task delete cascade can lower usage (correction 5). Implemented on `Task`, not `Observation`: a receiver on `Observation` would stop Django from fast-deleting in `delete_old_observations`. Single observations deleted in the Django admin are picked up by the periodic sync. |
| Periodic `sync_allocations` Celery task, every 5 min in `task_scheduler.py` | Usage crossing the limit during an observation, and the crashed-mastermind case (correction 3). Loops over projects with an allocation row. |

- Signal handlers run inside the request transaction. Use `transaction.on_commit` only if a test shows a problem with the bulk POST; plain inline is simpler and matches the existing `signals.py` style.
- Concurrency: `select_for_update` on the allocation row serializes two syncs on PostgreSQL. On SQLite it is a no-op, but writes are serialized anyway and a duplicate bump is harmless.

### 4. Marker

- No change to `last_task_update` itself. The project bump in step 3 moves it because `Project.updated_at` is already part of the marker (verified, `views.py:343`).
- `Allocation.updated_at` is not added to the marker. Every allocation write bumps the project, so a second source is not needed.
- Effect on pyobs-core: marker moves, archive re-downloads `?schedulable=true`, task set differs, `on_tasks_changed` fires, scheduler replans. An allocation edit without a flip also moves the marker; the content comparison then finds nothing changed and no replan happens (core ignores the usage fields, correction 4).

### 5. API (`api/views.py`, `api/serializers.py`)

`/api/tasks/?schedulable=true` (`TaskList.get_queryset`):

- Excludes tasks whose project is in `exhausted_project_codes()` (live, not `exhausted_at`).
- Also forces `active=True`, ignoring `all=true`. Inactive tasks are never schedulable.
- Values other than `true` are ignored, same as `all`. Unknown parameter on old portals is ignored by DRF, so core can ship first.
- Plain `/api/tasks/` is unchanged.

`/api/projects/` and `/api/projects/<code>/`:

- New serializer fields, always in the representation:
  - `allocation_hours`: float or `null` (unlimited), from the current allocation.
  - `used_hours`: float, rounded to 0.01.
  - `exhausted`: bool.
- `allocation_hours` is writable on POST/PATCH (superusers only, already enforced by the views). It upserts or deletes the period-less `Allocation` row in `ProjectSerializer.create()`/`update()`. `null` deletes the row.
- Breaks pyobs-core releases that still validate portal payloads with `extra="forbid"` (correction 4). Ship only after the sites run a core with #1200 (Rollout).
- The list uses `usage_by_project()` once per request, not per row (pass the dict via context).
- Read access: anyone who can see the project sees its usage (open question 3).

### 6. Django admin (`api/admin.py`)

- `AllocationInline` (TabularInline) on `ProjectAdmin`, fields `hours`, `period_start`, `period_end`, `exhausted_at` read-only. Superusers only, as today.
- `list_display` adds a computed "used / allocated" column (one query per row is acceptable in the admin).

### 7. Frontend

- `admin_projects.js` / `admin_projects.html`: "Allocation (h)" number input (empty = unlimited) in the new-project form and each row, sent as `allocation_hours`. Read-only "Used" column (`used_hours`, red badge when `exhausted`). Loads with the existing `apiList("projects/")`.
- `dashboard.js` "Your projects": add "Time" column, `12.3 / 40 h` or `12.3 h` when unlimited, "exhausted" badge.
- `tasks.js`: project card header shows an "allocation used up, not scheduled" badge when the project is exhausted. Tasks stay listed (the reason for option A).
- `taskeditor.js`: when the selected project is exhausted, show a warning under the project dropdown. Saving stays allowed.
- Pure formatting in a small helper (e.g. `formatAllocation(p)`) so it gets a Vitest test in `frontend-tests/`.
- `docs/source/api.rst`, `docs/source/frontend.rst`, `CHANGELOG.md`.

### 8. Permissions

- Create, edit, delete allocations: superusers only (`IsSuperUser` on `ProjectList` POST and `ProjectDetail`, Django admin). Matches the issue's proposal.
- Read: usage visible to everyone who can see the project.
- Restricted users: no change.

## Tests (new `api/test_allocation.py`)

Usage per state (each with one observation of 1 h, project allocation 10 h):

1. `completed`, `aborted`, `failed` each count 1 h.
2. `pending`, `canceled`, `window_expired` count 0.
3. `in_progress` with `start = now - 30 min`, `end = now + 30 min` counts 0.5 h.
4. `in_progress` with ETA in the past (`end = now - 1 h`, `start = now - 2 h`) counts 1 h, not 2 h (crash cap).
5. `in_progress` with `start` in the future counts 0 (clamp).
6. Period filter: observation with `start` before `period_start` not counted (model-level test, periods not exposed in the API yet).
7. No allocation row: `exhausted` false, `allocation_hours` null, `used_hours` still reported.
8. `hours = 0`: exhausted.

Exhaustion flip:

9. PUT an observation to `completed` with usage reaching the allocation: `exhausted` true, pending observations of the same project canceled, pending observations of another project untouched, `last_task_update` moved.
10. The correction-2 case: observation `in_progress` already over the limit (sync ran via test 12), then PUT `completed`: no second bump, pending still canceled.
11. Raising the allocation via PATCH `allocation_hours`: `exhausted` false, `exhausted_at` cleared, marker moved, task back in `?schedulable=true`.
12. Periodic `sync_allocations` with a stuck `in_progress` observation crossing the limit: flips, cancels, bumps. Second run: no bump.
13. Deleting the allocation row: unlimited, marker moved.
14. Deleting a task with counted observations un-exhausts the project and bumps the marker.
15. Pending observation POSTed for an exhausted project is accepted (201), and canceled on the next sync (behaviour for old cores).
16. `in_progress` observation of an exhausted project is not canceled (soft limit).

API:

17. `/api/tasks/?schedulable=true` omits tasks of exhausted projects, plain `/api/tasks/` still lists them.
18. `?schedulable=true&all=true` still omits inactive tasks.
18a. With more than one page, the `next` link of `?schedulable=true` keeps the parameter (pyobs-core follows `next` unchanged).
19. `/api/projects/` and `/api/projects/<code>/` return the three fields.
20. List query count does not grow with the number of projects (`assertNumQueries`).
21. Non-superuser PATCH of `allocation_hours` returns 403. Negative and non-finite values return 400.
22. Member of a private project sees its usage; non-member does not see the project at all (existing filter).

Model/migration:

23. Second period-less allocation for the same project raises `IntegrityError`. `period_start >= period_end` rejected.
24. `makemigrations --check` clean (CI).

## Rollout

1. Release pyobs-core with #1200 (`schedulable=true` and `extra="ignore"` for portal payloads). Both are safe against the current portal (an unknown query parameter is ignored by DRF, and `ignore` accepts today's payloads).
2. Upgrade all sites.
3. Only then ship the portal. The new project fields would make every poll of a core still on `forbid` fail, so this order is required, not optional.
4. Set allocations on projects.

No feature flag. Note in the CHANGELOG that this portal release needs pyobs-core with #1200 and `extra="ignore"`.

Side benefit: once all sites run `extra="ignore"`, later additive portal API fields no longer need a core release first.

## Implementation sequence (one PR, small commits; or PRs split at the marked lines)

1. Model, migration, admin inline, constraint tests (23). *(PR 1)*
2. `api/allocation.py` usage functions and tests 1 to 8.
3. `sync_exhaustion`, signals, project-level cancel helper, tests 9, 10, 13 to 16.
4. Periodic `sync_allocations` in `api/tasks.py` and `task_scheduler.py`, test 12. *(PR 2)*
5. `?schedulable=true` on `TaskList`, tests 17, 18.
6. Project serializer fields, write path, tests 11, 19 to 22. Docs `api.rst`. *(PR 3)*
7. Frontend (admin, dashboard, tasks, editor warning), Vitest for the helper, `frontend.rst`, CHANGELOG. *(PR 4)*
8. `specs/index.md` entry.

Steps 1 to 6 are backend only and can be reviewed without the UI.

## Risks

- Overrun by up to one observation (decided soft limit), plus up to 5 min of sweep latency when the limit is crossed during an observation with no write. The next observation cannot start in that window anyway on a single telescope, because the mastermind runs one task at a time.
- Every flip and every allocation edit triggers a full task re-download on all sites. Rare events, acceptable.
- `post_save` on every observation write adds one aggregate query for projects with an allocation. Not a hot path.
- Clock skew between mastermind host and portal shifts `in_progress` usage slightly. Clamped at 0, otherwise ignored.

## Open questions (with recommendations)

1. **Time zone of period boundaries.** Recommend UTC `DateTimeField`s (the whole DB is UTC already, `USE_TZ = True`), not dates. A "semester 2027A" is then entered as explicit UTC instants, e.g. noon UTC so it never splits a night in Europe.
2. ~~Periods now or later.~~ Decided 2026-12-19: period-less allocations only for now. The model has the fields; the API and admin accept only period-less rows for now. Recommend keeping it that way until semesters are actually needed, then add the period UI and a rule for "no current period" (recommend: no current row means unlimited, unless a period-less row exists).
3. ~~Who sees usage.~~ Decided 2026-12-19: everyone who can see the project (members and, for public projects, all users), read only. Only superusers edit allocations.
4. ~~Deleting tasks returns time.~~ Decided 2026-12-19: accepted. Cascade delete of a task removes its counted observations. Accepted for now (tasks are rarely deleted, deactivation is the normal path) and documented in the API docs. The alternative, protecting counted observations (`on_delete=PROTECT` or snapshotting usage), is a bigger change.
5. ~~Opt-in `?usage=true` vs. fields always on.~~ Decided 2026-12-19: fields always on, pyobs-core validates portal payloads with `extra="ignore"` per call (correction 4). Tracked in pyobs/pyobs-core#1200 together with `schedulable=true`.
6. **Hub mode.** Per-site allocation needs a site on `Observation`, which does not exist. Recommend deferring the `site` column on `Allocation` until observations carry a site, instead of adding an unused column now.
