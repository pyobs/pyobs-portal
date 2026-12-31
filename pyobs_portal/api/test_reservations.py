import datetime

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from pyobs_portal.api.models import Reservation
from pyobs_portal.api.permissions import RESERVATIONS_GROUP
from pyobs_portal.authentication.keycloak import resolve_user

URL = "/api/reservations/"


@override_settings(RESERVATIONS_ENABLED=True, RESERVATION_WARMUP_MINUTES=45)
class ReservationTests(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.manager = User.objects.create(username="manager")
        self.manager.groups.add(Group.objects.create(name=RESERVATIONS_GROUP))
        self.client = self.client_for(self.manager)

    @staticmethod
    def client_for(user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def at(self, hours):
        return self.now + datetime.timedelta(hours=hours)

    def data(self, start=1, end=3, **kwargs):
        return {
            "start": self.at(start).isoformat(),
            "end": self.at(end).isoformat(),
            "reason": "Public night",
            **kwargs,
        }

    def create(self, start=1, end=3, **kwargs):
        return Reservation.objects.create(
            start=self.at(start), end=self.at(end), reason="Students", **kwargs
        )

    def post(self, *args, **kwargs):
        return self.client.post(URL, self.data(*args, **kwargs), format="json")

    def test_create_assumes_unplugged_cameras_and_blocks_the_warmup(self):
        response = self.post()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["cameras_unplugged"])
        self.assertEqual(
            parse_datetime(response.data["blocked_start"]), self.at(1) - datetime.timedelta(minutes=45)
        )
        self.assertEqual(parse_datetime(response.data["blocked_end"]), self.at(3))
        self.assertEqual(Reservation.objects.get().created_by, self.manager)

    def test_says_who_made_it_and_nobody_can_change_that(self):
        response = self.post(created_by="somebody")
        self.assertEqual(response.data["created_by"], "manager")
        admin = User.objects.create(username="admin", is_superuser=True)
        url = f"{URL}{response.data['id']}/"
        response = self.client_for(admin).patch(url, {"reason": "Other", "created_by": "admin"}, format="json")
        self.assertEqual((response.data["reason"], response.data["created_by"]), ("Other", "manager"))
        self.manager.delete()
        self.assertIsNone(self.client_for(admin).get(url).data["created_by"])

    def test_no_warmup_if_cameras_stay_connected(self):
        response = self.post(cameras_unplugged=False)
        self.assertEqual(response.data["blocked_start"], response.data["start"])

    def test_list_has_current_and_future_reservations_only(self):
        self.create(-5, -4)
        current, future = self.create(-1, 1), self.create(2, 3)
        self.assertEqual([r["id"] for r in self.client.get(URL).data["results"]], [current.pk, future.pk])
        self.assertEqual(self.client.get(URL, {"all": "true"}).data["count"], 3)

    def test_rejects_invalid_times(self):
        self.assertIn("end", self.post(3, 1).data)
        self.assertIn("end", self.post(1, 1).data)
        self.assertIn("end", self.post(-3, -1).data)
        self.assertEqual(self.client.post(URL, self.data(start=1) | {"start": None}, format="json").status_code, 400)
        self.assertFalse(Reservation.objects.exists())

    def test_rejects_overlap_but_not_adjacent_reservations(self):
        self.create(1, 3)
        self.assertEqual(self.post(2, 4).status_code, 400)
        self.assertEqual(self.post(0.5, 5).status_code, 400)
        # its warm-up time is within the first one
        self.assertEqual(self.post(3, 4).status_code, 201)

    def test_change_and_delete(self):
        reservation = self.create(1, 3)
        url = f"{URL}{reservation.pk}/"
        response = self.client.patch(url, {"end": self.at(2).isoformat()}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.patch(url, {"end": self.at(0).isoformat()}, format="json").status_code, 400)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.get(URL).data["count"], 0)

    def test_running_reservation_can_be_ended(self):
        reservation = self.create(-1, 3)
        response = self.client.patch(
            f"{URL}{reservation.pk}/", {"end": self.at(-0.5).isoformat()}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_only_managers_and_admins_may_write(self):
        reservation = self.create()
        url = f"{URL}{reservation.pk}/"
        user = self.client_for(User.objects.create(username="user"))
        self.assertEqual(user.get(URL).status_code, 200)
        self.assertEqual(user.get(url).status_code, 200)
        self.assertEqual(user.post(URL, self.data(5, 6), format="json").status_code, 403)
        self.assertEqual(user.patch(url, {"reason": "x"}, format="json").status_code, 403)
        self.assertEqual(user.delete(url).status_code, 403)
        self.assertFalse(user.get("/api/me/").data["can_manage_reservations"])

        admin = self.client_for(User.objects.create(username="admin", is_superuser=True))
        self.assertEqual(admin.post(URL, self.data(5, 6), format="json").status_code, 201)
        self.assertTrue(self.client.get("/api/me/").data["can_manage_reservations"])

    def test_managers_are_no_admins(self):
        self.assertEqual(self.client.get("/api/users/").status_code, 403)

    def test_anonymous_sees_nothing(self):
        self.assertIn(APIClient().get(URL).status_code, (401, 403))

    def test_disabled_is_empty_and_read_only(self):
        reservation = self.create()
        admin = self.client_for(User.objects.create(username="admin", is_superuser=True))
        with override_settings(RESERVATIONS_ENABLED=False):
            response = admin.get(URL)
            self.assertEqual((response.status_code, response.data["count"]), (200, 0))
            self.assertEqual(admin.get(f"{URL}{reservation.pk}/").status_code, 404)
            self.assertEqual(admin.post(URL, self.data(5, 6), format="json").status_code, 403)
            self.assertFalse(admin.get("/api/me/").data["can_manage_reservations"])

    def test_database_rejects_wrong_order(self):
        with self.assertRaises(IntegrityError):
            self.create(3, 1)


class ReservationRoleTests(TestCase):
    CLAIMS = {"sub": "sub-res", "preferred_username": "someone"}

    def resolve(self, roles=(), **claims):
        client = settings.PYOBS_AUTH["CLIENT_ID"]
        return resolve_user({**self.CLAIMS, "resource_access": {client: {"roles": list(roles)}}, **claims})

    def is_manager(self, user):
        return user.groups.filter(name=RESERVATIONS_GROUP).exists()

    def test_role_is_synced_and_revoked(self):
        user = self.resolve(["portal-reservations"])
        self.assertTrue(self.is_manager(user))
        self.assertFalse(user.is_superuser)
        self.assertFalse(self.is_manager(self.resolve()))

    def test_token_of_another_client_changes_nothing(self):
        self.resolve(["portal-reservations"])
        self.assertTrue(self.is_manager(self.resolve(azp="another-client")))
