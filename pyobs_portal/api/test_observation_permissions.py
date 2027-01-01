"""Observations may only be written by superusers and members of the project; public only grants read."""

from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Observation, Project, Task


class ObservationWriteTests(TestCase):
    def setUp(self):
        self.member = User.objects.create_user("member")
        self.other = User.objects.create_user("other")
        self.admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.now = timezone.now()
        self.obs = {}
        for code, public in (("PUB", True), ("PRIV", False)):
            project = Project.objects.create(code=code, name=code, public=public)
            project.users.add(self.member)
            task = Task.objects.create(
                code=f"T-{code}", name="t", project=project, duration=60, priority=1, script={}
            )
            self.obs[code] = Observation.objects.create(
                task=task, start=self.now, end=self.now + timedelta(hours=1), state="pending"
            )
        own = Project.objects.create(code="OWN", name="OWN")
        own.users.add(self.other)
        task = Task.objects.create(code="T-OWN", name="t", project=own, duration=60, priority=1, script={})
        self.obs["OWN"] = Observation.objects.create(
            task=task, start=self.now, end=self.now + timedelta(hours=1), state="pending"
        )

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def body(self, code, **kwargs):
        return {
            "task": f"T-{code}",
            "start": self.now.isoformat(),
            "end": (self.now + timedelta(hours=1)).isoformat(),
            "state": "pending",
            **kwargs,
        }

    def url(self, code):
        return f"/api/observations/{self.obs[code].pk}/"

    def state(self, code):
        self.obs[code].refresh_from_db()
        return self.obs[code].state

    def test_non_member_can_read_public(self):
        self.assertEqual(self.client_for(self.other).get(self.url("PUB")).status_code, 200)

    def test_non_member_cannot_update(self):
        client = self.client_for(self.other)
        for code, status in (("PUB", 403), ("PRIV", 404)):
            self.assertEqual(client.patch(self.url(code), {"state": "failed"}, format="json").status_code, status)
            self.assertEqual(
                client.put(self.url(code), self.body(code, state="failed"), format="json").status_code, status
            )
            self.assertEqual(self.state(code), "pending")

    def test_non_member_cannot_take_over_by_changing_the_task(self):
        res = self.client_for(self.other).patch(self.url("PUB"), {"task": "T-OWN"}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_cannot_move_own_observation_to_other_project(self):
        client = self.client_for(self.other)
        self.assertEqual(client.patch(self.url("OWN"), {"task": "T-PUB"}, format="json").status_code, 403)
        self.assertEqual(client.patch(self.url("OWN"), {"task": "T-PRIV"}, format="json").status_code, 400)

    def test_non_member_cannot_create(self):
        client = self.client_for(self.other)
        for code, status in (("PUB", 403), ("PRIV", 400)):
            self.assertEqual(client.post("/api/observations/", self.body(code), format="json").status_code, status)
        # one foreign observation in a list refuses the whole list
        res = client.post("/api/observations/", [self.body("OWN"), self.body("PUB")], format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(Observation.objects.count(), 3)

    def test_private_task_looks_like_an_unknown_one(self):
        client = self.client_for(self.other)
        private = client.post("/api/observations/", self.body("PRIV"), format="json").json()
        unknown = client.post("/api/observations/", self.body("NONE"), format="json").json()
        self.assertEqual(str(private).replace("T-PRIV", "X"), str(unknown).replace("T-NONE", "X"))

    def test_bulk_cancel_leaves_public_projects_alone(self):
        after = (self.now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
        res = self.client_for(self.other).get("/api/cancel_observations/", {"after": after})
        self.assertEqual(res.status_code, 200)
        self.assertEqual([self.state(c) for c in ("PUB", "PRIV", "OWN")], ["pending", "pending", "canceled"])

    def test_member_and_superuser_can_write(self):
        for user in (self.member, self.admin):
            client = self.client_for(user)
            for code in ("PUB", "PRIV"):
                # like pyobs-core: a list for the schedule, PUT for a state
                res = client.post("/api/observations/", [self.body(code)], format="json")
                self.assertEqual(res.status_code, 201, res.content)
                res = client.put(self.url(code), self.body(code, state="in_progress"), format="json")
                self.assertEqual(res.status_code, 200, res.content)
