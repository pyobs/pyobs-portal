"""Push notifications: who is told what, and the API for devices and settings. Nothing is sent, push._send is replaced."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import notifications, push
from .models import NotificationSettings, Observation, Project, PushDevice, Task

SITE = "portal.example.org"


@override_settings(FIREBASE_CREDENTIALS_FILE="/nowhere/key.json")
class Base(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("admin", "admin@example.com", "pw")
        self.member = User.objects.create_user("member", "member@example.com", "pw")
        self.other = User.objects.create_user("other", "other@example.com", "pw")
        self.project = Project.objects.create(code="PROJ", name="Project", public=True)
        self.project.users.add(self.member)
        self.task = Task.objects.create(
            code="T1", name="Target", project=self.project, duration=60, priority=1.0, script={}
        )
        for user in (self.admin, self.member, self.other):
            PushDevice.objects.create(user=user, token=f"token-{user.username}", site=SITE, site_name="My site")

    def client_of(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client


class SendingTests(Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.gone = set()
        for target, new in (("_send", self.send), ("_enqueue", push.notify)):
            patcher = patch.object(push, target, side_effect=new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def send(self, token, title, body, data):
        if token in self.gone:
            return False
        if token == "broken":
            raise RuntimeError("broken")
        self.sent.append((token, title, body, data))
        return True

    def observation(self, state="in_progress", ended=0):
        end = timezone.now() - timedelta(minutes=ended)
        return Observation.objects.create(task=self.task, state=state, start=end - timedelta(hours=1), end=end)

    def change(self, obs, state, **more):
        """As the mastermind does it."""
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client_of(self.admin).patch(
                f"/api/observations/{obs.pk}/", {"state": state, **more}, format="json"
            )
        self.assertEqual(response.status_code, 200, response.content)

    def tokens(self):
        return sorted(token for token, *_ in self.sent)

    def test_members_are_told_when_it_has_finished(self):
        obs = self.observation()
        self.change(obs, "completed")
        data = {"type": "observation", "event": "completed", "site": SITE, "observation": str(obs.pk)}
        self.assertEqual(self.sent, [("token-member", "Target: completed", "My site", data)])

    def test_failed_and_aborted_too(self):
        for state in ("failed", "aborted"):
            self.sent.clear()
            self.change(self.observation(), state)
            self.assertEqual([title for _, title, *_ in self.sent], [f"Target: {state}"])

    def test_the_reason_of_a_failure_is_told(self):
        for state in ("failed", "aborted"):
            self.sent.clear()
            self.change(self.observation(), state, failure_reason="Bad weather")
            self.assertEqual([body for _, _, body, _ in self.sent], ["My site: Bad weather"])

    def test_no_reason_for_a_completed_one(self):
        obs = self.observation()
        self.change(obs, "completed", failure_reason="Bad weather")
        self.assertEqual([body for _, _, body, _ in self.sent], ["My site"])

    def test_only_once(self):
        obs = self.observation()
        self.change(obs, "completed")
        self.change(obs, "completed")
        self.change(obs, "failed")
        self.assertEqual(len(self.sent), 1)

    def test_what_was_not_running_has_not_finished(self):
        for state in ("completed", "failed", "aborted", "canceled", "window_expired"):
            self.change(self.observation("pending"), state)
        self.change(self.observation(), "canceled")
        self.change(self.observation(), "pending")
        self.assertEqual(self.sent, [])

    def test_a_start_only_for_those_who_want_it(self):
        self.change(self.observation("pending", ended=-60), "in_progress")
        self.assertEqual(self.sent, [])
        NotificationSettings.objects.create(user=self.member, started=True)
        obs = self.observation("pending", ended=-60)
        self.change(obs, "in_progress")
        # A new estimate of the end is no second start.
        self.change(obs, "in_progress", end=(timezone.now() + timedelta(hours=3)).isoformat())
        self.assertEqual([title for _, title, *_ in self.sent], ["Target: started"])

    def test_leftovers_of_a_crash_are_old_news(self):
        self.change(self.observation(ended=61), "aborted")
        self.assertEqual(self.sent, [])
        self.change(self.observation(ended=59), "aborted")
        self.assertEqual(len(self.sent), 1)

    def test_what_is_switched_off(self):
        NotificationSettings.objects.create(user=self.member, completed=False)
        self.change(self.observation(), "completed")
        self.assertEqual(self.sent, [])
        self.change(self.observation(), "failed")
        self.assertEqual(len(self.sent), 1)

    def test_a_muted_project(self):
        NotificationSettings.objects.create(user=self.member).muted.add(self.project)
        self.change(self.observation(), "failed")
        self.assertEqual(self.sent, [])

    def test_someone_who_has_left(self):
        self.project.users.add(self.other)
        self.change(self.observation(), "failed")
        self.assertEqual(self.tokens(), ["token-member", "token-other"])
        self.sent.clear()
        self.project.users.remove(self.other)
        User.objects.filter(pk=self.member.pk).update(is_active=False)
        self.change(self.observation(), "failed")
        self.assertEqual(self.sent, [])

    def test_a_superuser_only_as_a_member(self):
        self.project.users.set([self.admin])
        self.change(self.observation(), "failed")
        self.assertEqual(self.tokens(), ["token-admin"])

    def test_a_device_that_is_gone_is_deleted_and_a_problem_stops_nobody_else(self):
        for token in ("a-gone", "broken", "z-works"):
            PushDevice.objects.create(user=self.member, token=token, site=SITE)
        self.gone = {"a-gone"}
        with self.assertLogs("pyobs_portal.api.push", "INFO") as logs:
            self.change(self.observation(), "failed")
        self.assertEqual(self.tokens(), ["token-member", "z-works"])
        left = set(PushDevice.objects.filter(user=self.member).values_list("token", flat=True))
        self.assertEqual(left, {"token-member", "broken", "z-works"})
        for secret in ("a-gone", "z-works", "token-member"):
            self.assertNotIn(secret, "".join(logs.output))

    def test_nothing_without_a_key(self):
        with override_settings(FIREBASE_CREDENTIALS_FILE=""):
            self.change(self.observation(), "failed")
        self.assertEqual(self.sent, [])


class QueueTests(Base):
    def finish(self):
        now = timezone.now()
        obs = Observation.objects.create(task=self.task, state="in_progress", start=now, end=now)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client_of(self.admin).patch(f"/api/observations/{obs.pk}/", {"state": "completed"})
        self.assertEqual(response.status_code, 200)
        obs.refresh_from_db()
        self.assertEqual(obs.state, "completed")
        return obs

    @patch("pyobs_portal.api.tasks.send_notifications.apply_async")
    def test_is_queued(self, apply_async):
        obs = self.finish()
        apply_async.assert_called_once_with((obs.pk, "completed"), retry=False, expires=3600)

    @patch("pyobs_portal.api.tasks.send_notifications.apply_async", side_effect=OSError("no broker"))
    def test_a_queue_that_is_down_does_not_matter(self, _):
        with self.assertLogs("pyobs_portal.api.push", "ERROR"):
            self.finish()

    @patch("pyobs_portal.api.tasks.send_notifications.apply_async")
    def test_a_schedule_costs_no_extra_queries(self, apply_async):
        now = timezone.now()
        with patch.object(Observation.objects, "filter", side_effect=AssertionError("asked")):
            Observation.objects.create(task=self.task, state="pending", start=now, end=now)
        apply_async.assert_not_called()

    def test_the_task_sends(self):
        from .tasks import send_notifications

        with patch.object(push, "notify") as notify:
            send_notifications(5, "failed")
        notify.assert_called_once_with(5, "failed")

    def test_the_message_for_firebase(self):
        from firebase_admin import messaging

        with patch.object(push, "_app", return_value="app"), patch.object(messaging, "send") as send:
            self.assertTrue(push._send("t", "Title", "Body", {"a": "b"}))
            message = send.call_args.args[0]
            self.assertEqual((message.token, message.data, message.notification.title), ("t", {"a": "b"}, "Title"))
            send.side_effect = messaging.UnregisteredError("gone")
            self.assertFalse(push._send("t", "Title", "Body", {}))


class ApiTests(Base):
    def register(self, user, token="new", **more):
        return self.client_of(user).post("/api/push_devices/", {"token": token, "site": SITE, **more}, format="json")

    def test_needs_an_account(self):
        for path in ("push_devices/", "push_devices/remove/"):
            self.assertIn(APIClient().post(f"/api/{path}", {"token": "x"}).status_code, (401, 403))
        self.assertIn(APIClient().get("/api/notifications/").status_code, (401, 403))

    def test_register(self):
        response = self.register(self.member, site_name="My site")
        self.assertEqual((response.status_code, response.content), (204, b""))
        self.assertEqual(self.register(self.member).status_code, 204)
        self.assertEqual(PushDevice.objects.get(token="new").user, self.member)

    def test_a_device_belongs_to_who_signed_in_last(self):
        self.register(self.member)
        self.register(self.other)
        self.assertEqual(PushDevice.objects.get(token="new").user, self.other)
        # Too late: it is not theirs any more.
        self.client_of(self.member).post("/api/push_devices/remove/", {"token": "new"})
        self.assertTrue(PushDevice.objects.filter(token="new").exists())

    def test_remove(self):
        for _ in range(2):
            response = self.client_of(self.member).post("/api/push_devices/remove/", {"token": "token-member"})
            self.assertEqual(response.status_code, 204)
        self.assertFalse(self.member.push_devices.exists())

    def test_useless_values(self):
        for data in ({"token": ""}, {"token": "x" * 513}, {"site": "a/b"}, {"site": ""}, {"site_name": "x" * 61}):
            body = {"token": "new", "site": SITE, **data}
            response = self.client_of(self.member).post("/api/push_devices/", body, format="json")
            self.assertEqual(response.status_code, 400, data)

    def test_the_oldest_devices_go(self):
        with patch.object(notifications, "MAX_DEVICES", 2):
            self.register(self.member, "one")
            self.register(self.member, "two")
        self.assertEqual(set(self.member.push_devices.values_list("token", flat=True)), {"one", "two"})
        self.assertTrue(self.other.push_devices.exists())

    def test_settings(self):
        client = self.client_of(self.member)
        expected = {
            "available": True,
            "events": {"started": False, "completed": True, "failed": True, "aborted": True},
            "projects": [{"code": "PROJ", "name": "Project", "muted": False}],
        }
        self.assertEqual(client.get("/api/notifications/").json(), expected)
        self.assertFalse(NotificationSettings.objects.exists())

        body = client.patch("/api/notifications/", {"events": {"started": True}}, format="json").json()
        self.assertEqual(body["events"], {**expected["events"], "started": True})
        body = client.patch("/api/notifications/", {"muted": ["PROJ"]}, format="json").json()
        self.assertTrue(body["projects"][0]["muted"])
        self.assertTrue(body["events"]["started"])
        body = client.patch("/api/notifications/", {"muted": []}, format="json").json()
        self.assertFalse(body["projects"][0]["muted"])
        # Nobody else's.
        self.assertFalse(self.client_of(self.other).get("/api/notifications/").json()["events"]["started"])

    def test_only_own_projects(self):
        # Public, but not a member: nothing to mute.
        client = self.client_of(self.other)
        self.assertEqual(client.get("/api/notifications/").json()["projects"], [])
        response = client.patch("/api/notifications/", {"muted": ["PROJ"]}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(NotificationSettings.objects.exists())

    def test_tells_if_it_is_switched_off(self):
        with override_settings(FIREBASE_CREDENTIALS_FILE=""):
            self.assertFalse(self.client_of(self.member).get("/api/notifications/").json()["available"])

    @override_settings(STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
    def test_the_token_is_not_in_the_admin(self):
        self.client.force_login(self.admin)
        device = self.member.push_devices.get()
        for path in ("", f"{device.pk}/change/"):
            response = self.client.get(f"/admin/api/pushdevice/{path}")
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "token-member")
