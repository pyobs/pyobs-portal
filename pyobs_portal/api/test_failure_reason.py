"""The short reason why an observation has failed."""

from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Observation, Project, Task


class FailureReasonTests(TestCase):
    def setUp(self):
        self.member = User.objects.create_user("member", "member@example.com", "pw")
        project = Project.objects.create(code="PROJ", name="Project")
        project.users.add(self.member)
        task = Task.objects.create(code="T1", name="Target", project=project, duration=60, priority=1.0, script={})
        now = timezone.now()
        self.obs = Observation.objects.create(
            task=task, state="in_progress", start=now - timedelta(hours=1), end=now
        )
        self.url = f"/api/observations/{self.obs.pk}/"
        self.client = APIClient()
        self.client.force_authenticate(user=self.member)

    def patch(self, **data):
        response = self.client.patch(self.url, data, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["failure_reason"]

    def test_is_stored_and_returned(self):
        self.assertIsNone(self.client.get(self.url).json()["failure_reason"])
        self.assertEqual(self.patch(state="failed", failure_reason="Bad weather"), "Bad weather")
        self.assertEqual(self.client.get(self.url).json()["failure_reason"], "Bad weather")

    def test_another_state_removes_it(self):
        self.patch(state="failed", failure_reason="Bad weather")
        self.assertIsNone(self.patch(state="completed"))
        # and it doesn't come back
        self.assertIsNone(self.patch(state="failed"))

    def test_an_older_pyobs_core_does_not_send_it(self):
        data = self.client.get(self.url).json()
        del data["failure_reason"]
        response = self.client.put(self.url, {**data, "state": "failed"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()["failure_reason"])
