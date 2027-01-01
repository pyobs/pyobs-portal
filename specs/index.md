# specs/

- [plans/2026-08-20-connect-pyobs-archive.md](plans/2026-08-20-connect-pyobs-archive.md) —
  **implemented** (pyobs/pyobs-portal#89) for pyobs/pyobs-portal#82: each
  completed/aborted/failed observation gets an `archive_url` (pure link, no archive call) plus an
  on-demand frame count/reduction-status check, in the API and the Observations tab.
- [plans/2026-08-20-script-builder.md](plans/2026-08-20-script-builder.md) —
  **implemented** (pyobs/pyobs-portal#90, #91, #93) for pyobs/pyobs-portal#81:
  replaced the raw-YAML `ScriptEditor` on the task page with a visual, schema-driven script
  builder (searchable type tree, polymorphic/nested script fields, dynamic maps, live validation,
  mobile-responsive, source-view fallback for unmappable data).
- [plans/2026-08-24-module-ref-dropdowns.md](plans/2026-08-24-module-ref-dropdowns.md) —
  **implemented** for pyobs/pyobs-portal#98: module-name script fields
  (`ImagingScript.camera`/`.telescope`/…) render as dropdowns fed by pyobs-web-admin's
  `GET /api/modules/classes/`, filtered per-field by required `pyobs.interfaces` tagged in
  pyobs-core via `Annotated[str, ICamera]`-style metadata (pyobs-core#808, shipped in
  2.0.0.dev94).
- [plans/2026-09-01-portal-instrument-config-app.md](plans/2026-09-01-portal-instrument-config-app.md)
  — new `instruments` Django app: per-type capability models (camera/telescope/dome/filter
  wheels), admin-editable via a scoped `instrument-config` group, read-only nested API for the
  script builder, incl. task-duration-estimate fields (readout, filter-change, slew, dome-rotate
  times). **implemented** (#133, closed #116)

- `../../pyobs-core/specs/plans/2026-09-01-instrument-capability-duration-estimates.md` —
  follow-up to `plans/2026-09-01-portal-instrument-config-app.md` above: feeds the `instruments`
  app's capability data into `Script.estimate_duration()` in pyobs-core (`ImagingScript` + 4
  others). **proposed** (no issue yet; Repos: pyobs-core, pyobs-portal)
- [plans/2026-09-02-instrument-capability-estimate-duration-endpoint.md](plans/2026-09-02-instrument-capability-estimate-duration-endpoint.md)
  — this repo's half of the plan above: a TTL-cached `get_instrument_capabilities()` helper
  (reusing `instruments/views.py`'s `INSTRUMENT_QUERYSET`) feeding `schema.py`'s
  `estimate_duration/`, plus a `last_instrument_update/` marker (`Max(updated_at)` across all
  seven capability models) for pyobs-core's `PortalTaskArchive` to poll. **proposed** (no issue
  yet; Repos: pyobs-portal, pyobs-core)
- [plans/2026-09-01-last-task-update-marker-includes-projects.md](plans/2026-09-01-last-task-update-marker-includes-projects.md)
  — `/api/last_task_update/` only tracks `Max(Task.updated_at)`, so a `Project` edit (e.g.
  priority) never moves the marker and pyobs-core's `PortalTaskArchive` never re-polls; adds
  `Project.updated_at` (new field + migration) and folds it into the marker query.
  **implemented** (pyobs-core#848; PR #134; Repos: pyobs-portal; pyobs-core-side consumer fix
  pyobs-core#854)

Most design docs, plans, and ADRs that concern (or are partly implemented in) this repo live in
`pyobs-core`'s `specs/` — see
`../../pyobs-core/specs/design/obsnum_fits_header.md` (#738, `Observation.obsnum`: Django model +
migration + serializer changes needed here).

- `../../pyobs-core/specs/plans/2026-09-04-roof-open-close-capability.md` — new `RoofCapability`
  model in this repo's `instruments` app (`module_name` + `open_close_time_s`, mirrors
  `DomeCapability`'s shape) for a plain open/close roof, plus the pyobs-core-side mirror and
  script wiring. **implemented, pending PR merge** (pyobs-core#877; Repos: pyobs-core,
  pyobs-portal; this repo's PR #149)
- `../../pyobs-core/specs/plans/2026-09-04-camera-filterwheel-descriptive-fields.md` —
  `CameraCapability.model`/`sensor_type`, `FilterWheelCapability.model`; makes
  `FilterWheelCapability.module_name` required (was nullable, but a blank value made the row
  permanently unreachable by pyobs-core's lookup — a real bug, not a supported case).
  **implemented, pending PR merge** (no issue; Repos: pyobs-core, pyobs-portal)

- `../../pyobs-core/specs/adrs/0013-renaming-pyobs-robotic-backend.md` — naming decision for this
  repo (accepted 2026-08-24, name is `pyobs-portal`), with the considered-and-rejected name
  alternatives and the full rename surface (repo, package, Docker image, Keycloak client,
  cross-repo references); execution checklist:
  `../../pyobs-core/specs/plans/2026-08-24-rename-robotic-backend-to-portal.md`.
- `../../pyobs-core/specs/design/shared-authz-keycloak.md` — proposed: centralized authorization
  via Keycloak groups/roles; replaces this repo's per-service `is_active` activation and syncs
  `is_superuser` from a `portal-admin` client role (issue #823).
- `../../pyobs-core/specs/plans/2026-10-13-fits-header-scheduler-merit.md` — this repo's half: store
  `Observation.priority` (the scheduler's plan-time ranking value, which every 2.x pyobs-core already
  sends and this portal dropped) in a nullable column and expose it in the API, so the mastermind can
  write it as `HIERARCH REQ MERIT` into the FITS header (pyobs-core#962, part 8). **implemented**
  (Repos: pyobs-core, pyobs-portal)

- [plans/2026-10-14-typed-config-choices.md](plans/2026-10-14-typed-config-choices.md) — **implemented; release pending** (related pyobs-gui#211).
  Preserve JSON Schema enum types through DOM forms and show shared choice labels.

- [plans/2026-10-15-portal-issue-169.md](plans/2026-10-15-portal-issue-169.md) — implementation of #169: local setup, packaging, bounded priorities and pending-observation cancellation.

- [plans/2026-11-14-restricted-users-constraints-merits.md](plans/2026-11-14-restricted-users-constraints-merits.md) —
  with `RESTRICTIONS_ENABLED`, everyone except superusers and the Keycloak-synced `unrestricted`
  group is restricted: global constraints (`RESTRICTED_CONSTRAINTS`, cannot be removed or
  loosened), bounded merits, target required, capped priority, enforced in
  `TaskSerializer.validate`, the schema endpoints and the task editor; removes
  `SolarElevationConstraint.direction` in pyobs-core first. **implemented, unreleased** (#198; Repos:
  pyobs-core, pyobs-portal; related #197, pyobs-core#1126)

- [plans/2026-12-19-auto-task-code.md](plans/2026-12-19-auto-task-code.md) —
  generate `<site>-<project>-NNN` (site prefix only if the optional `SITEID` is set) when a task's code is empty (per-project
  counter, `Task.code` widened to 30), restricted users always get a generated code, code fixed on
  update. **implemented, unreleased** (#250; Repos: pyobs-portal)

- [plans/2026-12-19-project-allocation.md](plans/2026-12-19-project-allocation.md) —
  per-project time allocation (hours) with a hard stop: usage derived from observation slot times,
  exhausted projects left out of `/api/tasks/?schedulable=true` and their pending observations
  canceled, usage fields on `/api/projects/`, marker bump on every flip. Needs pyobs-core with
  `schedulable=true` and `extra="ignore"` released first. **implemented, unreleased** (#251; Repos: pyobs-core,
  pyobs-portal; pyobs-core#1200)

- [plans/2026-12-20-restricted-scripts.md](plans/2026-12-20-restricted-scripts.md) —
  `RESTRICTED_SCRIPTS`: one global list of allowed script classes for restricted users (default
  `None` = unrestricted, `[]` = none), exact class names via `$aliases`, nested scripts
  (`SequentialRunner.scripts`, `ConditionalRunner.true`, ...) found by an annotation walk, filtered
  `/api/schema/scripts/` tree, editor notice, system checks. **implemented, unreleased** (extends #198; Repos:
  pyobs-portal)
- [plans/2027-01-01-status-endpoint.md](plans/2027-01-01-status-endpoint.md) — **implemented**,
  unreleased: `GET /api/status/` with observing/reserved/idle and the roof state from
  pyobs-web-admin, for users without access to web-admin.
- [plans/2027-01-01-push-notifications.md](plans/2027-01-01-push-notifications.md) — **implemented**,
  unreleased: push messages to the app when an observation has finished, failed or was aborted, for
  the members of its project, with settings per user and muted projects.
