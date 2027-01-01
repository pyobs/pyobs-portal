import importlib
import inspect
import os
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta
from typing import Annotated
from unittest.mock import Mock, patch

import requests
from astropy.time import Time
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from pydantic import BaseModel
from rest_framework.test import APIClient

from pyobs.interfaces import IBinning, ICamera, IData, ITelescope, IWindow
from pyobs.object import get_class_from_string
from pyobs.robotic.observation import ObservationState

from . import schema as schema_module
from . import webadmin
from .models import Observation, Project, Target, Task
from .serializers import ObservationSerializer, ProjectSerializer, TargetSerializer
from .signals import cancel_pending_observations
from .tasks import mark_window_expired

try:
    # pyobs-core#864 (InstrumentCapabilities) + #867 (TelescopeCapability.estimate_slew_time_s,
    # the leaf-script consumption estimate_duration()'s output actually depends on) -- both
    # needed for EstimateDurationInstrumentCapabilitiesTests below to observe a real difference,
    # not just avoid an ImportError. A pyobs-core release could in principle land #864 without
    # #867 (separate PRs), so this checks the concrete symptom the test needs, not just the
    # module's existence.
    from pyobs.robotic.instruments import TelescopeCapability

    HAS_INSTRUMENT_CAPABILITIES = hasattr(TelescopeCapability, "estimate_slew_time_s")
except ImportError:
    HAS_INSTRUMENT_CAPABILITIES = False


def _results(data):
    """Unwrap DRF pagination if present."""
    return data["results"] if isinstance(data, dict) and "results" in data else data


class ProjectPublicApiTests(TestCase):
    """Access control for the Project `public` flag (issue #79)."""

    def setUp(self):
        self.admin = User.objects.create_superuser("admin", "admin@example.com", "pw")
        self.alice = User.objects.create_user("alice", "alice@example.com", "pw")
        self.bob = User.objects.create_user("bob", "bob@example.com", "pw")

        self.public_project = Project.objects.create(
            code="PUB", name="Public", public=True
        )
        self.private_project = Project.objects.create(code="PRIV", name="Private")
        self.private_project.users.add(self.alice)

        self.public_task = Task.objects.create(
            code="T1", name="t1", project=self.public_project, duration=60, priority=1.0, script={}
        )
        self.private_task = Task.objects.create(
            code="T2", name="t2", project=self.private_project, duration=60, priority=1.0, script={}
        )

    def login(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_serializer_includes_public(self):
        data = ProjectSerializer(self.public_project).data
        self.assertTrue(data["public"])
        data = ProjectSerializer(self.private_project).data
        self.assertFalse(data["public"])

    def test_project_list_resolves_access(self):
        # Non-member sees public projects only.
        res = self.login(self.bob).get("/api/projects/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual({p["code"] for p in _results(res.data)}, {"PUB"})

        # Member sees private project, plus public ones.
        res = self.login(self.alice).get("/api/projects/")
        self.assertEqual({p["code"] for p in _results(res.data)}, {"PUB", "PRIV"})

        # Superuser sees everything.
        res = self.login(self.admin).get("/api/projects/")
        self.assertEqual({p["code"] for p in _results(res.data)}, {"PUB", "PRIV"})

    def test_anonymous_gets_401(self):
        self.assertEqual(APIClient().get("/api/projects/").status_code, 401)

    def test_project_create_and_update_public_flag(self):
        # Only admins may create/update projects.
        res = self.login(self.bob).post(
            "/api/projects/", {"code": "X", "name": "X", "public": True}, format="json"
        )
        self.assertEqual(res.status_code, 403)

        res = self.login(self.admin).post(
            "/api/projects/",
            {"code": "X", "name": "X", "priority": 1.0, "public": True, "users": []},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        self.assertTrue(Project.objects.get(code="X").public)

        res = self.login(self.admin).patch(
            "/api/projects/X/", {"public": False}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Project.objects.get(code="X").public)

    def test_task_list_resolves_access(self):
        res = self.login(self.bob).get("/api/tasks/")
        self.assertEqual({t["id"] for t in _results(res.data)}, {"T1"})

        res = self.login(self.alice).get("/api/tasks/")
        self.assertEqual({t["id"] for t in _results(res.data)}, {"T1", "T2"})

    def test_task_detail_resolves_access(self):
        self.assertEqual(self.login(self.bob).get("/api/tasks/T1/").status_code, 200)
        self.assertEqual(self.login(self.bob).get("/api/tasks/T2/").status_code, 404)
        self.assertEqual(self.login(self.alice).get("/api/tasks/T2/").status_code, 200)

    def test_task_list_for_project_resolves_access(self):
        res = self.login(self.bob).get("/api/projects/PUB/tasks/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual({t["id"] for t in _results(res.data)}, {"T1"})
        self.assertEqual(self.login(self.bob).get("/api/projects/PRIV/tasks/").status_code, 404)
        self.assertEqual(self.login(self.alice).get("/api/projects/PRIV/tasks/").status_code, 200)

    def test_observations_resolve_access(self):
        now = timezone.now()
        Observation.objects.create(
            task=self.public_task, start=now, end=now, state=ObservationState.PENDING
        )
        Observation.objects.create(
            task=self.private_task, start=now, end=now, state=ObservationState.PENDING
        )

        res = self.login(self.bob).get("/api/observations/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(_results(res.data)), 1)
        self.assertEqual(_results(res.data)[0]["task"], "T1")

        res = self.login(self.alice).get("/api/observations/")
        self.assertEqual({o["task"] for o in _results(res.data)}, {"T1", "T2"})

        # Per-task observation list also respects project access.
        self.assertEqual(
            self.login(self.bob).get("/api/tasks/T1/observations/").status_code, 200
        )
        self.assertEqual(
            self.login(self.bob).get("/api/tasks/T2/observations/").status_code, 404
        )


class ObservationPriorityApiTests(TestCase):
    """Observation.priority is the scheduler's ranking value, stored for pyobs-core (pyobs-core#962)."""

    def setUp(self):
        self.admin = User.objects.create_superuser("admin", "admin@example.com", "pw")
        project = Project.objects.create(code="PUB", name="Public", public=True)
        self.task = Task.objects.create(
            code="T1", name="t1", project=project, duration=60, priority=1.0, script={}
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        now = timezone.now()
        self.payload = {
            "task": "T1",
            "start": now.isoformat(),
            "end": (now + timedelta(minutes=5)).isoformat(),
            "state": "pending",
        }

    def test_post_list_with_priority_stores_and_returns_it(self):
        res = self.client.post(
            "/api/observations/",
            [{**self.payload, "priority": 12.5}, {**self.payload, "priority": 3.0}],
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(
            sorted(Observation.objects.values_list("priority", flat=True)), [3.0, 12.5]
        )

        res = self.client.get("/api/observations/")
        self.assertEqual(sorted(o["priority"] for o in _results(res.data)), [3.0, 12.5])

    def test_post_without_priority_is_null(self):
        res = self.client.post("/api/observations/", [self.payload], format="json")
        self.assertEqual(res.status_code, 201)
        self.assertIsNone(Observation.objects.get().priority)
        self.assertIsNone(_results(self.client.get("/api/observations/").data)[0]["priority"])

    def test_put_with_new_state_keeps_priority(self):
        self.client.post(
            "/api/observations/", [{**self.payload, "priority": 7.0}], format="json"
        )
        observation = Observation.objects.get()

        # pyobs-core updates an observation by PUTting the whole model, priority included
        res = self.client.put(
            f"/api/observations/{observation.id}/",
            {**self.payload, "state": "in_progress", "priority": 7.0},
            format="json",
        )

        self.assertEqual(res.status_code, 200)
        observation.refresh_from_db()
        self.assertEqual(observation.state, "in_progress")
        self.assertEqual(observation.priority, 7.0)

    def test_existing_rows_have_no_priority(self):
        now = timezone.now()
        observation = Observation.objects.create(
            task=self.task, start=now, end=now, state=ObservationState.PENDING
        )
        self.assertIsNone(observation.priority)
        self.assertIsNone(ObservationSerializer(observation).data["priority"])


class TargetSerializerRoundTripTests(SimpleTestCase):
    """Regression tests for the class<->type mapping in TargetSerializer.

    The generic fallback used to derive `type` via lower() and reconstruct the
    class name via .capitalize(), which silently mangled multi-word CamelCase
    class names (e.g. HeliocentricPolarTarget -> "Heliocentricpolar").
    """

    def _round_trip(self, klass, fields):
        payload = {"class": klass, "name": "test", **fields}
        internal = TargetSerializer().to_internal_value(payload)
        instance = Target(name=internal["name"], type=internal["type"], coords=internal["coords"])
        representation = TargetSerializer().to_representation(instance)
        self.assertEqual(representation["class"], klass)
        for key, value in fields.items():
            self.assertEqual(representation[key], value)

    def test_sidereal_round_trip(self):
        self._round_trip(
            "pyobs.robotic.scheduler.targets.SiderealTarget",
            {"ra": 10.0, "dec": 20.0},
        )

    def test_dynamic_round_trip(self):
        payload = {
            "class": "pyobs.robotic.scheduler.targets.DynamicTarget",
            "name": "test",
            "picker": {"class": "pyobs.robotic.scheduler.targets.picker.CsvPicker", "path": "x.csv"},
        }
        internal = TargetSerializer().to_internal_value(payload)
        instance = Target(name=internal["name"], type=internal["type"], coords=internal["coords"])
        representation = TargetSerializer().to_representation(instance)
        self.assertEqual(representation["class"], payload["class"])
        self.assertEqual(representation["picker"], payload["picker"])

    def test_heliocentric_polar_round_trip(self):
        self._round_trip(
            "pyobs.robotic.scheduler.targets.HeliocentricPolarTarget",
            {"mu": 0.5, "psi": 1.2},
        )

    def test_helioprojective_round_trip(self):
        self._round_trip(
            "pyobs.robotic.scheduler.targets.HelioprojectiveTarget",
            {"tx": 100.0, "ty": -50.0},
        )


class UpdateMarkerApiTests(TestCase):
    """last_task_update / last_observation_update derive from the DB (issue #83).

    Markers must reflect every write path — including bulk `QuerySet.update()`,
    which bypasses post_save signals — and be identical across all processes, so
    they are computed from the `updated_at` columns instead of the cache.
    """

    def setUp(self):
        self.user = User.objects.create_user("marker", "marker@example.com", "pw")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _marker(self, endpoint):
        res = self.client.get(endpoint)
        self.assertEqual(res.status_code, 200)
        return res.data

    def _project_and_task(self, code="MKR", member=True):
        project = Project.objects.create(code=code, name=f"Project {code}")
        if member:
            project.users.add(self.user)
        task = Task.objects.create(
            code=f"T-{code}",
            name="t",
            project=project,
            duration=60,
            priority=1.0,
            script={},
        )
        return project, task

    def test_epoch_when_empty(self):
        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"],
            "1970-01-01T00:00:00.000",
        )
        self.assertEqual(
            self._marker("/api/last_observation_update/")["last_observation_update"],
            "1970-01-01T00:00:00.000",
        )

    def test_task_marker_tracks_save(self):
        _, task = self._project_and_task()
        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"],
            Time(task.updated_at).isot,
        )
        task.name = "renamed"
        task.save()
        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"],
            Time(task.updated_at).isot,
        )

    def test_observation_marker_tracks_save(self):
        _, task = self._project_and_task()
        now = timezone.now()
        observation = Observation.objects.create(
            task=task, start=now, end=now, state=ObservationState.PENDING
        )
        self.assertEqual(
            self._marker("/api/last_observation_update/")["last_observation_update"],
            Time(observation.updated_at).isot,
        )

    def test_markers_are_independent(self):
        _, task = self._project_and_task()
        task_marker = self._marker("/api/last_task_update/")["last_task_update"]
        now = timezone.now()
        observation = Observation.objects.create(
            task=task, start=now, end=now, state=ObservationState.PENDING
        )
        # Creating an observation must not move the task marker, and vice versa.
        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"], task_marker
        )
        self.assertEqual(
            self._marker("/api/last_observation_update/")["last_observation_update"],
            Time(observation.updated_at).isot,
        )

    def test_window_expired_bulk_update_stamps_marker(self):
        _, task = self._project_and_task()
        now = timezone.now()
        observation = Observation.objects.create(
            task=task,
            start=now - timedelta(hours=2),
            end=now - timedelta(hours=1),
            state=ObservationState.PENDING,
        )
        before = self._marker("/api/last_observation_update/")["last_observation_update"]

        mark_window_expired()

        observation.refresh_from_db()
        self.assertEqual(observation.state, ObservationState.WINDOW_EXPIRED)
        after = self._marker("/api/last_observation_update/")["last_observation_update"]
        self.assertGreaterEqual(after, before)
        self.assertEqual(after, Time(observation.updated_at).isot)

    def test_mark_window_expired_command_stamps_marker(self):
        # The management command is a second bulk-update path that must also
        # move the marker (mirrors the Celery task).
        _, task = self._project_and_task()
        now = timezone.now()
        observation = Observation.objects.create(
            task=task,
            start=now - timedelta(hours=2),
            end=now - timedelta(hours=1),
            state=ObservationState.PENDING,
        )
        before = self._marker("/api/last_observation_update/")["last_observation_update"]

        call_command("mark_window_expired")

        observation.refresh_from_db()
        self.assertEqual(observation.state, ObservationState.WINDOW_EXPIRED)
        after = self._marker("/api/last_observation_update/")["last_observation_update"]
        self.assertGreaterEqual(after, before)
        self.assertEqual(after, Time(observation.updated_at).isot)

    def test_cancel_bulk_update_stamps_marker(self):
        _, task = self._project_and_task()
        now = timezone.now()
        observation = Observation.objects.create(
            task=task, start=now, end=now + timedelta(hours=1), state=ObservationState.PENDING
        )
        before = self._marker("/api/last_observation_update/")["last_observation_update"]

        res = self.client.get(f"/api/cancel_observations/?after={Time(now - timedelta(minutes=1)).isot}")
        self.assertEqual(res.status_code, 200)

        observation.refresh_from_db()
        self.assertEqual(observation.state, ObservationState.CANCELED)
        after = self._marker("/api/last_observation_update/")["last_observation_update"]
        self.assertGreaterEqual(after, before)
        self.assertEqual(after, Time(observation.updated_at).isot)

    def test_cancel_observations_respects_project_access(self):
        # Non-members must not be able to cancel another project's pending
        # observations, and the marker must not move for them.
        _, task = self._project_and_task(code="OTH", member=False)
        now = timezone.now()
        observation = Observation.objects.create(
            task=task, start=now, end=now + timedelta(hours=1), state=ObservationState.PENDING
        )

        res = self.client.get(f"/api/cancel_observations/?after={Time(now - timedelta(minutes=1)).isot}")
        self.assertEqual(res.status_code, 200)

        observation.refresh_from_db()
        self.assertEqual(observation.state, ObservationState.PENDING)
        self.assertEqual(
            self._marker("/api/last_observation_update/")["last_observation_update"],
            "1970-01-01T00:00:00.000",
        )

    def test_markers_exclude_inaccessible_projects(self):
        # Activity in private projects the user is not a member of must not
        # leak into the update markers.
        _, task = self._project_and_task()
        task_marker = self._marker("/api/last_task_update/")["last_task_update"]
        now = timezone.now()
        observation = Observation.objects.create(
            task=task, start=now, end=now, state=ObservationState.PENDING
        )
        observation_marker = self._marker("/api/last_observation_update/")[
            "last_observation_update"
        ]

        _, hidden_task = self._project_and_task(code="OTH", member=False)
        hidden_task.name = "changed invisibly"
        hidden_task.save()
        Observation.objects.create(
            task=hidden_task,
            start=now + timedelta(minutes=1),
            end=now + timedelta(minutes=2),
            state=ObservationState.PENDING,
        )

        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"], task_marker
        )
        self.assertEqual(
            self._marker("/api/last_observation_update/")["last_observation_update"],
            observation_marker,
        )

    def test_project_marker_tracks_save(self):
        # A project-only edit (e.g. priority) must move last_task_update -- previously it didn't,
        # since the marker was Max(Task.updated_at) only (pyobs-core#848).
        project, _ = self._project_and_task()
        project.priority = 5.0
        project.save()
        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"],
            Time(project.updated_at).isot,
        )

    def test_project_marker_excludes_inaccessible_projects(self):
        _, task = self._project_and_task()
        task_marker = self._marker("/api/last_task_update/")["last_task_update"]

        hidden_project, _ = self._project_and_task(code="OTH", member=False)
        hidden_project.priority = 5.0
        hidden_project.save()

        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"], task_marker
        )

    def test_project_membership_change_does_not_move_marker(self):
        # Known, deliberate gap (see Project.updated_at's docstring note and the linked plan):
        # `users` is a ManyToManyField, so adding/removing a member writes the through table, not
        # the Project row -- auto_now does not fire. Documented here rather than left silently
        # uncovered; a membership-only change is not reflected in this marker.
        project, _ = self._project_and_task()
        task_marker = self._marker("/api/last_task_update/")["last_task_update"]

        other = User.objects.create_user("marker-2", "marker-2@example.com", "pw")
        project.users.add(other)

        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"], task_marker
        )

    def test_markers_include_public_projects(self):
        # Public projects are visible to every authenticated user without
        # membership, so their activity must move the markers.
        public_project = Project.objects.create(code="PUB", name="Public", public=True)
        public_task = Task.objects.create(
            code="T-PUB",
            name="t",
            project=public_project,
            duration=60,
            priority=1.0,
            script={},
        )
        self.assertEqual(
            self._marker("/api/last_task_update/")["last_task_update"],
            Time(public_task.updated_at).isot,
        )


class CascadeTaskDeactivationTests(TestCase):
    """Deactivating/deleting a task cancels its pending observations (pyobs-portal#135) --
    otherwise they sit stale, referencing a task the API no longer serves."""

    def setUp(self):
        self.project = Project.objects.create(code="CAS", name="Cascade")
        self.task = Task.objects.create(
            code="T-CAS", name="t", project=self.project, duration=60, priority=1.0, script={}
        )

    def _observation(self, state):
        now = timezone.now()
        return Observation.objects.create(
            task=self.task, start=now, end=now + timedelta(hours=1), state=state
        )

    def test_deactivating_task_cancels_pending_observations(self):
        pending = self._observation(ObservationState.PENDING)

        self.task.active = False
        self.task.save()

        pending.refresh_from_db()
        self.assertEqual(pending.state, ObservationState.CANCELED)

    def test_deactivating_task_leaves_in_progress_observations_running(self):
        # In-progress observations are left running -- matching what pyobs-core's mastermind
        # self-heal (pyobs-core#852) already assumes: canceling a running observation out from
        # under the mastermind was judged worse than leaving it to the operator.
        in_progress = self._observation(ObservationState.IN_PROGRESS)

        self.task.active = False
        self.task.save()

        in_progress.refresh_from_db()
        self.assertEqual(in_progress.state, ObservationState.IN_PROGRESS)

    def test_saving_still_active_task_does_not_touch_observations(self):
        pending = self._observation(ObservationState.PENDING)

        self.task.name = "renamed"
        self.task.save()

        pending.refresh_from_db()
        self.assertEqual(pending.state, ObservationState.PENDING)

    def test_reactivating_task_does_not_uncancel_observations(self):
        pending = self._observation(ObservationState.PENDING)
        self.task.active = False
        self.task.save()

        self.task.active = True
        self.task.save()

        pending.refresh_from_db()
        self.assertEqual(pending.state, ObservationState.CANCELED)

    def test_deleting_task_cancels_pending_observations_first(self):
        # The cascading FK delete removes the Observation rows outright, so the canceled state
        # itself isn't observable afterwards -- assert the cancellation ran, not its DB residue.
        self._observation(ObservationState.PENDING)

        with patch(
            "pyobs_portal.api.signals.cancel_pending_observations", wraps=cancel_pending_observations
        ) as mock_cancel:
            self.task.delete()

        # Django nulls out self.task.pk on the instance once delete() completes, so identity
        # (not a post-hoc pk read) is what proves the signal ran for this task.
        mock_cancel.assert_called_once_with(self.task)
        self.assertFalse(Observation.objects.filter(task__pk="T-CAS").exists())


@override_settings(ARCHIVE_URL="https://archive.example.org")
class ArchiveUrlSerializerTests(TestCase):
    """`archive_url` on ObservationSerializer (issue #82)."""

    def setUp(self):
        project = Project.objects.create(code="ARC", name="Archive")
        self.task = Task.objects.create(
            code="T-ARC",
            name="t",
            project=project,
            duration=60,
            priority=1.0,
            script={},
        )

    def _observation(self, **kwargs):
        now = timezone.now()
        defaults = dict(task=self.task, start=now, end=now + timedelta(minutes=10))
        defaults.update(kwargs)
        return Observation.objects.create(**defaults)

    def test_present_for_terminal_states(self):
        for state in (
            ObservationState.COMPLETED,
            ObservationState.ABORTED,
            ObservationState.FAILED,
        ):
            obs = self._observation(state=state, obsnum="12345")
            url = ObservationSerializer(obs).data["archive_url"]
            self.assertIsNotNone(url)
            self.assertTrue(url.startswith("https://archive.example.org/?"))
            self.assertIn("OBSNUM=12345", url)

    def test_absent_for_non_terminal_states(self):
        for state in (
            ObservationState.PENDING,
            ObservationState.IN_PROGRESS,
            ObservationState.CANCELED,
            ObservationState.WINDOW_EXPIRED,
        ):
            obs = self._observation(state=state, obsnum="12345")
            self.assertIsNone(ObservationSerializer(obs).data["archive_url"])

    @override_settings(ARCHIVE_URL="")
    def test_absent_when_archive_url_unset(self):
        obs = self._observation(state=ObservationState.COMPLETED, obsnum="12345")
        self.assertIsNone(ObservationSerializer(obs).data["archive_url"])

    def test_obsnum_omitted_when_unset(self):
        obs = self._observation(state=ObservationState.COMPLETED, obsnum=None)
        url = ObservationSerializer(obs).data["archive_url"]
        self.assertIsNotNone(url)
        self.assertNotIn("OBSNUM", url)

    def test_values_url_encoded(self):
        obs = self._observation(state=ObservationState.COMPLETED, obsnum="12 345")
        url = ObservationSerializer(obs).data["archive_url"]
        self.assertIn("OBSNUM=12+345", url)


class ObservationDataStatusApiTests(TestCase):
    """GET /api/observations/<id>/frames/ - on-demand archive check (issue #82)."""

    def setUp(self):
        self.alice = User.objects.create_user("ds-alice", "ds-alice@example.com", "pw")
        self.bob = User.objects.create_user("ds-bob", "ds-bob@example.com", "pw")

        self.private_project = Project.objects.create(code="DSPRIV", name="Private")
        self.private_project.users.add(self.alice)
        self.task = Task.objects.create(
            code="T-DS",
            name="t",
            project=self.private_project,
            duration=60,
            priority=1.0,
            script={},
        )
        now = timezone.now()
        self.observation = Observation.objects.create(
            task=self.task,
            start=now,
            end=now + timedelta(minutes=10),
            state=ObservationState.COMPLETED,
            obsnum="777",
        )

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _url(self):
        return f"/api/observations/{self.observation.id}/frames/"

    def test_access_scoping_matches_observation_detail(self):
        self.assertEqual(self._client(self.bob).get(self._url()).status_code, 404)
        self.assertEqual(self._client(self.alice).get(self._url()).status_code, 200)

    @staticmethod
    def _count_response(count):
        resp = Mock(status_code=200)
        resp.json.return_value = {"count": count}
        resp.raise_for_status = Mock()
        return resp

    @override_settings(ARCHIVE_URL="https://archive.example.org", ARCHIVE_TOKEN="tok")
    @patch("pyobs_portal.api.views.requests.get")
    def test_normal_case_returns_count_and_reduced(self, mock_get):
        mock_get.side_effect = [self._count_response(5), self._count_response(2)]

        res = self._client(self.alice).get(self._url())
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["count"], 5)
        self.assertTrue(res.data["reduced"])
        self.assertEqual(
            res.data["archive_url"],
            ObservationSerializer(self.observation).data["archive_url"],
        )

    @override_settings(ARCHIVE_URL="https://archive.example.org", ARCHIVE_TOKEN="tok")
    @patch("pyobs_portal.api.views.requests.get")
    def test_raw_only_reports_not_reduced(self, mock_get):
        mock_get.side_effect = [self._count_response(3), self._count_response(3)]

        res = self._client(self.alice).get(self._url())
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.data["reduced"])

    @override_settings(ARCHIVE_URL="https://archive.example.org", ARCHIVE_TOKEN="tok")
    @patch("pyobs_portal.api.views.requests.get")
    def test_malformed_2xx_response_reports_unavailable_not_5xx(self, mock_get):
        # A 2xx response whose body isn't the expected {"count": N} shape (misconfigured
        # ARCHIVE_URL, a proxy error page, ...) must degrade the same way a network failure
        # does, not escape as a 500.
        bad_json = Mock(status_code=200)
        bad_json.raise_for_status = Mock()
        bad_json.json.side_effect = ValueError("not JSON")

        missing_count = Mock(status_code=200)
        missing_count.raise_for_status = Mock()
        missing_count.json.return_value = {}

        for responses in (
            [bad_json, self._count_response(1)],
            [self._count_response(1), missing_count],
        ):
            with self.subTest():
                mock_get.side_effect = responses
                res = self._client(self.alice).get(self._url())
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.data["status"], "unavailable")

    @override_settings(ARCHIVE_URL="https://archive.example.org", ARCHIVE_TOKEN="tok")
    @patch("pyobs_portal.api.views.requests.get")
    def test_response_never_cached(self, mock_get):
        mock_get.side_effect = [self._count_response(5), self._count_response(2)]
        res = self._client(self.alice).get(self._url())
        self.assertEqual(res["Cache-Control"], "no-store")

    @override_settings(ARCHIVE_URL="https://archive.example.org", ARCHIVE_TOKEN="tok")
    def test_archive_failures_report_unavailable_not_5xx(self):
        for exc in (
            requests.exceptions.Timeout("timeout"),
            requests.exceptions.ConnectionError("connection refused"),
            requests.exceptions.HTTPError("500 server error"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with patch(
                    "pyobs_portal.api.views.requests.get", side_effect=exc
                ):
                    res = self._client(self.alice).get(self._url())
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(res.data["status"], "unavailable")

    def test_unset_archive_config_reports_unavailable_without_request(self):
        with patch("pyobs_portal.api.views.requests.get") as mock_get:
            res = self._client(self.alice).get(self._url())
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.data["status"], "unavailable")
            mock_get.assert_not_called()

    @override_settings(ARCHIVE_URL="https://archive.example.org", ARCHIVE_TOKEN="tok")
    def test_non_terminal_state_reports_unavailable_without_request(self):
        self.observation.state = ObservationState.PENDING
        self.observation.save()
        with patch("pyobs_portal.api.views.requests.get") as mock_get:
            res = self._client(self.alice).get(self._url())
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.data["status"], "unavailable")
            mock_get.assert_not_called()


class ScriptTreePolymorphicTests(SimpleTestCase):
    """`x-pyobs-polymorphic` annotations for the visual script builder (issue #81).

    Nested/polymorphic script fields (script-in-script, dynamic exposure_time
    providers, flat-field pointing) carry no discriminator in their raw JSON
    schema, so the frontend can't know they should render as a "choose a
    class + nested form" control. `script_tree()` now annotates each such
    field and adds a top-level `$polymorphic` registry of candidates.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tree = schema_module.script_tree()

    def _node(self, *path):
        node = self.tree
        for key in path:
            node = node[key]
        return node

    def test_sequential_runner_scripts_marked_array_of_script(self):
        marker = self._node(
            "control", "sequential", "SequentialRunner", "schema", "properties", "scripts", "items"
        )["x-pyobs-polymorphic"]
        self.assertEqual(marker, {"base": "pyobs.robotic.scripts.script.Script", "container": "array"})

    def test_parallel_runner_scripts_marked_array_of_script(self):
        marker = self._node(
            "control", "parallel", "ParallelRunner", "schema", "properties", "scripts", "items"
        )["x-pyobs-polymorphic"]
        self.assertEqual(marker, {"base": "pyobs.robotic.scripts.script.Script", "container": "array"})

    def test_conditional_runner_true_required_false_optional(self):
        props = self._node("control", "conditional", "ConditionalRunner", "schema", "properties")
        self.assertEqual(props["true"]["x-pyobs-polymorphic"]["container"], "single")
        self.assertEqual(props["false"]["x-pyobs-polymorphic"]["container"], "optional")

    def test_cases_runner_cases_marked_map_of_script(self):
        marker = self._node(
            "control", "cases", "CasesRunner", "schema", "properties", "cases", "additionalProperties"
        )["x-pyobs-polymorphic"]
        self.assertEqual(marker, {"base": "pyobs.robotic.scripts.script.Script", "container": "map"})

    def test_instrument_config_exposure_time_marked_single_provider(self):
        for subgroup, script in (("imaging", "ImagingScript"), ("transitimaging", "TransitImagingScript")):
            marker = self._node(
                "imaging",
                subgroup,
                script,
                "schema",
                "$defs",
                "InstrumentConfig",
                "properties",
                "exposure_time",
            )["x-pyobs-polymorphic"]
            self.assertEqual(marker["container"], "single")
            self.assertTrue(marker["base"].endswith(".ExposureTimeProvider"), marker["base"])

    def test_pointing_script_pointing_marked_single_provider(self):
        marker = self._node(
            "calibration", "pointing", "PointingScript", "schema", "properties", "pointing"
        )["x-pyobs-polymorphic"]
        self.assertEqual(marker["container"], "single")
        self.assertTrue(marker["base"].endswith(".SkyFlatsBasePointing"), marker["base"])

    def test_skyflats_priorities_marked_single_provider(self):
        marker = self._node(
            "calibration", "skyflats", "SkyFlatsScript", "schema", "properties", "priorities"
        )["x-pyobs-polymorphic"]
        self.assertEqual(marker["container"], "single")
        self.assertTrue(marker["base"].endswith(".SkyflatPriorities"), marker["base"])

    def test_tree_shape_backward_compatible(self):
        # Existing consumers (YAML preview, "insert template" walk) key off
        # {group: {subgroup: {ClassName: {"class": ..., "schema": ...}}}} --
        # the new "$polymorphic" key must be additive only.
        entry = self.tree["calibration"]["darkbias"]["DarkBiasScript"]
        self.assertEqual(entry["class"], "pyobs.robotic.scripts.calibration.darkbias.DarkBiasScript")
        self.assertIn("schema", entry)
        self.assertIn("$polymorphic", self.tree)

    def test_aliases_map_reexported_short_path_to_canonical(self):
        # Every pyobs-core script subpackage (calibration, control, imaging, utils) re-exports
        # its classes from its own __init__.py, so both "pyobs.robotic.scripts.imaging.
        # TransitImagingScript" (the re-exported path some hand-written/legacy task YAML uses)
        # and the canonical "...imaging.transitimaging.TransitImagingScript" this tree is keyed
        # by are valid, equivalent imports -- see schema_module._reexport_aliases.
        aliases = self.tree["$aliases"]
        self.assertEqual(
            aliases["pyobs.robotic.scripts.imaging.TransitImagingScript"],
            "pyobs.robotic.scripts.imaging.transitimaging.TransitImagingScript",
        )
        canonical = aliases["pyobs.robotic.scripts.calibration.DarkBiasScript"]
        self.assertEqual(canonical, "pyobs.robotic.scripts.calibration.darkbias.DarkBiasScript")
        # The alias's target must itself be a real, known script -- otherwise a resolved
        # "unknown class" would just become a different unknown class.
        self.assertEqual(
            self.tree["calibration"]["darkbias"]["DarkBiasScript"]["class"], canonical
        )

    def test_polymorphic_registry_has_no_abstract_candidates(self):
        script_entry = self.tree["$polymorphic"]["pyobs.robotic.scripts.script.Script"]
        self.assertGreater(len(script_entry["candidates"]), 0)
        for candidate in script_entry["candidates"]:
            cls = get_class_from_string(candidate["class"])
            self.assertFalse(inspect.isabstract(cls), candidate["class"])

        # Provider candidates aren't resolved via get_class_from_string here: two of
        # the three provider bases (SkyFlatsBasePointing, SkyflatPriorities) override
        # __module__ to a path that doesn't actually exist (a pre-existing pyobs-core
        # bug, unrelated to this change -- see PR description), so their `class`
        # strings don't round-trip through get_class_from_string either. Re-scan with
        # the same mechanism _polymorphic_registry uses instead.
        for base, package in schema_module._PROVIDER_SCAN_PACKAGES.items():
            candidates, _ = schema_module._scan_concrete_subclasses(package, base)
            self.assertGreater(len(candidates), 0, base)
            for cls in candidates:
                self.assertFalse(inspect.isabstract(cls), cls)

    def test_archive_candidates_registered(self):
        entry = self.tree["$polymorphic"]["pyobs.robotic.utils.archive.archive.Archive"]
        classes = {c["class"] for c in entry["candidates"]}
        self.assertIn("pyobs.robotic.utils.archive.pyobs_archive.PyobsArchive", classes)
        self.assertIn("pyobs.robotic.utils.archive.local_archive.LocalArchive", classes)
        pyobs_archive = next(c for c in entry["candidates"] if c["title"] == "PyobsArchive")
        self.assertIn("url", pyobs_archive["schema"]["properties"])
        self.assertIn("token", pyobs_archive["schema"]["properties"])

    def test_nested_archive_field_in_provider_candidate_is_polymorphic(self):
        entry = self.tree["$polymorphic"][schema_module._fqcn(schema_module.SkyflatPriorities)]
        cand = next(c for c in entry["candidates"] if c["title"] == "ArchiveSkyflatPriorities")
        marker = cand["schema"]["properties"]["archive"]["x-pyobs-polymorphic"]
        self.assertEqual(marker["base"], "pyobs.robotic.utils.archive.archive.Archive")
        self.assertIn(marker["base"], self.tree["$polymorphic"])

    def test_script_candidates_reference_tree_by_path_not_duplicated_schema(self):
        script_entry = self.tree["$polymorphic"]["pyobs.robotic.scripts.script.Script"]
        classes = {c["class"] for c in script_entry["candidates"]}
        self.assertIn("pyobs.robotic.scripts.control.sequential.SequentialRunner", classes)
        for candidate in script_entry["candidates"]:
            self.assertNotIn("schema", candidate)
            self.assertIn("path", candidate)
            resolved = self.tree
            for part in candidate["path"].split("/"):
                resolved = resolved[part]
            self.assertEqual(resolved["class"], candidate["class"])

    def test_provider_candidates_validate_against_their_base(self):
        # Validated directly against each concrete candidate class rather than
        # `base.model_validate({"class": ..., **sample})`: SkyFlatsBasePointing and
        # SkyflatPriorities candidates override __module__ to a path that doesn't
        # exist (see test_polymorphic_registry_has_no_abstract_candidates), so
        # dispatch-by-class-string is broken for them independent of this change.
        samples = {
            "StellarExposureTimeProvider": {"camera": "cam1"},
            "SkyFlatsStaticPointing": {},
            "ConstSkyflatPriorities": {"priorities": {}},
            "ArchiveSkyflatPriorities": {
                "site": "s",
                "instrument": "i",
                "filter_names": ["f"],
                "binnings": [1],
                "archive": {
                    "class": "pyobs.robotic.utils.archive.pyobs_archive.PyobsArchive",
                    "url": "https://archive.example.com/",
                    "token": "x",
                }
            },
            "PyobsArchive": {"url": "https://archive.example.com/", "token": "x"},
            "LocalArchive": {"root": "/tmp"},
        }
        skipped: set[str] = set()
        seen = set()
        for base, package in schema_module._PROVIDER_SCAN_PACKAGES.items():
            candidates, _ = schema_module._scan_concrete_subclasses(package, base)
            for cls in candidates:
                if cls.__name__ in skipped:
                    continue
                seen.add(cls.__name__)
                sample = samples.get(cls.__name__)
                self.assertIsNotNone(sample, f"no sample registered for {cls.__name__}")
                cls.model_validate(sample)
        # >= rather than ==: a new pyobs-core release adding another provider
        # subclass should fail loudly above (assertIsNotNone) with an
        # actionable message, not via a silent set-mismatch here.
        self.assertGreaterEqual(seen, set(samples))


class ScriptTreeCachingTests(SimpleTestCase):
    """`script_tree()` caches its result briefly (issue #98) so the near-simultaneous
    /api/schema/scripts/ and /api/schema/modules/ calls one page load fires don't each pay for
    the full recursive pkgutil/importlib scan."""

    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_second_call_within_ttl_served_from_cache(self):
        first = schema_module.script_tree()
        # If the second call actually rescanned, this would blow up -- proving it didn't.
        with patch(
            "pyobs_portal.api.schema.importlib.import_module",
            side_effect=AssertionError("script_tree() rescanned instead of using the cache"),
        ):
            second = schema_module.script_tree()
        self.assertEqual(first, second)

    def test_cache_expiring_triggers_a_fresh_scan(self):
        schema_module.script_tree()
        cache.clear()  # simulates TTL expiry without waiting real seconds
        # No patch/assertion-raising here -- this must succeed by actually rescanning.
        second = schema_module.script_tree()
        self.assertIn("$polymorphic", second)


class ExtensionPackageDiscoveryTests(SimpleTestCase):
    """Third-party packages (e.g. pyobs_iagvt, issue #112) are discovered by naming
    convention -- any installed top-level "pyobs_*" package is scanned for the same
    pyobs.robotic.* submodules pyobs-core itself uses -- not by any env var/setting.
    Simulates an installed extension package via sys.path + a stubbed
    `_installed_extension_packages()`, rather than fabricating dist-info metadata.
    """

    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        sys.path.insert(0, self.tmpdir)
        self.addCleanup(sys.path.remove, self.tmpdir)
        self.addCleanup(cache.clear)

    def _write(self, relpath, content=""):
        path = os.path.join(self.tmpdir, *relpath.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        self.addCleanup(sys.modules.pop, relpath.split("/")[0], None)

    def test_extension_script_merged_into_tree_and_polymorphic_registry(self):
        self._write("pyobs_fakeext/__init__.py")
        self._write("pyobs_fakeext/scripts/__init__.py")
        self._write(
            "pyobs_fakeext/scripts/myscript.py",
            "from pyobs.robotic.scripts.script import Script\n\n\nclass FakeExtScript(Script):\n    pass\n",
        )
        importlib.invalidate_caches()

        with patch.object(schema_module, "_installed_extension_packages", return_value=["pyobs_fakeext"]):
            tree = schema_module.script_tree()

        # Nested under its own package-labeled branch (falls back to the import name here
        # since this fake package has no real dist-info metadata), not merged flat into
        # pyobs-core's own module-path folders -- so the picker tree can show which
        # package each extension script came from.
        self.assertEqual(
            tree["pyobs_fakeext"]["myscript"]["FakeExtScript"]["class"],
            "pyobs_fakeext.scripts.myscript.FakeExtScript",
        )
        classes = {c["class"] for c in tree["$polymorphic"]["pyobs.robotic.scripts.script.Script"]["candidates"]}
        self.assertIn("pyobs_fakeext.scripts.myscript.FakeExtScript", classes)
        # Core's own scripts are still there -- this is additive, not a replacement.
        self.assertIn("calibration", tree)

    def test_extension_provider_merged_into_polymorphic_registry(self):
        self._write("pyobs_fakeext/__init__.py")
        self._write("pyobs_fakeext/utils/__init__.py")
        self._write("pyobs_fakeext/utils/exptime/__init__.py")
        self._write(
            "pyobs_fakeext/utils/exptime/myprovider.py",
            "from pyobs.robotic.utils.exptime import ExposureTimeProvider\n\n\n"
            "class FakeExtExptime(ExposureTimeProvider):\n    def __call__(self) -> float:\n        return 1.0\n",
        )
        importlib.invalidate_caches()

        with patch.object(schema_module, "_installed_extension_packages", return_value=["pyobs_fakeext"]):
            tree = schema_module.script_tree()

        from pyobs.robotic.utils.exptime import ExposureTimeProvider

        classes = {c["class"] for c in tree["$polymorphic"][schema_module._fqcn(ExposureTimeProvider)]["candidates"]}
        self.assertIn("pyobs_fakeext.utils.exptime.myprovider.FakeExtExptime", classes)

    def test_extension_package_label_uses_dist_name_when_available(self):
        with patch.object(
            schema_module.importlib.metadata,
            "packages_distributions",
            return_value={"pyobs_iagvt": ["pyobs-iagvt"]},
        ):
            self.assertEqual(schema_module._extension_package_label("pyobs_iagvt"), "pyobs-iagvt")

    def test_extension_package_label_falls_back_to_import_name(self):
        with patch.object(schema_module.importlib.metadata, "packages_distributions", return_value={}):
            self.assertEqual(schema_module._extension_package_label("pyobs_fakeext"), "pyobs_fakeext")

    def test_package_without_matching_submodule_is_skipped_not_an_error(self):
        # No pyobs_fakeext package created at all -- import will fail and must be
        # swallowed, same as any other installed pyobs_* package without a
        # matching "scripts"/provider submodule (e.g. pyobs_auth).
        with patch.object(schema_module, "_installed_extension_packages", return_value=["pyobs_fakeext"]):
            tree = schema_module.script_tree()  # must not raise
        self.assertIn("calibration", tree)


class SkipUnderscoreModulesTests(SimpleTestCase):
    """A `_`-prefixed module/subpackage is a private implementation detail by Python
    convention -- `script_tree()`'s and `_scan_concrete_subclasses()`'s scan loops must not
    surface its `Script`/provider subclasses as public script types (pyobs-portal#131). Same
    tmpdir/sys.path fixture as ExtensionPackageDiscoveryTests, kept separate rather than
    subclassed so this class's own test_* methods aren't run twice under two class names. A
    real synthetic module is used (not a mock) since the point is pkgutil.iter_modules()
    actually returning the entry and the scan actively skipping it, not just a name-string
    check somewhere."""

    def setUp(self):
        cache.clear()
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        sys.path.insert(0, self.tmpdir)
        self.addCleanup(sys.path.remove, self.tmpdir)
        self.addCleanup(cache.clear)

    def _write(self, relpath, content=""):
        path = os.path.join(self.tmpdir, *relpath.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        self.addCleanup(sys.modules.pop, relpath.split("/")[0], None)

    def test_underscore_prefixed_module_excluded_from_script_tree(self):
        self._write("pyobs_fakeext/__init__.py")
        self._write("pyobs_fakeext/scripts/__init__.py")
        self._write(
            "pyobs_fakeext/scripts/_helpers.py",
            "from pyobs.robotic.scripts.script import Script\n\n\nclass PrivateScript(Script):\n    pass\n",
        )
        importlib.invalidate_caches()

        with patch.object(schema_module, "_installed_extension_packages", return_value=["pyobs_fakeext"]):
            tree = schema_module.script_tree()

        self.assertNotIn("_helpers", tree.get("pyobs_fakeext", {}))
        classes = {c["class"] for c in tree["$polymorphic"]["pyobs.robotic.scripts.script.Script"]["candidates"]}
        self.assertNotIn("pyobs_fakeext.scripts._helpers.PrivateScript", classes)

    def test_underscore_prefixed_subpackage_not_recursed_into(self):
        self._write("pyobs_fakeext/__init__.py")
        self._write("pyobs_fakeext/scripts/__init__.py")
        self._write("pyobs_fakeext/scripts/_internal/__init__.py")
        self._write(
            "pyobs_fakeext/scripts/_internal/sub.py",
            "from pyobs.robotic.scripts.script import Script\n\n\nclass NestedPrivateScript(Script):\n    pass\n",
        )
        importlib.invalidate_caches()

        with patch.object(schema_module, "_installed_extension_packages", return_value=["pyobs_fakeext"]):
            tree = schema_module.script_tree()

        self.assertNotIn("_internal", tree.get("pyobs_fakeext", {}))
        classes = {c["class"] for c in tree["$polymorphic"]["pyobs.robotic.scripts.script.Script"]["candidates"]}
        self.assertNotIn("pyobs_fakeext.scripts._internal.sub.NestedPrivateScript", classes)

    def test_underscore_prefixed_module_excluded_from_provider_scan(self):
        self._write("pyobs_fakeext/__init__.py")
        self._write("pyobs_fakeext/utils/__init__.py")
        self._write("pyobs_fakeext/utils/exptime/__init__.py")
        self._write(
            "pyobs_fakeext/utils/exptime/_internal.py",
            "from pyobs.robotic.utils.exptime import ExposureTimeProvider\n\n\n"
            "class PrivateExptime(ExposureTimeProvider):\n    def __call__(self) -> float:\n        return 1.0\n",
        )
        importlib.invalidate_caches()

        with patch.object(schema_module, "_installed_extension_packages", return_value=["pyobs_fakeext"]):
            tree = schema_module.script_tree()

        from pyobs.robotic.utils.exptime import ExposureTimeProvider

        classes = {c["class"] for c in tree["$polymorphic"][schema_module._fqcn(ExposureTimeProvider)]["candidates"]}
        self.assertNotIn("pyobs_fakeext.utils.exptime._internal.PrivateExptime", classes)


class GetModuleClassesTests(SimpleTestCase):
    """`webadmin.get_module_classes()` (issue #98) -- must never raise, must degrade to `None`
    whenever the result can't be trusted, exactly like archive.py's on-demand check."""

    def setUp(self):
        # get_module_classes() caches its result (success or None) briefly against a fixed key
        # regardless of settings -- without clearing, one test's result would leak into the
        # next's assertions instead of exercising that test's own mocked requests.get().
        cache.clear()

    @override_settings(WEBADMIN_URL="", WEBADMIN_TOKEN="tok")
    def test_no_request_when_url_unset(self):
        with patch("pyobs_portal.api.webadmin.requests.get") as mock_get:
            self.assertIsNone(webadmin.get_module_classes())
            mock_get.assert_not_called()

    @override_settings(WEBADMIN_URL="https://webadmin.example.org", WEBADMIN_TOKEN="")
    def test_no_request_when_token_unset(self):
        with patch("pyobs_portal.api.webadmin.requests.get") as mock_get:
            self.assertIsNone(webadmin.get_module_classes())
            mock_get.assert_not_called()

    @override_settings(WEBADMIN_URL="https://webadmin.example.org", WEBADMIN_TOKEN="tok")
    @patch("pyobs_portal.api.webadmin.requests.get")
    def test_success_returns_list(self, mock_get):
        resp = Mock(status_code=200)
        resp.raise_for_status = Mock()
        resp.json.return_value = {
            "modules": [{"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "localhost"}],
            "unreachable_hosts": [],
        }
        mock_get.return_value = resp

        result = webadmin.get_module_classes()

        self.assertEqual(
            result, [{"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "localhost"}]
        )
        args, kwargs = mock_get.call_args
        self.assertEqual(args[0], "https://webadmin.example.org/api/modules/classes/")
        self.assertEqual(kwargs["headers"], {"X-Hub-Token": "tok"})
        self.assertEqual(kwargs["timeout"], 15)

    @override_settings(WEBADMIN_URL="https://webadmin.example.org", WEBADMIN_TOKEN="tok")
    @patch("pyobs_portal.api.webadmin.requests.get")
    def test_second_call_within_ttl_reuses_cached_result_success(self, mock_get):
        resp = Mock(status_code=200)
        resp.raise_for_status = Mock()
        resp.json.return_value = {
            "modules": [{"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "localhost"}]
        }
        mock_get.return_value = resp

        first = webadmin.get_module_classes()
        second = webadmin.get_module_classes()

        self.assertEqual(first, second)
        mock_get.assert_called_once()

    @override_settings(WEBADMIN_URL="https://webadmin.example.org", WEBADMIN_TOKEN="tok")
    @patch("pyobs_portal.api.webadmin.requests.get")
    def test_second_call_within_ttl_reuses_cached_result_failure(self, mock_get):
        # A down-but-configured web-admin must not cost the full request timeout again on the
        # very next call -- the None result itself is cached too, not just successes.
        mock_get.side_effect = requests.ConnectionError("refused")

        self.assertIsNone(webadmin.get_module_classes())
        self.assertIsNone(webadmin.get_module_classes())
        mock_get.assert_called_once()

    @override_settings(WEBADMIN_URL="https://webadmin.example.org/", WEBADMIN_TOKEN="tok")
    @patch("pyobs_portal.api.webadmin.requests.get")
    def test_trailing_slash_on_url_normalized(self, mock_get):
        resp = Mock(status_code=200)
        resp.raise_for_status = Mock()
        resp.json.return_value = {"modules": []}
        mock_get.return_value = resp

        webadmin.get_module_classes()

        self.assertEqual(mock_get.call_args[0][0], "https://webadmin.example.org/api/modules/classes/")

    @override_settings(WEBADMIN_URL="https://webadmin.example.org", WEBADMIN_TOKEN="tok")
    @patch("pyobs_portal.api.webadmin.requests.get")
    def test_request_exception_returns_none(self, mock_get):
        mock_get.side_effect = requests.ConnectionError("refused")
        self.assertIsNone(webadmin.get_module_classes())

    @override_settings(WEBADMIN_URL="https://webadmin.example.org", WEBADMIN_TOKEN="tok")
    @patch("pyobs_portal.api.webadmin.requests.get")
    def test_non_2xx_returns_none(self, mock_get):
        resp = Mock(status_code=401)
        resp.raise_for_status = Mock(side_effect=requests.HTTPError("401"))
        mock_get.return_value = resp
        self.assertIsNone(webadmin.get_module_classes())

    @override_settings(WEBADMIN_URL="https://webadmin.example.org", WEBADMIN_TOKEN="tok")
    @patch("pyobs_portal.api.webadmin.requests.get")
    def test_malformed_body_returns_none(self, mock_get):
        for body in (
            ["not", "a", "dict"],
            "just a string",
            {},  # no "modules" key
            {"modules": "not-a-list"},
            {"modules": [{"name": "cam1", "class": 123, "host": "localhost"}]},
            {"modules": [{"name": "cam1", "class": "pyobs.modules.camera.DummyCamera"}]},  # missing host
        ):
            cache.clear()  # each iteration must hit requests.get again, not a cached prior result
            resp = Mock(status_code=200)
            resp.raise_for_status = Mock()
            resp.json.return_value = body
            mock_get.return_value = resp
            self.assertIsNone(webadmin.get_module_classes(), body)


class AnnotateModuleRefsTests(SimpleTestCase):
    """`schema._annotate_module_refs()` (issue #98) -- reads real `Annotated[str, IInterface]`
    metadata rather than a hand-maintained field-name table, so two script classes using the
    same field name for different interfaces (e.g. `camera`) can't collide. Exercised against a
    local fixture model rather than pyobs-core's own script classes: pyobs-core doesn't carry
    this metadata yet (pyobs/pyobs-core#808), so this is what proves the mechanism itself works,
    independent of that pending release."""

    def test_single_and_multi_interface_fields_get_marked(self):
        class Fixture(BaseModel):
            camera: Annotated[str, ICamera]
            multi: Annotated[str, IData, IBinning]
            plain: str = "x"

        s = schema_module._schema_for(Fixture)
        schema_module._annotate_module_refs(s, Fixture)

        self.assertEqual(
            s["properties"]["camera"]["x-pyobs-module-ref"],
            {"interfaces": ["ICamera"], "required": True},
        )
        self.assertEqual(
            s["properties"]["multi"]["x-pyobs-module-ref"],
            {"interfaces": ["IData", "IBinning"], "required": True},
        )
        self.assertNotIn("x-pyobs-module-ref", s["properties"]["plain"])

    def test_optional_field_marker_lands_on_outer_node(self):
        # Confirmed empirically (not assumed): pydantic puts Annotated metadata on the field
        # regardless of Optional[...], and _annotate_module_refs writes the marker onto the
        # property node buildControl() sees first -- for an Optional[str] field that's the
        # anyOf-carrying outer node itself, not an inner anyOf member, matching how
        # _annotate_polymorphic already places its own marker for "optional"-container fields.
        class Fixture(BaseModel):
            telescope: Annotated[str | None, ITelescope] = None

        s = schema_module._schema_for(Fixture)
        schema_module._annotate_module_refs(s, Fixture)

        prop = s["properties"]["telescope"]
        self.assertEqual(
            prop["x-pyobs-module-ref"], {"interfaces": ["ITelescope"], "required": False}
        )
        self.assertIn("anyOf", prop)

    def test_two_classes_same_field_name_different_interfaces_dont_collide(self):
        class ImagingFixture(BaseModel):
            camera: Annotated[str, ICamera]

        class DarkBiasFixture(BaseModel):
            camera: Annotated[str, IData, IBinning, IWindow]

        s1 = schema_module._schema_for(ImagingFixture)
        schema_module._annotate_module_refs(s1, ImagingFixture)
        s2 = schema_module._schema_for(DarkBiasFixture)
        schema_module._annotate_module_refs(s2, DarkBiasFixture)

        self.assertEqual(s1["properties"]["camera"]["x-pyobs-module-ref"]["interfaces"], ["ICamera"])
        self.assertEqual(
            s2["properties"]["camera"]["x-pyobs-module-ref"]["interfaces"], ["IData", "IBinning", "IWindow"]
        )


class ModulesImplementingTests(SimpleTestCase):
    """`schema._modules_implementing()` (issue #119): a module name qualifies if *any* single row
    with that name implements every required interface at once -- interfaces must never be
    satisfied by mixing capabilities across two different rows/hosts that happen to share a
    name, since those are genuinely different modules."""

    def test_row_must_satisfy_all_interfaces_at_once_not_mixed_across_rows(self):
        # "dev1" on h1 is camera-only (ICamera et al., no ITelescope); "dev1" on h2 is
        # telescope-only (ITelescope, no ICamera). Neither row alone implements both, so
        # requiring [ICamera, ITelescope] together must reject "dev1" even though the name
        # "has" both interfaces when the two rows are considered separately.
        classes = [
            {"name": "dev1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1"},
            {"name": "dev1", "class": "pyobs.modules.telescope.DummyRaDecTelescope", "host": "h2"},
        ]
        self.assertEqual(schema_module._modules_implementing(classes, [ICamera, ITelescope]), set())

    def test_row_satisfying_all_interfaces_alone_qualifies(self):
        classes = [{"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1"}]
        self.assertEqual(schema_module._modules_implementing(classes, [ICamera, IBinning]), {"cam1"})

    def test_same_name_qualifies_if_any_row_alone_satisfies_all_interfaces(self):
        classes = [
            {"name": "cam1", "class": "pyobs.modules.telescope.DummyRaDecTelescope", "host": "h1"},
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h2"},
        ]
        self.assertEqual(schema_module._modules_implementing(classes, [ICamera, IBinning]), {"cam1"})

    def test_unresolvable_class_is_skipped_not_fatal(self):
        classes = [{"name": "broken", "class": "pyobs.does.not.exist.NoSuchClass", "host": "h1"}]
        self.assertEqual(schema_module._modules_implementing(classes, [ICamera]), set())

    def test_interfaces_from_webadmin_work_without_the_driver_package(self):
        classes = [
            {"name": "kl4040", "class": "no_such_driver.Camera", "host": "h1", "interfaces": ["IBinning", "ICamera"]}
        ]
        self.assertEqual(schema_module._modules_implementing(classes, [ICamera, IBinning]), {"kl4040"})
        self.assertEqual(schema_module._modules_implementing(classes, [ICamera, ITelescope]), set())

    def test_interfaces_from_webadmin_win_over_the_class(self):
        # The module runs with the packages on its own host, an installed class here may differ.
        classes = [{"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1", "interfaces": []}]
        with patch("pyobs_portal.api.schema.get_class_from_string") as importer:
            self.assertEqual(schema_module._modules_implementing(classes, [ICamera]), set())
        importer.assert_not_called()

    def test_unusable_interfaces_fall_back_to_the_class(self):
        for interfaces in (None, "ICamera", [1]):
            classes = [
                {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1", "interfaces": interfaces}
            ]
            self.assertEqual(schema_module._modules_implementing(classes, [ICamera]), {"cam1"}, interfaces)


class ModuleRefOptionsTests(SimpleTestCase):
    """`schema.module_ref_options()` (issue #98): {"available": bool, "options": {interface:
    [module_name, ...]}}, filtered by the interfaces in web-admin's module-classes response, or by
    real `issubclass` checks against the classes if it doesn't send any."""

    def _tree(self, *interfaces):
        return {
            "imaging": {
                "imaging": {
                    "ImagingScript": {
                        "class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript",
                        "schema": {
                            "properties": {
                                "camera": {"type": "string", "x-pyobs-module-ref": {"interfaces": list(interfaces)}}
                            }
                        },
                    }
                }
            }
        }

    def test_no_interfaces_referenced_short_circuits(self):
        self.assertEqual(schema_module.module_ref_options(tree={}), {"available": True, "options": {}})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_webadmin_unavailable_is_flagged_unavailable(self, mock_get_classes):
        mock_get_classes.return_value = None
        result = schema_module.module_ref_options(tree=self._tree("ICamera"))
        self.assertEqual(result, {"available": False, "options": {"ICamera": []}})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_filters_by_interface(self, mock_get_classes):
        mock_get_classes.return_value = [
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1"},
            {"name": "tel1", "class": "pyobs.modules.telescope.DummyTelescope", "host": "h1"},
        ]
        result = schema_module.module_ref_options(tree=self._tree("ICamera"))
        self.assertEqual(result, {"available": True, "options": {"ICamera": ["cam1"]}})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_unresolvable_class_is_skipped_not_fatal(self, mock_get_classes):
        mock_get_classes.return_value = [
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1"},
            {"name": "broken", "class": "pyobs.does.not.exist.NoSuchClass", "host": "h1"},
        ]
        result = schema_module.module_ref_options(tree=self._tree("ICamera"))
        self.assertEqual(result, {"available": True, "options": {"ICamera": ["cam1"]}})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_same_name_on_two_hosts_with_same_class_is_listed_once(self, mock_get_classes):
        # Fleet aggregation (issue #119) can return the same module name once per host; a bare
        # name in the option list can't disambiguate them, so it's listed once rather than twice.
        mock_get_classes.return_value = [
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1"},
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h2"},
        ]
        result = schema_module.module_ref_options(tree=self._tree("ICamera"))
        self.assertEqual(result, {"available": True, "options": {"ICamera": ["cam1"]}})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_same_name_on_two_hosts_still_qualifies_if_any_row_implements_the_interface(
        self, mock_get_classes
    ):
        # Regression for issue #119 PR review: a name must not be dropped from an interface's
        # options just because the first-seen row for that name doesn't implement it -- here
        # host1's "cam1" is a telescope (implements ITelescope, not ICamera) but host2's "cam1"
        # is a camera, so "cam1" must still appear in ICamera's options.
        mock_get_classes.return_value = [
            {"name": "cam1", "class": "pyobs.modules.telescope.DummyRaDecTelescope", "host": "h1"},
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h2"},
        ]
        result = schema_module.module_ref_options(tree=self._tree("ICamera"))
        self.assertEqual(result, {"available": True, "options": {"ICamera": ["cam1"]}})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_interfaces_from_webadmin_work_without_the_driver_package(self, mock_get_classes):
        mock_get_classes.return_value = [
            {"name": "kl4040", "class": "no_such_driver.Camera", "host": "h1", "interfaces": ["ICamera", "IGain"]},
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h2"},
        ]
        result = schema_module.module_ref_options(tree=self._tree("ICamera", "ITelescope"))
        self.assertEqual(result, {"available": True, "options": {"ICamera": ["kl4040", "cam1"], "ITelescope": []}})


class SchemaModulesApiTests(TestCase):
    """`GET /api/schema/modules/` (issue #98)."""

    def setUp(self):
        self.user = User.objects.create_user("sm-alice", "sm-alice@example.com", "pw")

    def _client(self):
        client = APIClient()
        client.force_authenticate(user=self.user)
        return client

    def test_requires_authentication(self):
        self.assertEqual(APIClient().get("/api/schema/modules/").status_code, 401)

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_authenticated_returns_options(self, mock_get_classes):
        mock_get_classes.return_value = None
        res = self._client().get("/api/schema/modules/")
        self.assertEqual(res.status_code, 200)
        self.assertIsInstance(res.data, dict)


class ValidateScriptClasslessTests(SimpleTestCase):
    """`validate_script/` must reject class-less/unknown-class payloads (issue #81).

    `Script.model_validate({})` succeeds today by silently falling back to the
    abstract `Script` base (whose `run()` raises `NotImplementedError`), so
    without this tightening the editor status bar would show "valid" for a
    script that can never actually execute.
    """

    def test_empty_dict_is_invalid(self):
        result = schema_module.validate_script({})
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "no script class selected")

    def test_unknown_class_is_invalid_with_clean_message(self):
        result = schema_module.validate_script({"class": "totally.bogus.Class"})
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "unknown script class 'totally.bogus.Class'")
        self.assertNotIn("No module named", result["error"])

    def test_nested_classless_child_is_invalid(self):
        result = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.control.sequential.SequentialRunner",
                "scripts": [{"class": "pyobs.robotic.scripts.utils.log.LogScript", "expression": "1"}, {}],
            }
        )
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "no script class selected")

    def test_valid_nested_script_is_still_valid(self):
        result = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.control.sequential.SequentialRunner",
                "scripts": [{"class": "pyobs.robotic.scripts.utils.log.LogScript", "expression": "1"}],
            }
        )
        self.assertEqual(result, {"valid": True})

    def test_cases_runner_map_entries_require_class(self):
        result = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.control.cases.CasesRunner",
                "expression": "1",
                "cases": {"a": {"class": "pyobs.robotic.scripts.utils.log.LogScript", "expression": "1"}, "b": {}},
            }
        )
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "no script class selected")

    def test_non_script_class_at_top_level_is_unknown(self):
        result = schema_module.validate_script({"class": "pyobs.robotic.scheduler.targets.SiderealTarget"})
        self.assertFalse(result["valid"])
        self.assertIn("unknown script class", result["error"])

    def test_malformed_scripts_field_does_not_crash_the_classless_check(self):
        # `scripts` is supposed to be a list of script dicts; a hand-edited/
        # malformed payload could send anything. The classless pre-check must
        # not raise -- pydantic's own validation reports the real error.
        result = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.control.sequential.SequentialRunner",
                "scripts": "not-a-list",
            }
        )
        self.assertFalse(result["valid"])

    def test_base_script_class_itself_is_rejected(self):
        # The abstract `Script` base validates fine on its own (it isn't
        # abstract in the Python sense -- pydantic doesn't stop it), but its
        # run() raises NotImplementedError. Selecting it directly must be
        # rejected the same as a class-less node, both at top level and nested.
        top_level = schema_module.validate_script({"class": "pyobs.robotic.scripts.script.Script"})
        self.assertFalse(top_level["valid"])

        nested = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.control.sequential.SequentialRunner",
                "scripts": [{"class": "pyobs.robotic.scripts.script.Script"}],
            }
        )
        self.assertFalse(nested["valid"])

    def test_unknown_nested_provider_class_is_attributed_correctly(self):
        # A bogus class nested under a *provider*-typed field (exposure_time)
        # must be reported as itself unknown, not blamed on the outer script.
        result = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript",
                "camera": "cam1",
                "configuration": {
                    "instrument_configs": [{"exposure_time": {"class": "totally.bogus.Provider"}}]
                },
            }
        )
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "unknown class 'totally.bogus.Provider'")


class ValidateScriptStructuredErrorsTests(SimpleTestCase):
    """`validate_script/` must return pydantic's ValidationError as structured,
    frontend-consumable data rather than its raw str(e) dump (issue #102):
    a short `error` summary plus an `errors` list of {loc, msg} the frontend
    can walk down its own form tree to flag the actual offending field, with
    no "https://errors.pydantic.dev/..." boilerplate anywhere.
    """

    def test_single_error_has_no_pydantic_url_boilerplate(self):
        # `camera` is ImagingScript's only required field.
        result = schema_module.validate_script({"class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript"})
        self.assertFalse(result["valid"])
        self.assertNotIn("errors.pydantic.dev", result["error"])
        self.assertNotIn("errors.pydantic.dev", str(result["errors"]))

    def test_single_error_summary_is_the_message_itself(self):
        result = schema_module.validate_script({"class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript"})
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"], [{"loc": ["camera"], "msg": "Field required"}])
        self.assertEqual(result["error"], "Field required")

    def test_multi_error_summary_is_a_count(self):
        # camera required, plus 4 required entries in the empty window tuple.
        result = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript",
                "configuration": {"instrument_configs": [{"window": []}]},
            }
        )
        self.assertFalse(result["valid"])
        self.assertEqual(result["error"], "5 field(s) need attention")
        self.assertEqual(len(result["errors"]), 5)

    def test_loc_carries_field_names_and_list_indices_for_a_nested_error(self):
        # Mirrors the exact scenario from issue #102: an empty `window` tuple
        # nested two levels down, inside instrument_configs[0].
        result = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript",
                "camera": "cam1",
                "configuration": {"instrument_configs": [{"window": []}]},
            }
        )
        self.assertFalse(result["valid"])
        locs = [e["loc"] for e in result["errors"]]
        self.assertIn(["configuration", "instrument_configs", 0, "window", 0], locs)

    def test_loc_for_a_nested_polymorphic_field_has_no_class_indirection(self):
        # scripts[0]'s concrete class (LogScript) is resolved via
        # PolymorphicBaseModel's own validator -- the loc must continue
        # straight into LogScript's own fields, not some wrapper segment.
        result = schema_module.validate_script(
            {
                "class": "pyobs.robotic.scripts.control.sequential.SequentialRunner",
                "scripts": [{"class": "pyobs.robotic.scripts.utils.log.LogScript"}],
            }
        )
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"], [{"loc": ["scripts", 0, "expression"], "msg": "Field required"}])


class ValidateScriptModuleRefTests(SimpleTestCase):
    """`validate_script/`'s module-ref check (issue #98 follow-up): a module-ref field's value
    must name a module `webadmin.get_module_classes()` says implements every interface the field
    requires -- restricted the same way the frontend's real `<select>` restricts input, not just
    a UI-level convenience. Only enforced when web-admin's module list can be trusted; an
    unreachable/unconfigured web-admin must never block saving a script.
    """

    def _payload(self, camera):
        return {"class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript", "camera": camera}

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_unknown_module_is_rejected(self, mock_get_classes):
        mock_get_classes.return_value = [
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1"}
        ]
        result = schema_module.validate_script(self._payload("not_a_real_module"))
        self.assertFalse(result["valid"])
        self.assertEqual(
            result["errors"],
            [
                {
                    "loc": ["camera"],
                    "msg": "'not_a_real_module' is not a configured module implementing "
                    "ICamera + IBinning + IWindow + IExposureTime + IImageType",
                }
            ],
        )

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_known_module_implementing_all_required_interfaces_is_accepted(self, mock_get_classes):
        mock_get_classes.return_value = [
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1"}
        ]
        result = schema_module.validate_script(self._payload("cam1"))
        self.assertEqual(result, {"valid": True})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_module_without_its_driver_package_is_accepted(self, mock_get_classes):
        mock_get_classes.return_value = [
            {
                "name": "kl4040",
                "class": "no_such_driver.Camera",
                "host": "h1",
                "interfaces": ["IBinning", "ICamera", "IExposureTime", "IImageType", "IWindow"],
            }
        ]
        self.assertEqual(schema_module.validate_script(self._payload("kl4040")), {"valid": True})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_module_missing_a_required_interface_is_rejected(self, mock_get_classes):
        # A telescope implements neither ICamera nor the other four interfaces ImagingScript's
        # camera field requires.
        mock_get_classes.return_value = [
            {"name": "tel1", "class": "pyobs.modules.telescope.DummyTelescope", "host": "h1"}
        ]
        result = schema_module.validate_script(self._payload("tel1"))
        self.assertFalse(result["valid"])

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_same_name_on_two_hosts_still_accepted_if_any_row_qualifies(self, mock_get_classes):
        # Regression for issue #119 PR review: "cam1" naming a telescope on host1 must not
        # falsely reject a script if "cam1" on host2 is a qualifying camera -- otherwise fleet
        # aggregation could make a previously-valid script un-savable depending on host order.
        mock_get_classes.return_value = [
            {"name": "cam1", "class": "pyobs.modules.telescope.DummyRaDecTelescope", "host": "h1"},
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h2"},
        ]
        result = schema_module.validate_script(self._payload("cam1"))
        self.assertEqual(result, {"valid": True})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_webadmin_unavailable_never_blocks_saving(self, mock_get_classes):
        mock_get_classes.return_value = None
        result = schema_module.validate_script(self._payload("whatever-not-configured-anywhere"))
        self.assertEqual(result, {"valid": True})

    @patch("pyobs_portal.api.schema.webadmin.get_module_classes")
    def test_empty_value_on_a_required_field_is_rejected_like_pydantic_would(self, mock_get_classes):
        # The builder's <select> always submits the key (empty string for its blank placeholder,
        # never an absent key), so pydantic's own "Field required" check never fires for this --
        # module-ref's own check has to catch it instead.
        mock_get_classes.return_value = [
            {"name": "cam1", "class": "pyobs.modules.camera.DummyCamera", "host": "h1"}
        ]
        result = schema_module.validate_script(self._payload(""))
        self.assertEqual(result, {"valid": False, "error": "Field required", "errors": [{"loc": ["camera"], "msg": "Field required"}]})


class EstimateDurationCleanErrorTests(SimpleTestCase):
    """`estimate_duration/` must clean up a pydantic ValidationError the same
    way `validate_script/` does (issue #102) -- it runs on every script edit
    now (issue #96's auto-estimate), so an in-progress/incomplete script
    would otherwise show the raw multi-block pydantic dump constantly, not
    just on an explicit validate.
    """

    def test_invalid_script_reports_a_clean_summary_not_a_raw_pydantic_dump(self):
        result = schema_module.estimate_duration(
            {
                "class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript",
                "configuration": {"instrument_configs": [{"window": []}]},
            }
        )
        self.assertEqual(result, {"error": "5 field(s) need attention"})
        self.assertNotIn("errors.pydantic.dev", result["error"])
        self.assertNotIn("For further information", result["error"])


@unittest.skipUnless(
    HAS_INSTRUMENT_CAPABILITIES,
    "needs a pyobs-core release with #864 (InstrumentCapabilities) and #867 "
    "(TelescopeCapability.estimate_slew_time_s) -- schema.py degrades to today's "
    "behavior without it, tested separately below",
)
class EstimateDurationInstrumentCapabilitiesTests(TestCase):
    """`estimate_duration/`'s task-dict branch must thread live `instruments` data
    into `TaskData`, not just accept and ignore it -- pyobs-core#864-867's
    InstrumentCapabilities/leaf-script consumption is useless here if this side
    never actually populates the field.
    """

    def _payload(self):
        return {
            "id": 1,
            "name": "t1",
            "script": {
                "class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript",
                "camera": "cam1",
                "telescope": "tel1",
                "configuration": {
                    "instrument_configs": [{"exposure_time": 30.0, "count": 1}],
                    "acquisition_config": {"enabled": False},
                },
            },
        }

    def test_duration_changes_with_a_matching_capability_row(self):
        from pyobs_portal.instruments.models import Instrument, TelescopeCapability

        cache.clear()
        without = schema_module.estimate_duration(self._payload())

        instrument = Instrument.objects.create(display_name="Test")
        TelescopeCapability.objects.create(
            instrument=instrument, module_name="tel1", slew_rate_deg_per_s=100.0
        )
        cache.clear()  # the instruments/cache.py accessor, not schema.py's own cache

        with_capabilities = schema_module.estimate_duration(self._payload())

        self.assertNotEqual(without["duration"], with_capabilities["duration"])


class EstimateDurationDegradesGracefullyTests(TestCase):
    """Always runs, regardless of HAS_INSTRUMENT_CAPABILITIES: the task-dict branch must return
    a real `duration`, never an `{"error": ...}`, whether or not this pyobs-core release has
    `InstrumentCapabilities` at all. Guards the exact regression #144's review caught -- an
    unguarded `from pyobs.robotic.instruments import ...` would turn every task-dict
    `estimate_duration/` call into a silent `ModuleNotFoundError` on a pyobs-core release that
    predates pyobs-core#864.
    """

    def test_task_dict_branch_returns_a_duration(self):
        payload = {
            "id": 1,
            "name": "t1",
            "script": {
                "class": "pyobs.robotic.scripts.imaging.imaging.ImagingScript",
                "camera": "cam1",
                "configuration": {
                    "instrument_configs": [{"exposure_time": 30.0, "count": 1}],
                    "acquisition_config": {"enabled": False},
                },
            },
        }
        result = schema_module.estimate_duration(payload)
        self.assertIn("duration", result, result)


class TypedChoiceSchemaTests(SimpleTestCase):
    def test_nested_choice_metadata_and_validation(self):
        from typing import Literal
        from pydantic import Field, ValidationError

        class Configuration(BaseModel):
            detector: Literal[16416, 16417] = Field(
                default=16416,
                json_schema_extra={
                    "x-pyobs-choices": [{"value": 16416, "label": "Detector α"}]
                },
            )

        class ObservationScript(BaseModel):
            configuration: Configuration

        schema = schema_module._schema_for(ObservationScript)
        field = schema["$defs"]["Configuration"]["properties"]["detector"]
        self.assertEqual(field["enum"], [16416, 16417])
        self.assertEqual(
            field["x-pyobs-choices"], [{"value": 16416, "label": "Detector α"}]
        )
        restored = ObservationScript.model_validate_json(
            '{"configuration":{"detector":16417}}'
        )
        self.assertIs(type(restored.configuration.detector), int)
        with self.assertRaises(ValidationError):
            ObservationScript.model_validate({"configuration": {"detector": "16417"}})


class TaskWritePermissionTests(TestCase):
    """Task writes need superuser or project membership; public is read-only (issue #197)."""

    def setUp(self):
        self.admin = User.objects.create_superuser("admin", "admin@example.com", "pw")
        self.alice = User.objects.create_user("alice", "alice@example.com", "pw")
        self.bob = User.objects.create_user("bob", "bob@example.com", "pw")
        self.pub = Project.objects.create(code="PUB", name="Public", public=True)
        self.priv = Project.objects.create(code="PRIV", name="Private")
        self.mine = Project.objects.create(code="MINE", name="Mine")
        self.mine.users.add(self.alice)
        self.pub.users.add(self.alice)
        self.task_mine = Task.objects.create(
            code="T-MINE", name="t", project=self.mine, duration=60, priority=1.0, script={}
        )
        self.task_pub = Task.objects.create(
            code="T-PUB", name="t", project=self.pub, duration=60, priority=1.0, script={}
        )
        self.task_priv = Task.objects.create(
            code="T-PRIV", name="t", project=self.priv, duration=60, priority=1.0, script={}
        )
        Target.objects.create(task=self.task_mine, name="X", coords={"ra": 1.0, "dec": 2.0}, type="sidereal")

    def login(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def body(self, project, code="NEW"):
        return {
            "id": code,
            "name": "n",
            "project": project,
            "duration": 60,
            "priority": 1.0,
            "script": {},
            "constraints": [],
            "merits": [],
            "target": None,
        }

    def test_member_can_create(self):
        res = self.login(self.alice).post("/api/projects/MINE/tasks/", self.body("MINE"), format="json")
        self.assertEqual(res.status_code, 201, res.content)

    def test_cannot_create_in_private_project_without_membership(self):
        res = self.login(self.alice).post("/api/projects/PRIV/tasks/", self.body("PRIV"), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Task.objects.filter(code="NEW").exists())

    def test_non_member_cannot_create_in_public_project(self):
        res = self.login(self.bob).post("/api/projects/PUB/tasks/", self.body("PUB"), format="json")
        self.assertEqual(res.status_code, 403)
        self.assertFalse(Task.objects.filter(code="NEW").exists())

    def test_url_and_body_project_must_match(self):
        res = self.login(self.alice).post("/api/projects/MINE/tasks/", self.body("PUB"), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Task.objects.filter(code="NEW").exists())

    def test_superuser_can_create_anywhere(self):
        res = self.login(self.admin).post("/api/projects/PRIV/tasks/", self.body("PRIV"), format="json")
        self.assertEqual(res.status_code, 201, res.content)

    def test_non_member_cannot_edit_public_task(self):
        res = self.login(self.bob).patch("/api/tasks/T-PUB/", {"name": "x"}, format="json")
        self.assertEqual(res.status_code, 403)
        self.task_pub.refresh_from_db()
        self.assertEqual(self.task_pub.name, "t")

    def test_non_member_can_still_read_public_task(self):
        res = self.login(self.bob).get("/api/tasks/T-PUB/")
        self.assertEqual(res.status_code, 200)

    def test_member_cannot_move_task_to_private_project(self):
        res = self.login(self.alice).patch("/api/tasks/T-MINE/", {"project": "PRIV"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.task_mine.refresh_from_db()
        self.assertEqual(self.task_mine.project_id, "MINE")

    def test_member_cannot_move_task_to_public_project_they_do_not_belong_to(self):
        self.pub.users.remove(self.alice)
        res = self.login(self.alice).patch("/api/tasks/T-MINE/", {"project": "PUB"}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_member_can_move_task_between_own_projects(self):
        res = self.login(self.alice).patch("/api/tasks/T-MINE/", {"project": "PUB"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)

    def test_patch_without_target_keeps_target(self):
        res = self.login(self.alice).patch("/api/tasks/T-MINE/", {"active": False}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(Target.objects.filter(task=self.task_mine).exists())

    def test_put_with_null_target_removes_target(self):
        res = self.login(self.alice).put("/api/tasks/T-MINE/", self.body("MINE", "T-MINE"), format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(Target.objects.filter(task=self.task_mine).exists())
