from unittest import skipUnless

from django.conf import settings
from django.templatetags.static import static
from django.test import SimpleTestCase, override_settings
from django.urls import clear_script_prefix, reverse, set_script_prefix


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
