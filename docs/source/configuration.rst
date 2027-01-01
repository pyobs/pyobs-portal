Configuration
#############

All settings are controlled by environment variables. Copy ``pyobs_portal/local_settings.example.py``
to ``pyobs_portal/local_settings.py`` for local overrides, or set the following in your environment
/ ``.env``.

``SECRET_KEY`` (default: ``foo``)
    Django secret key — **change in production**.

``DEBUG`` (default: ``1``)
    Set to ``0`` in production.

``DJANGO_ALLOWED_HOSTS`` (default: ``localhost,127.0.0.1``)
    Comma-separated list of allowed hosts.

``CSRF_TRUSTED_ORIGINS`` (default: ``http://localhost``)
    Comma-separated list of trusted origins.

``URL_PREFIX`` (default: empty)
    Serve the portal below a sub-path, e.g. ``portal`` for ``https://host/portal/``. The reverse
    proxy must strip the prefix before forwarding (nginx: ``location /portal/ { proxy_pass
    http://localhost:8097/; }``, with the trailing slash). Also use the prefixed URLs in
    ``KEYCLOAK_REDIRECT_URI`` and ``KEYCLOAK_POST_LOGOUT_REDIRECT_URI``. Leave empty when the
    portal has its own (sub)domain.

``CORS_ALLOWED_ORIGINS`` (default: empty)
    Comma-separated list of origins allowed to make cross-origin requests to the API.

``SECURE_CROSS_ORIGIN_OPENER_POLICY`` (default: ``same-origin``)
    Set to ``none`` to disable the ``Cross-Origin-Opener-Policy`` header (needed for HTTP-only
    deployments, since browsers warn/ignore it off HTTPS).

``SQL_ENGINE`` (default: ``django.db.backends.sqlite3``)
    Database backend.

``SQL_DATABASE``, ``SQL_USER``, ``SQL_PASSWORD``, ``SQL_HOST``, ``SQL_PORT``
    Database connection (defaults: ``db.sqlite3`` / ``user`` / ``password`` / ``localhost`` /
    ``5432``).

``CELERY_BROKER_URL`` (default: ``amqp://``), ``CELERY_RESULT_BACKEND`` (default: ``rpc://``)
    Celery broker/result-backend URLs.

``STATIC_ROOT`` (default: ``static/``)
    Directory for collected static files.

``ENABLE_FRONTEND`` (default: ``0``)
    Set to ``1`` to enable the web frontend (see :doc:`frontend`); the REST API is always on
    regardless of this setting.

``SITE_LATITUDE``, ``SITE_LONGITUDE``, ``SITE_ELEVATION`` (no default — set these)
    Observatory location in decimal degrees / metres.

``SITEID`` (default: empty)
    Site identifier, same value as the FITS ``SITEID``: 1 to 10 lowercase letters, digits or ``-``,
    not starting or ending with ``-``. Prefix of generated task codes, see :ref:`task-codes`. Not
    ``SITE_ID``, which is Django's sites framework setting. Unset: codes have no site prefix and
    ``manage.py check`` shows warning ``api.W002``.

``DEFAULT_CONSTRAINTS``, ``DEFAULT_MERITS`` (default: ``[]``)
    JSON array of constraint/merit objects pre-filled on new tasks in the frontend.

``RESTRICTIONS_ENABLED`` (default: ``0``)
    Set to ``1`` to restrict users, see `Restricted users`_ below.

``RESTRICTED_CONSTRAINTS`` (default: ``DEFAULT_CONSTRAINTS``)
    JSON array of global constraints, same format as ``DEFAULT_CONSTRAINTS``. Restricted users
    cannot remove or loosen them.

``RESERVATIONS_ENABLED`` (default: ``0``)
    ``1`` turns on reservations of the telescope, with a page and a sidebar link.

``RESERVATION_WARMUP_MINUTES`` (default: ``45``)
    Minutes kept free before a reservation for which the cameras will be unplugged, to warm them up.

``RESTRICTED_MAX_PRIORITY`` (default: ``1.0``)
    Highest task priority a restricted user may set.

``RESTRICTED_SCRIPTS`` (default: unset)
    JSON array of the script classes restricted users may use, e.g.
    ``["pyobs.robotic.scripts.imaging.ImagingScript", "pyobs.robotic.scripts.control.SequentialRunner"]``.
    Unset means no restriction on scripts, ``[]`` allows none (restricted users then cannot save
    any task). See `Restricted users`_ below.

``KEYCLOAK_UNRESTRICTED_GROUP`` (default: empty)
    Full path of a Keycloak group, e.g. ``/pyobs-portal-unrestricted``. Its members are synced
    into the Django group ``unrestricted`` on every login. Empty leaves that group to the Django
    admin.

``KEYCLOAK_SERVER_URL`` (default: empty)
    Keycloak login, unset disables it. Once configured it replaces local passwords (see
    ``PASSWORD_LOGIN``), API tokens keep working. The client role ``portal-admin`` makes a user a
    portal admin, ``django-admin`` also opens ``/admin/``. ``portal-reservations`` allows managing
    reservations: it is synced into the Django group ``reservations`` on every login, so for
    Keycloak users, changes to that group in the Django admin don't last.

    The first login is linked to an existing local account with the same email address, otherwise the
    same username. Staff, superusers and accounts without a password are never linked by username,
    such a login is refused. To link one on purpose, set its email address to the one in Keycloak.

``KEYCLOAK_REALM`` (default: ``pyobs``)
    Keycloak realm.

``KEYCLOAK_CLIENT_ID`` / ``KEYCLOAK_CLIENT_SECRET`` (default: ``portal`` / empty)
    This service's Keycloak client credentials.

``KEYCLOAK_REDIRECT_URI``, ``KEYCLOAK_POST_LOGOUT_REDIRECT_URI`` (default: empty)
    Must match the redirect/post-logout-redirect URIs registered for this client in Keycloak.

``KEYCLOAK_IDP_HINT`` / ``KEYCLOAK_IDP_LABEL`` (default: empty)
    Optional one-click IdP login: hint passed to Keycloak as ``kc_idp_hint`` (skips its
    login/IdP-selection page) and the label for the login page's IdP button, e.g. ``gwdg`` /
    ``GWDG``.

``PASSWORD_LOGIN`` (default: empty)
    Whether local passwords are accepted. Empty: only while Keycloak is not configured. ``1`` or
    ``0`` decides it either way. If Keycloak is down, ``manage.py emergency_link --username <name>``
    on the server prints a login link that works once.

``ADMIN_USERNAME`` / ``ADMIN_PASSWORD_HASH`` (default: empty)
    Settings-configured superuser, synced after every ``migrate``; leave unset to use
    ``createsuperuser`` instead. Generate the hash with::

        uv run python -c "from django.contrib.auth.hashers import make_password; print(make_password('yourpassword'))"

``ARCHIVE_URL`` (default: empty)
    Base URL of a `pyobs-archive <https://github.com/pyobs/pyobs-archive>`_ instance; unset
    disables ``archive_url`` links entirely. See :doc:`architecture`.

``ARCHIVE_TOKEN`` (default: empty)
    Service token for the archive's ``frames_view`` API; unset makes the on-demand
    frame-count/reduction check always report ``"unavailable"`` (links still work).

``FIREBASE_CREDENTIALS_FILE`` (default: empty)
    Path of the key file of a Firebase service account, for push messages to the app about finished, failed and aborted
    observations. Empty switches them off. The account only needs to be allowed to send messages
    (``cloudmessaging.messages.create``). Set it for the web server and the Celery worker; only the worker reads the file,
    so mount it there. The messages pass through Google and have the name of the task, the state, the site and the
    number of the observation.

``WEBADMIN_URL`` / ``WEBADMIN_TOKEN`` (default: empty)
    Base URL and service token for a `pyobs-web-admin
    <https://github.com/pyobs/pyobs-web-admin>`_ instance, queried at ``{WEBADMIN_URL}/api/modules/classes/``
    to back the script builder's module-name dropdowns (see :doc:`architecture`). Unset leaves
    those fields as plain text input.


.. _task-codes:

Task codes
----------

A task's code is its primary key (at most 30 characters). When a task is created with an empty code,
the portal generates ``<SITEID>-<project>-NNN``, e.g. ``monetn-pceb-001`` (lowercase; without
``SITEID``: ``pceb-001``). The number comes from ``Project.task_counter``: it only grows, so numbers
are not reused after a task is deleted, and numbers already taken by manually chosen codes are
skipped. At most 999 codes are generated per project, after that creating a task without a code
returns 400. A superuser can reset ``task_counter`` in the Django admin.

Unrestricted users and superusers can still choose any code. Restricted users always get a generated
code, a submitted one is ignored. The code of an existing task cannot be changed (PUT/PATCH with a
different ``id`` returns 400).


Restricted users
****************

With ``RESTRICTIONS_ENABLED=1``, every user is restricted except superusers (Keycloak client role
``portal-admin``) and members of the Django group ``unrestricted``. When a restricted user saves a
task (create, ``PUT``, ``PATCH``):

- every constraint in ``RESTRICTED_CONSTRAINTS`` must be present with a value at least as strict
  (e.g. ``max_airmass`` lower or equal, ``min_distance`` higher or equal, a ``TimeConstraint``
  window inside the global one). Which direction is stricter is declared per field in pyobs-core.
  Extra constraints of any type are always allowed, since constraints are ANDed;
- every merit must have ``max_value()`` at most 1, since merits are multiplied: ``ConstantMerit.merit``
  at most 1, ``RandomMerit`` only with ``std=0``, the other merits (which only return 0 or 1) are
  free;
- a target is required;
- the priority must be at most ``RESTRICTED_MAX_PRIORITY``;
- if ``RESTRICTED_SCRIPTS`` is set, the script and every script nested in it (``SequentialRunner``,
  ``ParallelRunner``, ``ConditionalRunner``, ``CasesRunner``) must be in that list. Classes are
  matched exactly, a subclass of an allowed class is not allowed. A class may be given with its
  canonical name or the short path it is re-exported under (e.g.
  ``pyobs.robotic.scripts.imaging.ImagingScript``); any other spelling in a task is rejected. The
  script is checked on every save except deactivating, so a restricted user also cannot edit or
  reactivate a task that holds a disallowed script. The script builder only offers allowed scripts.
  Without the list, restricted users can use every script, including ``CallModuleScript`` and the
  runners that evaluate Python expressions; system check ``api.W006`` warns about that.

Violations are rejected with 400. Deactivating a task (``PATCH {"active": false}``) is always
allowed. The task editor shows the limits up front: global constraints are added and locked,
inputs are bounded and the target is required.

Intended behaviour:

- the rules are checked only when a task is saved, not for tasks stored earlier;
- they apply to whoever saves, so an unrestricted user may loosen a restricted user's task;
- restriction is per user, not per project.

Keycloak setup: create a top-level group (e.g. ``/pyobs-portal-unrestricted``), add trusted users
to it (they must also stay in the group of ``KEYCLOAK_REQUIRED_GROUP``) and set
``KEYCLOAK_UNRESTRICTED_GROUP`` to its path. The match is exact, so a subgroup path does not
count. Changes take effect at the user's next login.

A global ``TimeConstraint`` needs explicit ``start`` and ``end``. Once its ``end`` has passed, no
task of a restricted user can be scheduled until the setting is updated (``manage.py check``
warns). Only constraint classes with fields marked as stricter in pyobs-core can be globals
(``manage.py check`` reports others); ``TimeOfDayConstraint`` for example can only be an extra
constraint. Merit classes from extension packages need to implement ``max_value()``, otherwise
they are rejected for restricted users.

Local and PostgreSQL settings
*****************************

With ``SQL_ENGINE=django.db.backends.postgresql``, ``POSTGRES_DB``,
``POSTGRES_USER`` and ``POSTGRES_PASSWORD`` are fallbacks for ``SQL_DATABASE``,
``SQL_USER`` and ``SQL_PASSWORD`` respectively. Explicit SQL variables win, even
when empty. SQLite ignores PostgreSQL aliases. ``SQL_HOST``/``SQL_PORT`` are unchanged.
``DATABASE=postgres`` controls the Docker entrypoint readiness check, not Django's engine.

``CELERY_TASK_ALWAYS_EAGER=1`` executes dispatched tasks inline;
``CELERY_TASK_EAGER_PROPAGATES=1`` surfaces their exceptions. Both default to 0.
A periodic scheduler is still required. See :doc:`development` for a complete recipe.
