"""GET /api/status/: what the telescope is doing, for everyone with an account."""

from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from . import site_status, webadmin
from .models import Observation, Project, Reservation, Task


def module(name="roof", host="localhost", **more):
    return {"name": name, "class": "x.Y", "host": host, **more}


def state(motion="parked", name="roof", updated=1_700_000_000.5):
    return {
        "name": name, "process": name, "status": "running", "interfaces": ["IMotion", "IRoof"],
        "states": {"IMotion": {"status": motion}}, "updated": {"IMotion": updated},
    }  # fmt: skip


@override_settings(WEBADMIN_URL="", WEBADMIN_TOKEN="", RESERVATIONS_ENABLED=False)
class TelescopeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser("admin", "admin@example.com", "pw")
        self.member = User.objects.create_user("member", "member@example.com", "pw")
        self.other = User.objects.create_user("other", "other@example.com", "pw")
        self.project = Project.objects.create(code="PRIV", name="Secret project")
        self.project.users.add(self.member)
        self.task = Task.objects.create(
            code="SECRET1", name="Secret target", project=self.project, duration=60, priority=1.0, script={}
        )
        self.now = timezone.now()

    def observe(self, start=-10, end=10, state="in_progress", task=None):
        return Observation.objects.create(
            task=task or self.task, state=state, target={"name": "Secret target"},
            start=self.now + timedelta(minutes=start), end=self.now + timedelta(minutes=end),
        )  # fmt: skip

    def get(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.get("/api/status/")
        self.assertEqual(response.status_code, 200)
        return response

    def telescope(self, user):
        return self.get(user).json()["telescope"]

    def test_needs_an_account(self):
        self.assertIn(APIClient().get("/api/status/").status_code, (401, 403))

    def test_idle(self):
        body = self.get(self.other).json()
        self.assertEqual(body["telescope"], {"state": "idle"})
        self.assertEqual(body["roofs"], [])
        self.assertIn("time", body)

    def test_members_and_admins_see_the_task(self):
        self.observe()
        for user in (self.member, self.admin):
            telescope = self.telescope(user)
            self.assertEqual(telescope["state"], "observing")
            self.assertEqual(telescope["task"], {"id": "SECRET1", "name": "Secret target"})

    def test_others_only_see_that_it_observes(self):
        obs = self.observe()
        response = self.get(self.other)
        telescope = response.json()["telescope"]
        self.assertEqual(set(telescope), {"state", "until", "task"})
        self.assertEqual((telescope["state"], telescope["task"]), ("observing", None))
        text = response.content.decode()
        for secret in ("Secret", "SECRET1", "PRIV", f'"{obs.pk}"', f":{obs.pk},"):
            self.assertNotIn(secret, text)

    def test_a_public_project_is_seen_by_everyone(self):
        Project.objects.filter(pk=self.project.pk).update(public=True)
        self.observe()
        self.assertEqual(self.telescope(self.other)["task"]["id"], "SECRET1")

    def test_an_observation_left_in_progress_does_not_count(self):
        self.observe(start=-100_000, end=-99_000)
        self.observe(start=5, end=15)
        self.assertEqual(self.telescope(self.admin), {"state": "idle"})

    def test_an_observation_may_take_longer_than_estimated(self):
        obs = self.observe(start=-60, end=-29)
        telescope = self.telescope(self.other)
        self.assertEqual(telescope["state"], "observing")
        self.assertLess(parse_datetime(telescope["until"]), self.now)
        Observation.objects.filter(pk=obs.pk).update(end=self.now - timedelta(minutes=31))
        self.assertEqual(self.telescope(self.other), {"state": "idle"})

    def test_a_finished_observation_ends_at_once(self):
        self.observe(start=-60, end=-1, state="completed")
        self.assertEqual(self.telescope(self.other), {"state": "idle"})

    def test_other_states_do_not_count(self):
        for value in ("pending", "completed", "failed", "aborted", "canceled"):
            self.observe(state=value)
        self.assertEqual(self.telescope(self.admin), {"state": "idle"})

    def test_reserved(self):
        Reservation.objects.create(
            start=self.now - timedelta(hours=1), end=self.now + timedelta(hours=1), reason="Private visit"
        )
        self.assertEqual(self.telescope(self.other), {"state": "idle"})
        with override_settings(RESERVATIONS_ENABLED=True):
            telescope = self.telescope(self.other)
            self.assertEqual(set(telescope), {"state", "until"})
            self.assertEqual(telescope["state"], "reserved")
            # What really happens comes first.
            self.observe()
            self.assertEqual(self.telescope(self.other)["state"], "observing")


@override_settings(WEBADMIN_URL="https://webadmin.example.org/", WEBADMIN_TOKEN="tok")
class RoofTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        # What web-admin answers: modules, states by host. An exception is raised instead.
        self.modules = [module(interfaces=["IMotion", "IRoof"]), module("camera", "cam", interfaces=["ICamera"])]
        self.states = {"localhost": [state()]}
        self.asked = []
        patcher = patch("pyobs_portal.api.webadmin.requests.get", side_effect=self.answer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, url, headers, timeout, params=None):
        self.assertEqual(headers, {"X-Hub-Token": "tok"})
        self.assertEqual(timeout, 5)
        self.asked.append(params["host"] if params else "classes")
        value = self.states.get(params["host"]) if params else self.modules
        if isinstance(value, Exception):
            raise value
        return Mock(json=Mock(return_value={"modules": value}))

    def later(self):
        """After the short cache has run out."""
        cache.delete(site_status._ROOFS_KEY)

    def much_later(self):
        self.later()
        cache.delete(webadmin._CACHE_KEY)
        known = cache.get(site_status._PLACES_KEY)
        cache.set(site_status._PLACES_KEY, {**known, "at": known["at"] - 3600})

    def states_of_roofs(self):
        found = site_status.roofs()
        return None if found is None else [(r["name"], r["state"]) for r in found]

    def test_reads_the_roof_and_asks_only_its_host(self):
        (roof,) = site_status.roofs()
        self.assertEqual((roof["name"], roof["state"]), ("roof", "closed"))
        self.assertEqual(roof["updated"].timestamp(), 1_700_000_000.5)
        self.assertEqual(self.asked, ["classes", "localhost"])

    def test_every_motion(self):
        expected = {
            "parked": "closed", "positioned": "open", "idle": "open", "tracking": "open", "slewing": "moving",
            "parking": "moving", "initializing": "moving", "error": "error", "unknown": "unknown", "new": "unknown",
        }  # fmt: skip
        for motion, text in expected.items():
            self.states["localhost"] = [state(motion)]
            self.later()
            self.assertEqual(self.states_of_roofs(), [("roof", text)], motion)

    def test_is_cached(self):
        site_status.roofs()
        site_status.roofs()
        self.assertEqual(len(self.asked), 2)
        self.later()
        site_status.roofs()
        # The roof is not looked for again each time.
        self.assertEqual(self.asked, ["classes", "localhost", "localhost"])

    def test_a_roof_that_does_not_answer_is_unknown(self):
        stopped = {"name": "roof", "process": "roof", "status": "stopped"}
        for answer in ([stopped], [], [{**state(), "states": None}], "nonsense", requests.Timeout("slow")):
            self.states["localhost"] = answer
            self.later()
            self.assertEqual(self.states_of_roofs(), [("roof", "unknown")], answer)

    def test_a_useless_time_is_left_out(self):
        for updated in (None, "x", float("nan"), 1e30):
            self.states["localhost"] = [state(updated=updated)]
            self.later()
            self.assertIsNone(site_status.roofs()[0]["updated"], updated)

    def test_no_roof_asks_nobody(self):
        self.modules = [module("camera", interfaces=["ICamera"])]
        self.assertEqual(self.states_of_roofs(), [])
        self.assertEqual(self.asked, ["classes"])

    def test_a_web_admin_without_interfaces_is_asked_host_by_host(self):
        self.modules = [module(), module("camera", "cam")]
        self.states = {"localhost": [state("positioned")], "cam": requests.ConnectionError("down")}
        self.assertEqual(self.states_of_roofs(), [("roof", "open")])
        self.assertEqual(self.asked, ["classes", "cam", "localhost"])

    def test_web_admin_down(self):
        self.modules = requests.ConnectionError("refused")
        self.assertIsNone(site_status.roofs())
        self.assertIsNone(site_status.roofs())
        self.assertEqual(self.asked, ["classes"])

    def test_web_admin_goes_down_later(self):
        site_status.roofs()
        self.modules = self.states["localhost"] = requests.ConnectionError("refused")
        self.much_later()
        self.assertEqual(self.states_of_roofs(), [("roof", "unknown")])

    def test_a_failure_is_not_kept_for_the_script_builder(self):
        self.modules = requests.Timeout("slow")
        site_status.roofs()
        self.assertIs(cache.get(webadmin._CACHE_KEY, "nothing"), "nothing")

    def test_no_web_admin(self):
        for settings in ({"WEBADMIN_URL": ""}, {"WEBADMIN_TOKEN": ""}):
            with override_settings(**settings):
                self.assertEqual(site_status.roofs(), [])
        self.assertEqual(self.asked, [])
