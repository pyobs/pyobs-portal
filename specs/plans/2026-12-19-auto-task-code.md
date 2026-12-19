# Auto-generate task code when left empty

Status: proposed, design decisions made (no go-ahead to implement yet, nothing implemented)
Repos: pyobs-portal
Issue: [pyobs/pyobs-portal#250](https://github.com/pyobs/pyobs-portal/issues/250)
Date: 2026-12-19
Baseline: pyobs-portal `develop`, v2.8.26

Draft written by an Opus subagent from the issue and a read-only pass over the code. "Verified" means read in the code, not run.

## Corrections to the issue

1. The issue gives two formats. Summary and Plan step 2 say `<project>-NNN`, Decisions says `<site>-<project>-NNN`. This plan follows Decisions. **Confirmed by Tim (2026-12-19): the site is part of the code.**
2. The PATCH suspicion is right (verified by reading). PUT/PATCH with a different `id` runs an UPDATE on the new primary key, finds no row, and INSERTs a copy. The old task stays, and `update()` then recreates constraints, merits and target on the copy only. A rename onto an existing code fails with 400 through `UniqueValidator`. Code must become fixed on update.
3. Restricted users must be handled in `TaskSerializer.to_internal_value()`, not `validate()`. The `UniqueValidator` runs at field level before `validate()`, so a restricted user submitting an existing code (e.g. from an imported YAML) would get "already exists" instead of having the code ignored.

## Verified facts

- `Project.code` and `Task.code` are `CharField(max_length=10, primary_key=True)`. `Constraint.task`, `Merit.task`, `Observation.task` are FKs to Task, `Target.task` is a OneToOneField, all CASCADE. Latest migration is `0013_strip_solar_elevation_direction.py`.
- DB is SQLite by default, PostgreSQL with `SQL_ENGINE=django.db.backends.postgresql` (`settings.py:140`).
- `TaskSerializer` (`api/serializers.py:164`) uses `fields="__all__"`. `to_internal_value` renames `id` to `code`. `create()` calls `Task.objects.create(**validated_data)`.
- Tasks are created only through `TaskListForProject` (POST `projects/<pk>/tasks/`) and the Django admin (superusers only).
- `is_restricted` (`api/restrictions.py:38`) is False when `RESTRICTIONS_ENABLED` is off and for superusers. `/api/site/` returns `restrictions: null` for unrestricted users.
- `Project.code` has no character validation.
- pyobs-archive `Frame.REQNUM` is `max_length=30` (pyobs-core `mastermind.py:373` writes `REQNUM = task.id`), `SITEID` is `max_length=10`. The portal has no SITEID setting, only `SITE_LATITUDE`, `SITE_LONGITUDE`, `SITE_ELEVATION`.
- CI (`.github/workflows/test.yml`, `core-release.yml`) runs `manage.py check`, `makemigrations --check` and `manage.py test`.
- Frontend: `taskeditor.js` disables the code field for existing tasks (~682), enables it for new ones (~715), redirects after create to the submitted `payload.id` (~947), clone uses `?clone=X&code=Y` and the clone OK button does nothing when the code is empty (`task_detail.html` ~303).

## Steps

### 1. Model and migration (`api/models.py`, new `api/migrations/0014_*.py`)

- `Task.code`: `max_length=30` (matches `Frame.REQNUM`).
- `Project.task_counter = PositiveIntegerField(default=0)`, last number used. Starting at 0 is fine, the skip-taken loop handles clashes with existing codes.
- Migration is one AlterField plus one AddField. On PostgreSQL, Django retypes the FK columns (`api_constraint.task_id`, `api_merit.task_id`, `api_target.task_id`, `api_observation.task_id`) and recreates the FK constraints. On SQLite the tables are rebuilt.
- Inferred, not verified: widening a varchar takes an ACCESS EXCLUSIVE lock but needs no rewrite. Run `sqlmigrate api 0014` and rehearse on a dump of the real database before deploying.

### 2. Optional `SITEID` setting and system check

- `settings.py`: `SITEID = os.environ.get("SITEID", "").strip()` next to the `SITE_*` block (`settings.py:285`). `local_settings` can override.
- `api/checks.py`: new check. If `SITEID` is set: Error `api.E005` if not matching `^[a-z0-9-]{1,10}$` or if it starts or ends with `-`. If unset: Warning `api.W002` ("codes are generated without a site prefix").
- Add `site_id` to the `/api/site/` response for the frontend placeholder.
- Update `.env.example`, `docs/source/configuration.rst`, `docs/source/api.rst`, `CHANGELOG.md`. CI needs no new variable.
- Decided: `SITEID` is optional, so the upgrade is not breaking. Unset gives the format `<project>-NNN` (today's behaviour for existing deployments, only the generation is new). Not generating at all when unset was rejected: restricted users cannot enter a code and would be locked out of creating tasks.

### 3. Generation (`api/serializers.py`, helper `generate_task_code(project)`)

```python
with transaction.atomic():
    p = Project.objects.select_for_update().get(pk=project.pk)
    n = p.task_counter
    prefix = (f"{settings.SITEID}-" if settings.SITEID else "") + f"{slug(project.code)}-"
    while True:
        n += 1
        code = f"{prefix}{n:03d}"
        if len(code) > 30:
            raise ValidationError({"id": ["Generated code too long."]})
        if not Task.objects.filter(pk=code).exists():
            break
    Project.objects.filter(pk=p.pk).update(task_counter=n)
    # insert the task and its children in this same transaction
```

- Numbers are never reused, the counter only goes up. A rolled-back create rolls back its bump, which is fine.
- Manual codes already taken are skipped by the exists loop. The same loop covers two projects whose codes differ only in case.
- Use queryset `.update()` on purpose: it does not bump `Project.updated_at`, which feeds the last-task-update marker (`views.py:343`) that pyobs-core polls.
- Limit of 999 generated tasks per project (decided). When `task_counter` is 999, generation returns 400 ("task limit of 999 reached for this project"). Because numbers are never reused, deleted tasks still count against the limit. A superuser can reset `task_counter` in the admin. Manual codes are not limited. This also keeps `Meta.ordering = ["code"]` correct within a project, since the number is always 3 digits.
- `slug()`: lowercase, replace anything outside `[a-z0-9-]` with `-`, so generated codes cannot break `tasks/<str:pk>/` URLs.
- On SQLite `select_for_update` is a no-op. Writes are serialized, but two creators can still collide on the exists check, so wrap `Task.objects.create` in a nested `transaction.atomic()` and catch `IntegrityError`. Generated code: retry up to 5 times. Manual code: `ValidationError({"id": ["task with this code already exists."]})`. This also closes an existing race that gives a 500 today.
- Wrap all of `create()` in `transaction.atomic()` so a failure while inserting constraints, merits or target leaves no half-created task and no used-up number.

### 4. Serializer field and restricted users (`api/serializers.py`)

- Declare `code = serializers.CharField(max_length=30, required=False, allow_blank=True, validators=[UniqueValidator(queryset=Task.objects.all())])`.
- `to_internal_value()`, after mapping `id` to `code`, before `super()`:
  - Create (`self.instance is None`) and restricted user: drop `code` from the data (copy first if it is a QueryDict).
  - Update: if `code` is present and differs from `self.instance.pk`, raise `ValidationError({"id": ["The task code cannot be changed."]})`. If it is the same, drop it. The editor's PUT sends `id: els.code.value`, equal to `taskId`, so it keeps working.
- `create()`: empty `code` means generate, otherwise keep the manual code (unrestricted users and superusers keep free choice).
- `to_representation` already returns `id`, so the 201 carries the generated code.
- Django admin stays as is (superusers only, code required there).

### 5. Frontend (`taskeditor.js`, `task_detail.html`, `docs/source/frontend.rst`)

- New task: code optional, placeholder `auto (<site_id>-<project>-NNN)`, or `auto (<project>-NNN)` when `site_id` is empty, updated when the project dropdown changes.
- Restricted users (`siteConfig.restrictions` set): hide the field or show it disabled ("assigned on save"), send no `id`. Cosmetic only, the server enforces it.
- Save: redirect using the POST response (`created.id`), not the submitted code (~947).
- Clone: allow an empty code (remove the `if (newCode)` guard), hide the code input for restricted users.
- Import: YAML keeps its `id`. Restricted users get it ignored server-side, others see it in the field and can clear it.
- Export and `estimate_duration`: empty `id` is already handled for new tasks.

### 6. Index

Add an entry to `specs/index.md`.

## Tests (new `api/test_task_code.py`, `override_settings(SITEID="monetn")`, `test_restrictions.RESTRICTED` where needed)

1. POST with no `id` and with empty `id` both return `monetn-pceb-001`, counter is 1. Second POST gives `-002`.
2. Project code `PCEB` gives lowercase `monetn-pceb-001`.
3. No reuse after delete (delete via ORM, no DELETE endpoint): create `001`, delete, create gives `002`.
4. Manual code kept for unrestricted member and superuser, counter unchanged.
5. Manual `monetn-pceb-002` while counter is 1: next generated is `003`, counter 3.
6. Restricted user: submitted `id` ignored and code generated, also when the submitted code already exists.
7. PUT/PATCH with a different `id` returns 400, no new row, old task unchanged. PUT with the same `id` returns 200. Regression test for the copy bug.
8. Counter at 999 returns 400 and creates nothing. A combination over 30 characters returns 400.
9. Invalid payload (e.g. bad merit) leaves the counter unchanged.
10. IntegrityError retry: patch the exists check to return False once for a taken code, confirm the retry yields the next number.
11. Concurrency: `TransactionTestCase`, `skipUnless(connection.vendor == "postgresql")`, two threads, distinct codes. SQLite relies on test 10.
12. System check: uppercase, over 10 chars, invalid chars, leading `-` give E005. `monetn` gives nothing. Empty gives W002 only.
12b. With `SITEID` empty, a generated code is `pceb-001`.
13. A 30 character manual code saves, and an Observation on that task works.
14. Vitest only if payload logic moves into a helper (e.g. `buildTaskPayload` omitting `id` when empty or restricted), otherwise skip.

## Risks

- Sites that add `SITEID` later get mixed formats (`pceb-001` and `monetn-pceb-001`). Old codes stay valid.
- PK migration on production PostgreSQL drops and recreates FK constraints and locks tables. Rehearse on a dump.
- The 999 limit counts deleted tasks too (numbers are never reused). Reset via `task_counter` in the admin.
- Hub mode: the site prefix only gives cross-site uniqueness if each `SITEID` is unique. Manual codes are not namespaced.
- API change: scripts that rename tasks via PUT/PATCH now get 400 instead of a silent copy. Inferred to be unlikely, needs a CHANGELOG entry.

## Decisions (Tim, 2026-12-19)

- Site is part of the code: `<site>-<project>-NNN` when `SITEID` is set.
- The setting is called `SITEID` (not `SITE_ID`, which is Django's sites framework setting), matching the FITS `SITEID` and pyobs-archive. API field in `/api/site/` is `site_id`.
- At most 999 generated tasks per project: generation returns 400 at the limit.
- `SITEID` is optional. Set: `<site>-<project>-NNN` and an Error check on an invalid value (`api.E005`). Unset: `<project>-NNN` and a Warning (`api.W002`). This replaces the earlier decision of a required setting with an Error.
- `Project.task_counter` stays editable in the admin, so a superuser can reset it (drop `editable=False`).
- A changed code on update returns 400.

## Open questions

- The portal does not verify that `SITEID` equals the FITS `SITEID` of the site. The value must be lowercase to match what the codes use.
