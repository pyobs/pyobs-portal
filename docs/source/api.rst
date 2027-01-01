REST API Reference
###################

Mounted under ``/api/``. Authentication is via token (``Authorization: Token <token>``), Django
session cookie, or a Keycloak Bearer token (if configured, see :doc:`configuration`). Obtain a
static token at ``/api-token-auth/`` (only while password logins are on), or let an admin create one
in ``/admin/``.

Core resources
**************

``GET``/``POST`` ``/api/users/``, ``GET``/``PATCH`` ``/api/users/<id>/``
    List/create/retrieve/update users. Admin only.

``GET``/``POST`` ``/api/projects/``, ``GET``/``PATCH`` ``/api/projects/<code>/``
    List projects (resolved per user: public + memberships) / create (admin only); projects carry
    a ``public`` flag. Time allocation (issue #251): ``allocation_hours`` is the maximum observing
    time in hours (``null`` = unlimited, writable by admins), ``used_hours`` the slot time
    (``end - start``) of completed, aborted, failed and running observations (running ones up to now,
    at most up to their ETA), ``exhausted`` whether the allocation is used up. Deleting a task deletes its observations and
    gives their time back.

``GET``/``POST`` ``/api/projects/<code>/tasks/``
    List/create tasks for an accessible project.

``GET`` ``/api/tasks/``, ``GET``/``PUT``/``PATCH`` ``/api/tasks/<code>/``
    List tasks (filtered to accessible projects: public + memberships) / retrieve / update
    (``PATCH`` for partial updates). Only active tasks unless ``?all=true``. ``?schedulable=true``
    is the scheduler's request: active tasks only, without tasks of exhausted projects.

``GET``/``POST`` ``/api/observations/``, ``GET``/``PATCH`` ``/api/observations/<id>/``
    List (filtered to accessible projects; includes ``archive_url`` when ``ARCHIVE_URL`` is set) /
    create / retrieve / update observations. ``priority`` is the scheduler's ranking value for the slot at
    planning time (merit times task priority times project priority), or ``null`` if the scheduler did not set
    one; pyobs-core writes it into the FITS header of the frames of the run. ``failure_reason`` is a short text
    (at most 100 characters) why an observation has failed or was aborted, or ``null``; it is removed if the state
    changes to another one. Everyone who may see the observation can read it. Creating and updating needs
    membership in the task's project (or superuser), a public project only grants reading.

``GET`` ``/api/observations/<id>/frames/``
    On-demand frame count / reduction status from pyobs-archive: ``{"archive_url", "count",
    "reduced"}``, or ``{"archive_url", "status": "unavailable"}`` if ``ARCHIVE_TOKEN`` isn't set.
    See :doc:`architecture`.

``GET`` ``/api/tasks/<code>/observations/``
    Observations for a single task.

``POST`` ``/api/cancel_observations/``
    Cancel one or more pending observations of the user's own projects (all for superusers).

``GET``/``POST`` ``/api/reservations/``, ``GET``/``PUT``/``PATCH``/``DELETE`` ``/api/reservations/<id>/``
    Times in which the telescope is used without the robot. Readable by every user, writable by
    admins and members of the Django group ``reservations`` (see :doc:`configuration`). Lists
    current and future ones, all with ``?all=true``. Fields: ``start``, ``end``, ``reason``
    and ``cameras_unplugged`` (default ``true``). ``created_by`` (read-only) is the name of the user who made it,
    ``null`` if the account is gone. ``blocked_start`` and
    ``blocked_end`` (read-only) are the time the robot has to keep free: if the cameras will be
    unplugged, it starts ``RESERVATION_WARMUP_MINUTES`` earlier. Reservations must not overlap each
    other. Without ``RESERVATIONS_ENABLED`` the list is empty and nothing can be written.

Introspection and helpers
****************************

``GET`` ``/api/me/``
    Current user info, including ``can_manage_reservations`` and ``restricted`` (see :doc:`configuration`).

``GET``, ``PATCH`` ``/api/notifications/``
    What the user is told about by push messages in the app: ``events`` (``started``, ``completed``, ``failed``,
    ``aborted``) and ``projects``, the user's own ones with ``muted``. ``available`` is false if the portal has no
    ``FIREBASE_CREDENTIALS_FILE``. To change it, send the ``events`` to change, and as ``muted`` the list of the codes of
    all muted projects.

``POST`` ``/api/push_devices/``, ``/api/push_devices/remove/``
    Register a device of the user (``token`` from Firebase, ``site`` and optionally ``site_name``, which come back in the
    messages) or remove it (``token``). A token that another user registered before moves to this one.

``GET`` ``/api/status/``
    What the telescope is doing, for every user. ``telescope`` has a ``state`` (``observing``, ``reserved`` or ``idle``),
    ``until`` (not if idle) and, while observing, the ``task`` (``id`` and ``name``), which is ``null`` if the user may not
    see its project. ``until`` is an estimate while observing: an observation counts for up to 30 minutes longer. ``roofs`` lists the roof modules with ``name``, ``state`` (``open``, ``closed``, ``moving``, ``error``
    or ``unknown``) and ``updated``, when the module published it. It is empty without a roof or without ``WEBADMIN_URL``,
    and ``null`` if pyobs-web-admin does not answer and it is not known whether there is a roof.

``GET`` ``/api/last_task_update/``, ``GET`` ``/api/last_observation_update/``
    Timestamp of the last change, for the frontend's polling.

``GET`` ``/api/schema/constraints/``, ``/api/schema/merits/``, ``/api/schema/targets/``, ``/api/schema/pickers/``
    JSON Schema (``model_json_schema()``) for all pyobs-core (+ extension package, see
    :doc:`architecture`) Constraint/Merit/Target/picker subclasses, so the frontend can render
    typed editors without hard-coding fields.

``GET`` ``/api/schema/scripts/``
    Script class tree with schemas (the script builder's type picker).

``GET`` ``/api/schema/modules/``
    Module-interface metadata backing the script builder's module-name dropdowns (see
    :doc:`architecture`).

``POST`` ``/api/validate_script/``
    Validate a script dict against pyobs-core.

``POST`` ``/api/estimate_duration/``
    Estimate a script's duration in seconds.

``GET`` ``/api/site/``
    Observatory location (``SITE_LATITUDE``/``SITE_LONGITUDE``/``SITE_ELEVATION``), ``site_id``
    (``SITEID``, empty if unset), default
    constraints/merits and ``restrictions``: ``null`` for unrestricted users, otherwise
    ``{"global_constraints", "allowed_scripts", "max_merit", "max_priority"}`` (``allowed_scripts``
    is ``null`` if scripts are not restricted).

``GET`` ``/api/observability/``
    Target-observability check against site/constraints.

``GET`` ``/api/merit_plot/``
    Merit-function plot data for the task editor's duration/merit visualization.

Cancel one observation
**********************

``POST /api/observations/<id>/cancel/`` cancels an accessible pending observation
and returns its serialized representation. Authentication and the existing project
access rules apply; missing/inaccessible IDs return 404, and observations of a public
project the user is not a member of return 403. Session requests require
CSRF. An already-canceled observation returns 200 without changing its timestamp;
other states return 409 with the current state. GET is not supported. The legacy
bulk cancellation endpoint remains compatible with existing schedulers.

Errors for restricted users
***************************

For restricted users (see :doc:`configuration`), task writes that break the rules return 400 with
messages per field, e.g.
``{"constraints": ["AirmassConstraint.max_airmass=2.5 is looser than the global limit (must be <= 2)."],
"target": ["A target is required for your account."]}``. Disallowed scripts are reported under
``script``. ``/api/merit_plot/`` checks constraints and merits the same way, and
``/api/validate_script/`` reports disallowed scripts with their ``loc``. ``/api/schema/merits/`` and
``/api/schema/scripts/`` only list allowed types.

Task/project priorities accept finite numbers from 0 through 9999, inclusive.
Invalid values return field-specific 400 errors. Computed observation priorities
are not limited to this range.
