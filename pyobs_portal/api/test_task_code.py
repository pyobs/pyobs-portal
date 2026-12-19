"""Auto-generated task codes (issue #250)."""

from unittest import mock

from django.contrib.auth.models import Group, User
from django.db import IntegrityError
from django.utils import timezone
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from . import restrictions
from .checks import check_siteid
from .models import Observation, Project, Task
from .test_restrictions import RESTRICTED, ok_constraints


def body(code=None, project="PCEB", **kwargs):
    data = {
        "name": "n",
        "project": project,
        "duration": 60,
        "priority": 1.0,
        "script": {},
        "constraints": [],
        "merits": [],
        "target": None,
    }
    if code is not None:
        data["id"] = code
    data.update(kwargs)
    return data


@override_settings(SITEID="monetn")
class TaskCodeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@example.com", "pw")
        self.admin = User.objects.create_superuser("a", "a@example.com", "pw")
        self.project = Project.objects.create(code="PCEB", name="P")
        self.project.users.add(self.user)

    def post(self, data, user=None, project="PCEB"):
        client = APIClient()
        client.force_authenticate(user=user or self.user)
        return client.post(f"/api/projects/{project}/tasks/", data, format="json")

    def counter(self, project="PCEB"):
        return Project.objects.get(pk=project).task_counter

    def test_generated_without_id(self):
        res = self.post(body())
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["id"], "monetn-pceb-001")
        self.assertEqual(self.counter(), 1)
        self.assertEqual(self.post(body()).data["id"], "monetn-pceb-002")

    def test_generated_with_empty_id(self):
        res = self.post(body(code=""))
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["id"], "monetn-pceb-001")

    @override_settings(SITEID="")
    def test_without_siteid(self):
        self.assertEqual(self.post(body()).data["id"], "pceb-001")

    def test_project_code_is_slugified(self):
        project = Project.objects.create(code="A_B.C", name="x")
        project.users.add(self.user)
        res = self.post(body(project="A_B.C"), project="A_B.C")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["id"], "monetn-a-b-c-001")

    def test_no_reuse_after_delete(self):
        self.post(body())
        Task.objects.get(pk="monetn-pceb-001").delete()
        self.assertEqual(self.post(body()).data["id"], "monetn-pceb-002")

    def test_manual_code_kept(self):
        for user in (self.user, self.admin):
            res = self.post(body(code=f"my-{user.username}"), user=user)
            self.assertEqual(res.status_code, 201, res.content)
            self.assertEqual(res.data["id"], f"my-{user.username}")
        self.assertEqual(self.counter(), 0)

    def test_duplicate_manual_code_rejected(self):
        self.post(body(code="dup"))
        res = self.post(body(code="dup"))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Task.objects.filter(pk="dup").count(), 1)

    def test_manual_code_up_to_30_chars(self):
        code = "x" * 30
        self.assertEqual(self.post(body(code=code)).status_code, 201)
        self.assertEqual(self.post(body(code=code + "y")).status_code, 400)
        task = Task.objects.get(pk=code)
        now = timezone.now()
        Observation.objects.create(task=task, start=now, end=now, state="pending")
        self.assertEqual(task.observations.count(), 1)

    def test_skips_manual_codes(self):
        self.post(body())
        self.post(body(code="monetn-pceb-002"))
        res = self.post(body())
        self.assertEqual(res.data["id"], "monetn-pceb-003")
        self.assertEqual(self.counter(), 3)

    def test_limit_of_999(self):
        Project.objects.filter(pk="PCEB").update(task_counter=998)
        self.assertEqual(self.post(body()).data["id"], "monetn-pceb-999")
        res = self.post(body())
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.counter(), 999)
        self.assertEqual(Task.objects.count(), 1)
        # Manual codes are not limited.
        self.assertEqual(self.post(body(code="manual")).status_code, 201)

    def test_counter_unchanged_on_failure(self):
        res = self.post(body(merits=[{"type": "NoSuchMerit", "params": "not a dict"}]))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.counter(), 0)
        self.assertEqual(Task.objects.count(), 0)

    def test_project_updated_at_not_bumped(self):
        before = Project.objects.get(pk="PCEB").updated_at
        self.post(body())
        self.assertEqual(Project.objects.get(pk="PCEB").updated_at, before)

    def test_retry_when_code_taken_concurrently(self):
        # The exists() check misses a row inserted by another request in between: insert fails, retry.
        Task.objects.create(code="monetn-pceb-001", name="x", project=self.project, duration=1, priority=1, script={})
        real = Task.objects.filter
        calls = {"n": 0}

        def fake_filter(*args, **kwargs):
            if kwargs.get("pk") == "monetn-pceb-001" and calls["n"] == 0:
                calls["n"] += 1
                return Task.objects.none()
            return real(*args, **kwargs)

        with mock.patch.object(Task.objects, "filter", side_effect=fake_filter):
            res = self.post(body())
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["id"], "monetn-pceb-002")

    def test_integrity_error_on_manual_code_is_400(self):
        with mock.patch.object(Task.objects, "create", side_effect=IntegrityError):
            res = self.post(body(code="manual"))
        self.assertEqual(res.status_code, 400)

    def test_changing_code_on_update_rejected(self):
        code = self.post(body()).data["id"]
        client = APIClient()
        client.force_authenticate(user=self.user)
        data = body(code="other", name="changed")
        res = client.put(f"/api/tasks/{code}/", data, format="json")
        self.assertEqual(res.status_code, 400, res.content)
        res = client.patch(f"/api/tasks/{code}/", {"id": "other"}, format="json")
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(list(Task.objects.values_list("code", flat=True)), [code])
        self.assertEqual(Task.objects.get(pk=code).name, "n")

    def test_same_code_on_update_ok(self):
        code = self.post(body()).data["id"]
        client = APIClient()
        client.force_authenticate(user=self.user)
        res = client.put(f"/api/tasks/{code}/", body(code=code, name="changed"), format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(Task.objects.get(pk=code).name, "changed")
        self.assertEqual(Task.objects.count(), 1)


@override_settings(SITEID="monetn", **RESTRICTED)
class RestrictedTaskCodeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("r", "r@example.com", "pw")
        self.free = User.objects.create_user("f", "f@example.com", "pw")
        self.free.groups.add(Group.objects.get(name=restrictions.UNRESTRICTED_GROUP))
        self.project = Project.objects.create(code="PCEB", name="P")
        self.project.users.add(self.user, self.free)

    def post(self, user, code=None):
        data = body(
            code=code,
            constraints=ok_constraints(),
            target={"class": "pyobs.robotic.scheduler.targets.SiderealTarget", "name": "X", "ra": 1.0, "dec": 2.0},
        )
        client = APIClient()
        client.force_authenticate(user=User.objects.get(pk=user.pk))
        return client.post("/api/projects/PCEB/tasks/", data, format="json")

    def test_submitted_code_ignored(self):
        res = self.post(self.user, code="mine")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["id"], "monetn-pceb-001")

    def test_existing_submitted_code_ignored_not_rejected(self):
        Task.objects.create(code="mine", name="x", project=self.project, duration=1, priority=1, script={})
        res = self.post(self.user, code="mine")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["id"], "monetn-pceb-001")

    def test_unrestricted_user_keeps_code(self):
        res = self.post(self.free, code="mine")
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data["id"], "mine")


class SiteIdCheckTests(SimpleTestCase):
    def ids(self, value):
        with override_settings(SITEID=value):
            return [m.id for m in check_siteid()]

    def test_valid(self):
        for value in ("monetn", "a", "iag-50", "x" * 10):
            self.assertEqual(self.ids(value), [], value)

    def test_unset_warns(self):
        self.assertEqual(self.ids(""), ["api.W002"])

    def test_invalid(self):
        for value in ("MONETN", "x" * 11, "mo_netn", "-monetn", "monetn-", "mo netn"):
            self.assertEqual(self.ids(value), ["api.E005"], value)


class SiteEndpointTests(TestCase):
    @override_settings(SITEID="monetn")
    def test_site_id_exposed(self):
        client = APIClient()
        client.force_authenticate(user=User.objects.create_user("u", "u@example.com", "pw"))
        self.assertEqual(client.get("/api/site/").data["site_id"], "monetn")
