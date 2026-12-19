"""Project allocation with hard stop (issue #251)."""

from datetime import timedelta

from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from .allocation import sync_exhaustion, usage_by_project, usage_for_project, used_hours
from .models import Allocation, Observation, ObservationState, Project, Task
from .tasks import sync_allocations

S = ObservationState
HOUR = timedelta(hours=1)


class AllocationTestCase(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.admin = User.objects.create_superuser("admin", "admin@example.com", "pw")
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        self.project = Project.objects.create(code="P", name="Project")
        self.task = self.make_task(self.project, "T1")

    @staticmethod
    def make_task(project, code):
        return Task.objects.create(code=code, name=code, project=project, duration=60, priority=1.0, script={})

    def obs(self, state, start=None, end=None, task=None):
        start = start if start is not None else self.now - 3 * HOUR
        end = end if end is not None else start + HOUR
        return Observation.objects.create(task=task or self.task, start=start, end=end, state=state)

    def allocate(self, hours, project=None):
        return Allocation.objects.create(project=project or self.project, hours=hours)

    def marker(self):
        return self.client.get("/api/last_task_update/").data["last_task_update"]

    def schedulable_codes(self):
        return {t["id"] for t in self.client.get("/api/tasks/?schedulable=true").data["results"]}


class UsageTests(AllocationTestCase):
    def test_terminal_states_count(self):
        for state in (S.COMPLETED, S.ABORTED, S.FAILED):
            self.obs(state)
        self.assertAlmostEqual(used_hours(self.project, now=self.now), 3.0)

    def test_uncounted_states(self):
        for state in (S.PENDING, S.CANCELED, S.WINDOW_EXPIRED):
            self.obs(state)
        self.assertEqual(used_hours(self.project, now=self.now), 0.0)

    def test_in_progress_counts_until_now(self):
        self.obs(S.IN_PROGRESS, start=self.now - HOUR / 2, end=self.now + HOUR / 2)
        self.assertAlmostEqual(used_hours(self.project, now=self.now), 0.5)

    def test_in_progress_capped_at_eta(self):
        # Crashed mastermind: stuck in in_progress, ETA long past.
        self.obs(S.IN_PROGRESS, start=self.now - 2 * HOUR, end=self.now - HOUR)
        self.assertAlmostEqual(used_hours(self.project, now=self.now), 1.0)

    def test_in_progress_start_in_future_is_zero(self):
        self.obs(S.IN_PROGRESS, start=self.now + HOUR, end=self.now + 2 * HOUR)
        self.assertEqual(used_hours(self.project, now=self.now), 0.0)

    def test_period_filter(self):
        allocation = Allocation.objects.create(
            project=self.project, hours=10, period_start=self.now - 2 * HOUR, period_end=self.now + HOUR
        )
        self.obs(S.COMPLETED, start=self.now - 3 * HOUR)  # before the period
        self.obs(S.COMPLETED, start=self.now - HOUR, end=self.now - HOUR / 2)
        self.assertAlmostEqual(used_hours(self.project, allocation, self.now), 0.5)

    def test_no_allocation_is_unlimited(self):
        self.obs(S.COMPLETED)
        self.assertEqual(usage_for_project(self.project, self.now), (None, 1.0, False))

    def test_zero_hours_is_exhausted(self):
        self.allocate(0)
        self.assertTrue(usage_for_project(self.project, self.now)[2])

    def test_usage_by_project_matches_single(self):
        other = Project.objects.create(code="O", name="Other")
        self.make_task(other, "T2")
        self.allocate(1)
        self.obs(S.COMPLETED)
        self.assertEqual(
            usage_by_project([self.project, other], self.now),
            {"P": usage_for_project(self.project, self.now), "O": (None, 0.0, False)},
        )


class ExhaustionTests(AllocationTestCase):
    def test_completed_observation_exhausts_project(self):
        self.allocate(1)
        running = self.obs(S.IN_PROGRESS, start=self.now - HOUR / 2, end=self.now + HOUR)
        pending = self.obs(S.PENDING, start=self.now + 2 * HOUR)
        other = Project.objects.create(code="O", name="Other")
        other_pending = self.obs(S.PENDING, start=self.now + 2 * HOUR, task=self.make_task(other, "T2"))
        before = self.marker()

        # The mastermind ends the slot at now, after the observation ran over its plan.
        running.start = self.now - 2 * HOUR
        running.end = self.now
        running.state = S.COMPLETED
        res = self.client.put(
            f"/api/observations/{running.pk}/",
            {"task": "T1", "start": running.start, "end": running.end, "state": S.COMPLETED},
            format="json",
        )
        self.assertEqual(res.status_code, 200)

        self.assertTrue(usage_for_project(self.project)[2])
        pending.refresh_from_db()
        other_pending.refresh_from_db()
        self.assertEqual(pending.state, S.CANCELED)
        self.assertEqual(other_pending.state, S.PENDING)
        self.assertGreater(self.marker(), before)
        self.assertIsNotNone(Allocation.objects.get().exhausted_at)

    def test_no_second_bump_when_already_exhausted(self):
        # Usage crossed the limit while the observation ran; the sweep already flipped the state.
        self.allocate(1)
        running = self.obs(S.IN_PROGRESS, start=self.now - 2 * HOUR, end=self.now + HOUR)
        sync_exhaustion(self.project)
        before = self.marker()
        pending = self.obs(S.PENDING, start=self.now + 2 * HOUR)

        running.state = S.COMPLETED
        running.end = self.now
        running.save()

        self.assertEqual(self.marker(), before)
        pending.refresh_from_db()
        self.assertEqual(pending.state, S.CANCELED)

    def test_raising_allocation_makes_tasks_schedulable_again(self):
        self.allocate(1)
        self.obs(S.COMPLETED, start=self.now - 3 * HOUR, end=self.now - HOUR)
        sync_exhaustion(self.project)
        self.assertNotIn("T1", self.schedulable_codes())
        before = self.marker()

        res = self.client.patch("/api/projects/P/", {"allocation_hours": 5}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.data["exhausted"])

        self.assertIsNone(Allocation.objects.get().exhausted_at)
        self.assertGreater(self.marker(), before)
        self.assertIn("T1", self.schedulable_codes())

    def test_periodic_sync_catches_stuck_observation(self):
        self.allocate(1)
        # Usage crossed the limit with no write (crash): bulk_create sends no post_save.
        Observation.objects.bulk_create(
            [Observation(task=self.task, start=self.now - 3 * HOUR, end=self.now - HOUR, state=S.IN_PROGRESS)]
        )
        pending = self.obs(S.PENDING, start=self.now + HOUR)
        before = self.marker()

        sync_allocations()
        pending.refresh_from_db()
        self.assertEqual(pending.state, S.CANCELED)
        after = self.marker()
        self.assertGreater(after, before)

        sync_allocations()
        self.assertEqual(self.marker(), after)

    def test_deleting_allocation_makes_project_unlimited(self):
        allocation = self.allocate(0)
        self.assertNotIn("T1", self.schedulable_codes())
        before = self.marker()

        allocation.delete()
        self.assertGreater(self.marker(), before)
        self.assertIn("T1", self.schedulable_codes())

    def test_deleting_task_gives_time_back(self):
        self.allocate(1)
        doomed = self.make_task(self.project, "T2")
        self.obs(S.COMPLETED, start=self.now - 3 * HOUR, end=self.now - HOUR, task=doomed)
        sync_exhaustion(self.project)
        self.assertNotIn("T1", self.schedulable_codes())
        before = self.marker()

        doomed.delete()
        self.assertIsNone(Allocation.objects.get().exhausted_at)
        self.assertGreater(self.marker(), before)
        self.assertIn("T1", self.schedulable_codes())

    def test_pending_post_for_exhausted_project_accepted_then_canceled(self):
        # Behaviour for sites whose pyobs-core does not request schedulable=true yet.
        self.allocate(0)
        sync_exhaustion(self.project)
        res = self.client.post(
            "/api/observations/",
            {"task": "T1", "start": self.now + HOUR, "end": self.now + 2 * HOUR, "state": S.PENDING},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
        sync_allocations()
        self.assertEqual(Observation.objects.get(pk=res.data["id"]).state, S.CANCELED)

    def test_in_progress_of_exhausted_project_keeps_running(self):
        self.allocate(0)
        running = self.obs(S.IN_PROGRESS, start=self.now - HOUR / 2, end=self.now + HOUR)
        sync_allocations()
        running.refresh_from_db()
        self.assertEqual(running.state, S.IN_PROGRESS)


class ApiTests(AllocationTestCase):
    def test_schedulable_omits_exhausted_projects(self):
        self.allocate(0)
        self.assertNotIn("T1", self.schedulable_codes())
        plain = {t["id"] for t in self.client.get("/api/tasks/").data["results"]}
        self.assertIn("T1", plain)

    def test_schedulable_never_returns_inactive_tasks(self):
        self.make_task(self.project, "T2")
        Task.objects.filter(pk="T2").update(active=False)
        codes = {t["id"] for t in self.client.get("/api/tasks/?schedulable=true&all=true").data["results"]}
        self.assertEqual(codes, {"T1"})

    def test_schedulable_kept_on_next_page(self):
        for i in range(150):  # PAGE_SIZE is 100
            self.make_task(self.project, f"X{i:03d}")
        res = self.client.get("/api/tasks/?schedulable=true")
        self.assertIn("schedulable=true", res.data["next"])

    def test_project_fields(self):
        self.allocate(2)
        self.obs(S.COMPLETED)
        for url in ("/api/projects/", "/api/projects/P/"):
            res = self.client.get(url)
            data = res.data["results"][0] if "results" in res.data else res.data
            self.assertEqual(
                (data["allocation_hours"], data["used_hours"], data["exhausted"]), (2.0, 1.0, False), url
            )

    def test_project_list_query_count_is_constant(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get("/api/projects/")
            return len(ctx.captured_queries)

        few = count()
        for i in range(5):
            project = Project.objects.create(code=f"Q{i}", name="q")
            self.allocate(3, project)
            self.obs(S.COMPLETED, task=self.make_task(project, f"QT{i}"))
        many = count()
        # users is a many-to-many field, one query per project is the existing cost.
        self.assertEqual(many - few, 5)

    def test_create_and_clear_allocation(self):
        res = self.client.post("/api/projects/", {"code": "N", "name": "New", "users": [], "allocation_hours": 4})
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Allocation.objects.get(project="N").hours, 4)
        res = self.client.patch("/api/projects/N/", {"allocation_hours": None}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.data["allocation_hours"])
        self.assertFalse(Allocation.objects.filter(project="N").exists())

    def test_non_superuser_cannot_set_allocation(self):
        user = User.objects.create_user("u", "u@example.com", "pw")
        self.project.users.add(user)
        client = APIClient()
        client.force_authenticate(user=user)
        res = client.patch("/api/projects/P/", {"allocation_hours": 100}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_invalid_allocation_rejected(self):
        for value in (-1, "nan", "inf"):
            res = self.client.patch("/api/projects/P/", {"allocation_hours": value}, format="json")
            self.assertEqual(res.status_code, 400, value)

    def test_member_sees_usage_non_member_does_not_see_project(self):
        self.allocate(2)
        member = User.objects.create_user("m", "m@example.com", "pw")
        self.project.users.add(member)
        stranger = User.objects.create_user("s", "s@example.com", "pw")
        for user, expected in ((member, {"P"}), (stranger, set())):
            client = APIClient()
            client.force_authenticate(user=user)
            results = client.get("/api/projects/").data["results"]
            self.assertEqual({p["code"] for p in results}, expected)
            if expected:
                self.assertEqual(results[0]["allocation_hours"], 2.0)


@override_settings(STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class AdminTests(AllocationTestCase):
    def test_project_admin_shows_usage_and_inline(self):
        self.allocate(2)
        self.obs(S.COMPLETED)
        self.client.force_login(self.admin)
        res = self.client.get("/admin/api/project/")
        self.assertContains(res, "1.0 / 2 h")
        res = self.client.get("/admin/api/project/P/change/")
        self.assertContains(res, "allocations-TOTAL_FORMS")


class ModelTests(AllocationTestCase):
    def test_one_total_per_project(self):
        self.allocate(1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.allocate(2)

    def test_period_order(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Allocation.objects.create(project=self.project, hours=1, period_start=self.now, period_end=self.now)
