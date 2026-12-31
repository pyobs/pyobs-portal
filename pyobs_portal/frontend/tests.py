import os
import subprocess
import sys
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.templatetags.static import static
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import clear_script_prefix, reverse, set_script_prefix


@skipUnless(settings.FRONTEND_ENABLED, "frontend not enabled")
@override_settings(PYOBS_AUTH={**settings.PYOBS_AUTH, "PASSWORD_LOGIN": True})
class LoginNextTests(TestCase):
    def test_login_only_redirects_to_local_targets(self) -> None:
        User.objects.create_user("someone", password="testpass")
        for next_url, expected in [
            ("/tasks/?page=2&q=a", "/tasks/?page=2&q=a"),
            ("", "/"),
            ("https://evil.example.org/", "/"),
            ("//evil.example.org/", "/"),
            ("/\\evil.example.org/", "/"),
        ]:
            with self.subTest(next_url):
                response = self.client.post(
                    reverse("frontend:login"),
                    {"username": "someone", "password": "testpass", "next": next_url},
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], expected)


@skipUnless(settings.FRONTEND_ENABLED, "frontend not enabled")
@override_settings(
    RESERVATIONS_ENABLED=True,
    RESERVATION_WARMUP_MINUTES=45.0,
    STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}},
)
class ReservationsPageTests(TestCase):
    def test_only_managers_see_the_form(self) -> None:
        user = User.objects.create_user("someone")
        self.client.force_login(user)
        response = self.client.get(reverse("frontend:reservations"))
        self.assertContains(response, "reservations-table")
        self.assertNotContains(response, "reservation-form")

        user.groups.add(Group.objects.create(name="reservations"))
        response = self.client.get(reverse("frontend:reservations"))
        self.assertContains(response, "reservation-form")
        self.assertContains(response, "(45 min before the start")

    def test_requires_login(self) -> None:
        self.assertEqual(self.client.get(reverse("frontend:reservations")).status_code, 302)

    def test_link_and_page_only_if_enabled(self) -> None:
        self.client.force_login(User.objects.create_user("someone"))
        url = reverse("frontend:reservations")
        self.assertContains(self.client.get(reverse("frontend:dashboard")), f'href="{url}"')
        with override_settings(RESERVATIONS_ENABLED=False):
            self.assertNotContains(self.client.get(reverse("frontend:dashboard")), f'href="{url}"')
            self.assertEqual(self.client.get(url).status_code, 404)


@skipUnless(settings.FRONTEND_ENABLED, "frontend not enabled")
class UrlPrefixTests(SimpleTestCase):
    """The portal can be served below a sub-path (URL_PREFIX -> FORCE_SCRIPT_NAME)."""

    def tearDown(self) -> None:
        clear_script_prefix()

    def test_reverse_has_no_prefix_by_default(self) -> None:
        self.assertEqual(reverse("frontend:dashboard"), "/")
        self.assertEqual(reverse("frontend:task_new"), "/tasks/new/")

    def test_reverse_includes_prefix(self) -> None:
        # what Django does at startup / per request when FORCE_SCRIPT_NAME is set
        set_script_prefix("/portal")
        self.assertEqual(reverse("frontend:dashboard"), "/portal/")
        self.assertEqual(reverse("frontend:task_new"), "/portal/tasks/new/")

    def test_favicon_redirect_includes_prefix(self) -> None:
        set_script_prefix("/portal")
        storages = {"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}}
        with override_settings(STATIC_URL="static/", STORAGES=storages):
            self.assertEqual(static("img/favicon.ico"), "/portal/static/img/favicon.ico")
            response = self.client.get("/favicon.ico")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/portal/static/img/favicon.ico")


class UrlPrefixSettingsTests(SimpleTestCase):
    """STATIC_URL must carry the prefix itself: under gunicorn the storage reads it before any
    request has set the script prefix, so a relative value would stay unprefixed."""

    def _static_url(self, prefix: str) -> str:
        code = "from django.conf import settings; print(settings.STATIC_URL)"
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "pyobs_portal.settings",
            "URL_PREFIX": prefix,
            "ENABLE_FRONTEND": "1",
        }
        result = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True, cwd=settings.BASE_DIR
        )
        return result.stdout.strip().splitlines()[-1]

    def test_static_url_has_prefix(self) -> None:
        self.assertEqual(self._static_url("portal"), "/portal/static/")

    def test_static_url_without_prefix(self) -> None:
        self.assertEqual(self._static_url(""), "/static/")
