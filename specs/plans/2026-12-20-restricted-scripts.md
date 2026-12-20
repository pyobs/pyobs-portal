# Restricted users: list of allowed scripts

Status: implemented, unreleased (open questions decided 2026-12-20)
Repos: pyobs-portal
Issue: extends [pyobs/pyobs-portal#198](https://github.com/pyobs/pyobs-portal/issues/198) (no own issue yet)
Date: 2026-12-20
Baseline: pyobs-portal `develop`, restricted users (#198) implemented, unreleased

Draft written by an Opus subagent from decisions agreed with Tim and a read-only pass over pyobs-portal and pyobs-core. "Verified" means read in the code, not run.

## Goal

With `RESTRICTIONS_ENABLED`, restricted users may only use script classes from one global list, `RESTRICTED_SCRIPTS`. This includes every script nested inside another script (`SequentialRunner.scripts`, `ConditionalRunner.true`, ...). The editor only offers allowed scripts.

## Decisions (agreed)

1. `RESTRICTED_SCRIPTS`: JSON list of fully qualified script class names, one list for all restricted users. Settable in `local_settings` (list or JSON string) or via env var, same as `RESTRICTED_CONSTRAINTS`.
2. Default `None` means no script restriction, so existing installs are unchanged. `[]` means no script is allowed.
3. Matching is on exact class names after alias resolution (`$aliases`, short re-exported path to canonical `module.ClassName`). A subclass of an allowed class is not allowed implicitly. Glob patterns are out of scope.
4. Checked in `check_task()` / `TaskSerializer._check_restrictions()`, on every save, like constraints and merits: the script from the saved attrs, else the stored script of the task. Deactivating (`PATCH {"active": false}` alone) stays always allowed. (Decided 2026-12-20.)
5. Nested scripts must be allowed too, checked recursively.
6. `GET /api/schema/scripts/` returns a filtered tree for restricted users.
7. Like the other rules: checked on save only, not for stored tasks.

## Verified facts

- `Task.script` is a plain `models.JSONField()` (`api/models.py:96`). The serializer does not validate it at all today, so `check_script` must cope with anything (non-dict, no `class`, unknown class).
- pyobs-core resolves classes with `get_class_from_string()` (`pyobs/object.py:146`), which imports any dotted path. `PolymorphicBaseModel.retrieve_class_on_deserialization` uses it for every node with a `class` key. A node without `class` silently becomes the base `Script` (see `schema.py` `_check_no_classless_nodes` docstring).
- Nested script fields in pyobs-core today (all typed with the base `Script`):
  - `control/sequential.py`: `SequentialRunner.scripts: list[Script]`
  - `control/parallel.py`: `ParallelRunner.scripts: list[Script]`
  - `control/conditional.py`: `ConditionalRunner.true: Script`, `.false: Script | None`
  - `control/cases.py`: `CasesRunner.cases: dict[str | int | float, Script]`
  - pyobs-iagvt has none.
- Other polymorphic fields in scripts are providers (`ExposureTimeProvider`, `SkyFlatsBasePointing`, `SkyflatPriorities`, `Archive`, see `schema.py` `_PROVIDER_SCAN_PACKAGES`). Their stored nodes also carry a `class` key, but they are not scripts. Some are reached through plain nested models (`Configuration` -> `InstrumentConfig`).
- `schema.py` already has an annotation-driven walker for exactly this shape: `_check_fields_for_classless_nodes()` / `_check_no_classless_nodes()`, using `_polymorphic_field_base()`, `_nested_model_for()`, `_container_kind()`, `_unwrap_container()`.
- `script_tree()` is cached for 5 s (`_SCRIPT_TREE_CACHE_TTL`), via LocMemCache, which pickles, so every caller gets its own copy and may mutate it.
- `$polymorphic[pyobs.robotic.scripts.script.Script].candidates` is built from the tree's leaves (`_polymorphic_registry`), each `{class, path, title}`. The script builder takes nested-field candidates from `$polymorphic` (schemaform.js), the top-level picker from the tree.
- The restrictions notice is built in `taskeditor.js` (around line 736-794) into `#restrictions-notice` of `task_detail.html`; `restrictions.js` holds pure helpers.
- `views.py`: only `merit_plot` applies restrictions today. `validate_script` and `estimate_duration` do not.
- System check ids in use: `api.E001`-`E003`, `E005`, `W001`, `W002`.

## Design

### How nested scripts are found (decision: annotation walk, not key scan)

Walk the stored script like `_check_fields_for_classless_nodes()`: for the current class, iterate `model_fields`; a field whose `_polymorphic_field_base()` base is `Script` or a subclass holds nested scripts (unwrap single/optional/array/map), a plain nested model is recursed into, everything else is ignored.

Why not scan every `"class"` key: provider nodes (`exposure_time`, `pointing`, `priorities`, `archive`) also have `class` keys, so a blind scan would reject every task with a provider unless providers were added to the list. It would also treat free-form dicts as scripts. The annotation walk visits exactly the nodes pyobs-core will deserialize as scripts. Provider classes are not recursed into (none has a script field today; a test guards that, see below).

### Resolving class names without importing user input

`check_script` never calls `get_class_from_string()` on a submitted string. Instead, a process-wide map built once from the trusted setting:

```python
@functools.cache
def allowed_scripts() -> dict[str, type[Script]] | None:
    """{accepted name: class} for RESTRICTED_SCRIPTS, or None if unrestricted."""
```

- For each entry: resolve with `get_class_from_string`, normalize via `script_tree()["$aliases"]` first (so the setting may use a short path), skip entries that do not resolve to a concrete `Script` subclass (system check reports them).
- Accepted names per class: its canonical `_fqcn(cls)` plus every `$aliases` key that maps to it.
- A submitted `class` is allowed iff it is a key of this map. The walker then uses the mapped class for its field annotations.

This is fail-closed: an unknown string, or a valid but unusual import path that is neither canonical nor in `$aliases` (e.g. `pyobs.robotic.scripts.imaging.transitimaging.ImagingScript`, which works because that module imports `ImagingScript`), is rejected. The editor always writes canonical names, so this only hits hand-written YAML. Tests must call `allowed_scripts.cache_clear()` around `override_settings` (or the function keys the cache on the settings value).

### Errors

`check_script(script) -> list[str]`, messages with a path, e.g.:

- `script: no script class selected.`
- `script.scripts[1]: pyobs.robotic.scripts.utils.callmodule.CallModuleScript is not allowed for your account.`
- `script.cases["a"].true: ...`

`check_task()` gets a new keyword `script: dict | None = None` (None = not checked) and returns them under `"script"`. For `validate_script` the same walk yields `{loc, msg}` entries (loc relative to the script root) so the builder marks the field.

### Tree filter

`filter_script_tree(tree) -> tree` in `restrictions.py`, applied in `schema_scripts` after `script_tree()` (cache stays unfiltered and shared, filtering is per request and cheap):

- keep leaves `{class, schema}` whose `class` is in `allowed_scripts()`, drop the rest, prune empty folders recursively;
- `$polymorphic`: filter `candidates` of every base that is `Script` or a subclass (resolve base via `get_class_from_string`, trusted since it comes from the tree); leave provider bases untouched;
- keep `$aliases` unchanged (harmless; lets the builder recognize a stored short path and then show it as not offered).

Nested field with no allowed candidate: today every nested field is typed `Script`, whose candidates are exactly the filtered leaves, so they are empty only when the whole list is empty. A future field typed as a `Script` subclass could end up with zero candidates; then a required field (like `ConditionalRunner.true`) cannot be filled and the script cannot be saved. The system check warns about that (see below) instead of hiding the outer script.

A stored task whose script contains a disallowed class: the builder does not find the class in the tree and falls back to the source view (existing unmappable-script path, scriptbuilder.js). Saving with a changed script is then rejected by the backend. To verify by hand during implementation.

## File-by-file changes

1. `pyobs_portal/settings.py`: `RESTRICTED_SCRIPTS = None` next to the other restriction settings; after `local_settings`: if `None`, read env `RESTRICTED_SCRIPTS` (JSON) if set; if `str`, `json.loads`. No fallback to another setting (None stays None). Update the comment block above.
2. `pyobs_portal/api/restrictions.py`:
   - `allowed_scripts()` (cached map, see above), `check_script(script)`, internal walker `_script_errors(cls, data, path)`, `filter_script_tree(tree)`;
   - `check_task(..., script=NOT_CHECKED)` adds `"script"` errors (a sentinel, since `None` is a script that is not an object);
   - `frontend_config()` adds `"allowed_scripts": sorted canonical names` or `None`;
   - module docstring: add the script rule.
   - Reuse `_polymorphic_field_base`, `_nested_model_for`, `_container_kind`, `_unwrap_container`, `_fqcn` from `schema.py` (already imports `_subclasses` from there).
3. `pyobs_portal/api/serializers.py`, `_check_restrictions`: pass `script=attrs["script"]` if `"script" in attrs`, else the stored `task.script` (create always has it, the field is required). Deactivate shortcut stays first.
4. `pyobs_portal/api/views.py`:
   - `schema_scripts`: `tree = schema.script_tree()`; `if restrictions.is_restricted(request.user): tree = restrictions.filter_script_tree(tree)`.
   - `validate_script`: for restricted users, if the schema check passes, append the script-rule errors (`valid: False`, `errors: [{loc, msg}]`). Run the rule check before `Script.model_validate` as well, so a disallowed class is reported even if it would also fail validation.
   - `estimate_duration`, `merit_plot`: no change (read-only computation, no rule needed; `merit_plot` stays constraints/merits only).
5. `pyobs_portal/api/checks.py`: new `check_restricted_scripts`, only with `RESTRICTIONS_ENABLED`; all but W006 only if `RESTRICTED_SCRIPTS is not None`:
   - `api.E006` Error: not a list of strings;
   - `api.W003` Warning: entry does not resolve, or is not a concrete `Script` subclass;
   - `api.W004` Warning: `[]`, so restricted users cannot save any task;
   - `api.W006` Warning: `RESTRICTIONS_ENABLED` and `RESTRICTED_SCRIPTS is None`, so restricted users can use any script (`CallModuleScript`, expression runners). Decided 2026-12-20.
   - `api.W005` Warning: an allowed script has a required nested-script field (typed as a `Script` subclass) with no allowed candidate.
6. `pyobs_portal/frontend/static/frontend/js/restrictions.js`: pure helper `scriptsNotice(allowed)` returning the notice line (short class names, or "No scripts are allowed for your account." for `[]`, `null` for no restriction). Export on `window`.
7. `pyobs_portal/frontend/static/frontend/js/taskeditor.js`: push that line into `notices` (around line 759). `task_detail.html` needs no change (notice element exists).
8. `docs/source/configuration.rst`: setting entry after `RESTRICTED_MAX_PRIORITY`; in "Restricted users" a bullet: only classes in `RESTRICTED_SCRIPTS`, nested scripts included, exact class (no subclasses), default unrestricted, `[]` blocks all. Mention the alias rule and that stored tasks are not rechecked.
9. `CHANGELOG.md`: "Added" entry under Unreleased.
10. `specs/index.md`: entry (done with this plan).

## Tests

`pyobs_portal/api/test_restrictions.py`, new classes (use `override_settings` + `allowed_scripts.cache_clear()` in `setUp`/`tearDown`):

`ScriptCheckTests` (SimpleTestCase, calls `check_script` directly):
- `None` setting: any script passes, including unknown class.
- `[]`: every script fails, also `{}`.
- allowed top-level class passes; other class fails with its name in the message.
- subclass of an allowed class fails (e.g. allow `ImagingScript`, submit `TransitImagingScript`).
- short alias path (`pyobs.robotic.scripts.imaging.ImagingScript`) passes when the canonical name is allowed; setting given as alias also works.
- unusual import path (`...transitimaging.ImagingScript`) fails.
- missing `class`, non-dict script, unknown class: fail, no import attempted (patch `get_class_from_string` to assert).
- nested: `SequentialRunner` allowed with allowed children passes; one disallowed child at index 1 fails with `scripts[1]` in the message; disallowed `SequentialRunner` with allowed children fails.
- nested via `ConditionalRunner.true` / `.false=None`, `CasesRunner.cases` map, and two levels deep.
- nested child stored under an alias path passes.
- nested child without `class` fails.
- provider node (`ImagingScript` with an `exposure_time` provider `class`) is not checked against the list.
- guard: no class in `_PROVIDER_SCAN_PACKAGES` has a field with a `Script` base (so skipping providers is safe).

`RestrictedApiTests` additions (API level):
- create with disallowed script -> 400 with `script` key; with allowed -> 201.
- PUT with disallowed script -> 400.
- PATCH without `script` on a task with a disallowed stored script (priority change, `active=true`) -> 400 with `script` key; with an allowed stored script -> passes.
- PATCH `{"active": false}` on such a task -> passes.
- unrestricted user / superuser saves a disallowed script -> passes.
- `None` vs `[]` at API level.
- `/api/site/`: `allowed_scripts` list for restricted, `None` when unset, block absent for unrestricted.
- `/api/schema/scripts/`: restricted user sees only allowed leaves, empty folders pruned, `$polymorphic` Script candidates filtered, provider candidates unchanged, `$aliases` present; unrestricted user gets the full tree; two consecutive calls by restricted and unrestricted users within the 5 s cache window both correct (cache not polluted).
- `/api/validate_script/` returns `valid: False` with `loc` for a nested disallowed class for restricted users, `valid: True` for unrestricted.

`SystemCheckTests` additions: E006 (not a list), W003 (unknown entry, abstract/base `Script`, non-script class), W004 (`[]`), W006 (enabled and `None`); nothing when restrictions are disabled, and no W003 to W005 for `None`.

`SettingsFallbackTests` addition: env var JSON parsed; `None` stays `None`; JSON string from local_settings parsed.

Frontend (`frontend-tests/js/`): `scriptsNotice()` for list, `[]`, `null`.

## Risks / open questions

1. **Decided 2026-12-20:** the stored script is checked on every save except deactivation (see decision 4).
2. **Decided 2026-12-20:** `None` stays the default, W006 warns when restrictions are on and no list is set.
3. **`[]` blocks all task saves for restricted users** (every task has a script). Intended per decision 2, flagged by W004.
4. `allowed_scripts()` calls `script_tree()` once per process for `$aliases` (full scan). Fine with `functools.cache`; first restricted save after start pays it.
5. Exact-name matching only. Glob patterns (e.g. `pyobs_iagvt.scripts.*`) are out of scope; easy to add later in `allowed_scripts()`.
6. Restricted users editing the script through the source view: fine, the backend check is authoritative and `validate_script` reports it live.
