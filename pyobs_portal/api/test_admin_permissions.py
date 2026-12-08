from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from pyobs_portal.api.models import Project


class AdminEndpointTests(TestCase):
    def setUp(self):
        Project.objects.create(code="p1", name="Project 1")

    def client_for(self, username, **flags):
        client = APIClient()
        client.force_authenticate(User.objects.create(username=username, **flags))
        return client

    def statuses(self, client):
        user = User.objects.create(username="other")
        new = {"code": "p2", "name": "Project 2", "users": []}
        return [
            client.get("/api/users/").status_code,
            client.get(f"/api/users/{user.pk}/").status_code,
            client.post("/api/projects/", new, format="json").status_code,
            client.patch("/api/projects/p1/", {"name": "Renamed"}, format="json").status_code,
        ]

    def test_superuser_without_staff_is_admin(self):
        # what a Keycloak login with the portal-admin role looks like
        client = self.client_for("admin", is_superuser=True, is_staff=False)
        self.assertEqual(self.statuses(client), [200, 200, 201, 200])

    def test_staff_without_superuser_is_not_admin(self):
        client = self.client_for("staff", is_staff=True)
        self.assertEqual(self.statuses(client), [403, 403, 403, 403])

    def test_normal_user_is_not_admin(self):
        client = self.client_for("user")
        self.assertEqual(self.statuses(client), [403, 403, 403, 403])
