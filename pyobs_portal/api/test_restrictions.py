"""Restricted users (issue #198)."""

import importlib
import logging
import unittest

import astropy.units as u
from django.apps import apps as django_apps
from django.contrib.auth.models import Group, User
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

import pyobs.robotic.scheduler.constraints as constraints_module
import pyobs.robotic.scheduler.merits as merits_module
from pyobs.robotic.scheduler.constraints import Constraint as CoreConstraint
from pyobs.robotic.scheduler.merits import Merit as CoreMerit
from pyobs.utils.time import Time

from pyobs_portal.authentication.keycloak import resolve_user

from . import restrictions
from .checks import check_restricted_constraints
from .models import Constraint, Merit, Project, Target, Task
from .schema import _subclasses

C = "pyobs.robotic.scheduler.constraints."
M = "pyobs.robotic.scheduler.merits."

GLOBALS = [
    {"class": C + "MoonSeparationConstraint", "min_distance": 30},
    {"class": C + "SolarElevationConstraint", "min_elevation": -90, "max_elevation": -18},
    {"class": C + "AirmassConstraint", "max_airmass": 2.0},
]
RESTRICTED = dict(RESTRICTIONS_ENABLED=True, RESTRICTED_CONSTRAINTS=GLOBALS, RESTRICTED_MAX_PRIORITY=1.0)


def ok_constraints():
    return [dict(c) for c in GLOBALS]


class CoreMetadataTests(SimpleTestCase):
    def test_globals_have_stricter_fields(self):
        for typ, model in restrictions.parse_constraint(GLOBALS[0]), restrictions.parse_constraint(GLOBALS[2]):
            self.assertTrue(model.stricter_fields(), typ)

    def test_merit_defaults(self):
        classes = _subclasses(merits_module, CoreMerit)
        allowed = {name for name, cls in classes.items() if restrictions.merit_allowed_by_default(cls)}
        self.assertNotIn("RandomMerit", allowed)
        self.assertIn("ConstantMerit", allowed)
        self.assertIn("PerNightMerit", allowed)
        self.assertTrue(set(_subclasses(constraints_module, CoreConstraint)))

    def test_api_and_stored_forms_parse_alike(self):
        a = restrictions.parse_constraint({"class": C + "AirmassConstraint", "max_airmass": 1.5})
        b = restrictions.parse_constraint({"type": "AirmassConstraint", "params": {"max_airmass": 1.5}})
        self.assertEqual(a, b)


@override_settings(**RESTRICTED)
class ConstraintCheckTests(SimpleTestCase):
    def check(self, constraints):
        return restrictions.check_constraints(constraints)

    def test_equal_to_globals_passes(self):
        self.assertEqual(self.check(ok_constraints()), [])

    def test_tighter_passes(self):
        c = ok_constraints()
        c[0]["min_distance"] = 45
        c[1]["max_elevation"] = -20
        c[1]["min_elevation"] = -60
        c[2]["max_airmass"] = 1.5
        self.assertEqual(self.check(c), [])

    def test_looser_fails(self):
        c = ok_constraints()
        c[2]["max_airmass"] = 2.5
        errors = self.check(c)
        self.assertEqual(len(errors), 1)
        self.assertIn("AirmassConstraint.max_airmass=2.5 is looser", errors[0])
        self.assertIn("<= 2", errors[0])

    def test_min_rule(self):
        c = ok_constraints()
        c[0]["min_distance"] = 10
        self.assertIn("must be >= 30", self.check(c)[0])

    def test_missing_global_fails(self):
        errors = self.check(ok_constraints()[:2])
        self.assertEqual(len(errors), 1)
        self.assertIn("Missing required constraint AirmassConstraint (max_airmass <= 2)", errors[0])

    def test_omitted_field_takes_class_default(self):
        # SolarElevationConstraint.max_elevation defaults to -18, equal to the global.
        c = ok_constraints()
        c[1] = {"class": C + "SolarElevationConstraint"}
        self.assertEqual(self.check(c), [])

    def test_one_strict_instance_covers_a_looser_extra(self):
        c = ok_constraints() + [{"class": C + "AirmassConstraint", "max_airmass": 3.0}]
        self.assertEqual(self.check(c), [])

    def test_extra_known_types_allowed(self):
        now = Time.now()
        c = ok_constraints() + [
            {"class": C + "MoonIlluminationConstraint", "max_phase": 0.5},
            {"class": C + "TimeConstraint", "start": now.isot, "end": (now + 1 * u.day).isot},
            {"class": C + "TimeOfDayConstraint", "windows": [{"start": "20:00", "end": "23:00"}]},
        ]
        self.assertEqual(self.check(c), [])

    def test_unknown_type_fails(self):
        errors = self.check(ok_constraints() + [{"class": C + "NoSuchConstraint"}])
        self.assertEqual(len(errors), 1)
        self.assertIn("Invalid constraint", errors[0])

    def test_typo_in_field_fails(self):
        errors = self.check(ok_constraints() + [{"class": C + "AirmassConstraint", "max_airmas": 1.0}])
        self.assertEqual(len(errors), 1)

    def test_direction_is_gone(self):
        c = ok_constraints()
        c[1]["direction"] = "both"
        self.assertTrue(self.check(c))

    def test_time_constraint_global(self):
        start = Time("2030-01-01T00:00:00")
        end = Time("2030-02-01T00:00:00")
        glob = [{"class": C + "TimeConstraint", "start": start.isot, "end": end.isot}]
        with override_settings(RESTRICTED_CONSTRAINTS=glob):
            inside = [{"class": C + "TimeConstraint", "start": (start + 1 * u.day).isot, "end": (end - 1 * u.day).isot}]
            self.assertEqual(self.check(inside), [])
            outside = [{"class": C + "TimeConstraint", "start": (start - 1 * u.day).isot, "end": end.isot}]
            self.assertIn("TimeConstraint.start", self.check(outside)[0])

    def test_two_globals_of_same_type(self):
        glob = [
            {"class": C + "AirmassConstraint", "max_airmass": 2.0},
            {"class": C + "AirmassConstraint", "max_airmass": 1.5},
        ]
        with override_settings(RESTRICTED_CONSTRAINTS=glob):
            self.assertEqual(self.check([{"class": C + "AirmassConstraint", "max_airmass": 1.5}]), [])
            self.assertEqual(len(self.check([{"class": C + "AirmassConstraint", "max_airmass": 1.8}])), 1)


class MeritCheckTests(SimpleTestCase):
    def test_constant_merit_bounded(self):
        self.assertEqual(restrictions.check_merits([{"class": M + "ConstantMerit", "merit": 1.0}]), [])
        self.assertEqual(restrictions.check_merits([{"class": M + "ConstantMerit", "merit": 0.5}]), [])
        errors = restrictions.check_merits([{"class": M + "ConstantMerit", "merit": 5}])
        self.assertIn("ConstantMerit can raise the task's merit by a factor of up to 5 (must be <= 1)", errors[0])

    def test_random_merit_forbidden(self):
        errors = restrictions.check_merits([{"class": M + "RandomMerit"}])
        self.assertIn("RandomMerit can raise", errors[0])
        self.assertEqual(restrictions.check_merits([{"class": M + "RandomMerit", "std": 0}]), [])

    def test_free_merits(self):
        merits = [{"class": M + "PerNightMerit", "count": 1}, {"class": M + "IntervalMerit", "interval": 3600}]
        self.assertEqual(restrictions.check_merits(merits), [])

    def test_unknown_merit(self):
        self.assertEqual(len(restrictions.check_merits([{"class": M + "NoSuchMerit"}])), 1)


class SystemCheckTests(SimpleTestCase):
    def ids(self, globals_):
        with override_settings(RESTRICTIONS_ENABLED=True, RESTRICTED_CONSTRAINTS=globals_):
            return [m.id for m in check_restricted_constraints()]

    def test_valid_globals(self):
        self.assertEqual(self.ids(GLOBALS), [])

    def test_disabled(self):
        with override_settings(RESTRICTIONS_ENABLED=False, RESTRICTED_CONSTRAINTS=[{"class": "x.Nope"}]):
            self.assertEqual(check_restricted_constraints(), [])

    def test_unparsable(self):
        self.assertEqual(self.ids([{"class": C + "AirmassConstraint", "max_airmas": 2}]), ["api.E001"])

    def test_no_rule(self):
        self.assertEqual(self.ids([{"class": C + "TimeOfDayConstraint"}]), ["api.E002"])

    def test_time_constraint_without_start_end(self):
        self.assertEqual(self.ids([{"class": C + "TimeConstraint"}]), ["api.E003"])

    def test_time_constraint_expired(self):
        glob = [{"class": C + "TimeConstraint", "start": "2020-01-01T00:00:00", "end": "2020-02-01T00:00:00"}]
        self.assertEqual(self.ids(glob), ["api.W001"])


class SettingsFallbackTests(SimpleTestCase):
    def test_falls_back_to_default_constraints(self):
        import os
        from unittest.mock import patch

        import pyobs_portal.settings as settings_module

        env = {"DEFAULT_CONSTRAINTS": '[{"class": "x.AirmassConstraint"}]'}
        with patch.dict(os.environ, env):
            os.environ.pop("RESTRICTED_CONSTRAINTS", None)
            reloaded = importlib.reload(settings_module)
            try:
                self.assertEqual(reloaded.RESTRICTED_CONSTRAINTS, reloaded.DEFAULT_CONSTRAINTS)
            finally:
                importlib.reload(settings_module)


class IsRestrictedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@example.com", "pw")
        self.admin = User.objects.create_superuser("a", "a@example.com", "pw")

    def fresh(self, user):
        return User.objects.get(pk=user.pk)

    @override_settings(RESTRICTIONS_ENABLED=False)
    def test_disabled(self):
        self.assertFalse(restrictions.is_restricted(self.fresh(self.user)))

    @override_settings(RESTRICTIONS_ENABLED=True)
    def test_default_restricted(self):
        self.assertTrue(restrictions.is_restricted(self.fresh(self.user)))

    @override_settings(RESTRICTIONS_ENABLED=True)
    def test_superuser(self):
        self.assertFalse(restrictions.is_restricted(self.fresh(self.admin)))

    @override_settings(RESTRICTIONS_ENABLED=True)
    def test_unrestricted_group(self):
        self.user.groups.add(Group.objects.get(name=restrictions.UNRESTRICTED_GROUP))
        self.assertFalse(restrictions.is_restricted(self.fresh(self.user)))


class KeycloakGroupSyncTests(TestCase):
    GROUP = "/pyobs-portal-test-unrestricted"

    def in_group(self, user):
        return user.groups.filter(name=restrictions.UNRESTRICTED_GROUP).exists()

    @override_settings(KEYCLOAK_UNRESTRICTED_GROUP=GROUP)
    def test_added_and_removed(self):
        user = resolve_user({"sub": "s1", "email": "s1@example.org", "groups": ["/x", self.GROUP]})
        self.assertTrue(self.in_group(user))
        user = resolve_user({"sub": "s1", "email": "s1@example.org", "groups": ["/x"]})
        self.assertFalse(self.in_group(user))

    @override_settings(KEYCLOAK_UNRESTRICTED_GROUP=GROUP)
    def test_subgroup_path_does_not_match(self):
        user = resolve_user({"sub": "s2", "email": "s2@example.org", "groups": [self.GROUP + "/child"]})
        self.assertFalse(self.in_group(user))

    @override_settings(KEYCLOAK_UNRESTRICTED_GROUP="")
    def test_not_configured_leaves_membership(self):
        user = resolve_user({"sub": "s3", "email": "s3@example.org", "groups": []})
        user.groups.add(Group.objects.get(name=restrictions.UNRESTRICTED_GROUP))
        user = resolve_user({"sub": "s3", "email": "s3@example.org", "groups": []})
        self.assertTrue(self.in_group(user))


@override_settings(**RESTRICTED)
class RestrictedApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("r", "r@example.com", "pw")
        self.free = User.objects.create_user("f", "f@example.com", "pw")
        self.free.groups.add(Group.objects.get(name=restrictions.UNRESTRICTED_GROUP))
        self.project = Project.objects.create(code="P", name="P")
        self.project.users.add(self.user, self.free)
        # A stored task that breaks the rules (no constraints at all).
        self.bad = Task.objects.create(code="BAD", name="b", project=self.project, duration=60, priority=1.0, script={})
        Target.objects.create(task=self.bad, name="X", type="sidereal", coords={"ra": 1.0, "dec": 2.0})

    def login(self, user):
        client = APIClient()
        client.force_authenticate(user=User.objects.get(pk=user.pk))
        return client

    def body(self, code="NEW", **kwargs):
        data = {
            "id": code,
            "name": "n",
            "project": "P",
            "duration": 60,
            "priority": 1.0,
            "script": {},
            "constraints": ok_constraints(),
            "merits": [],
            "target": {"class": "pyobs.robotic.scheduler.targets.SiderealTarget", "name": "X", "ra": 1.0, "dec": 2.0},
        }
        data.update(kwargs)
        return data

    def post(self, user, data):
        return self.login(user).post("/api/projects/P/tasks/", data, format="json")

    def test_valid_task_created(self):
        res = self.post(self.user, self.body())
        self.assertEqual(res.status_code, 201, res.content)

    def test_looser_constraint_rejected(self):
        c = ok_constraints()
        c[2]["max_airmass"] = 3.0
        res = self.post(self.user, self.body(constraints=c))
        self.assertEqual(res.status_code, 400)
        self.assertIn("constraints", res.json())

    def test_missing_target_rejected(self):
        res = self.post(self.user, self.body(target=None))
        self.assertEqual(res.status_code, 400)
        self.assertIn("target", res.json())

    def test_priority_capped(self):
        res = self.post(self.user, self.body(priority=2.0))
        self.assertEqual(res.status_code, 400)
        self.assertIn("priority", res.json())

    def test_forbidden_merit_rejected(self):
        res = self.post(self.user, self.body(merits=[{"class": M + "RandomMerit"}]))
        self.assertEqual(res.status_code, 400)
        self.assertIn("merits", res.json())

    def test_missing_class_is_400(self):
        res = self.post(self.user, self.body(merits=[{"merit": 1.0}]))
        self.assertEqual(res.status_code, 400)

    def test_unrestricted_user_may_loosen(self):
        c = ok_constraints()
        c[2]["max_airmass"] = 3.0
        res = self.post(self.free, self.body(constraints=c, priority=5.0, target=None))
        self.assertEqual(res.status_code, 201, res.content)

    def test_patch_uses_stored_rows(self):
        # Stored task has no constraints, so a PATCH of the name is checked against that.
        res = self.login(self.user).patch("/api/tasks/BAD/", {"name": "x"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("constraints", res.json())

    def test_patch_constraints_only(self):
        res = self.login(self.user).patch("/api/tasks/BAD/", {"constraints": ok_constraints()}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(Target.objects.filter(task=self.bad).exists())

    def test_deactivating_rule_breaking_task_allowed(self):
        res = self.login(self.user).patch("/api/tasks/BAD/", {"active": False}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        res = self.login(self.user).patch("/api/tasks/BAD/", {"active": True}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_unrestricted_save_of_same_task(self):
        res = self.login(self.free).patch("/api/tasks/BAD/", {"name": "x"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)

    def test_site_and_me(self):
        site = self.login(self.user).get("/api/site/").json()
        self.assertEqual(len(site["restrictions"]["global_constraints"]), 3)
        self.assertEqual(site["restrictions"]["max_priority"], 1.0)
        self.assertEqual(site["restrictions"]["max_merit"], 1.0)
        self.assertTrue(self.login(self.user).get("/api/me/").json()["restricted"])
        self.assertIsNone(self.login(self.free).get("/api/site/").json()["restrictions"])
        self.assertFalse(self.login(self.free).get("/api/me/").json()["restricted"])

    def test_schema_carries_stricter_metadata(self):
        schemas = self.login(self.user).get("/api/schema/constraints/").json()
        self.assertEqual(schemas["AirmassConstraint"]["properties"]["max_airmass"]["x-pyobs-stricter"], "lower")
        self.assertIn("TimeOfDayConstraint", schemas)

    def test_schema_endpoints_filtered(self):
        merits = self.login(self.user).get("/api/schema/merits/").json()
        self.assertNotIn("RandomMerit", merits)
        self.assertIn("ConstantMerit", merits)
        self.assertIn("RandomMerit", self.login(self.free).get("/api/schema/merits/").json())

    @override_settings(SITE_LATITUDE=51.5, SITE_LONGITUDE=9.9)
    def test_merit_plot_rejects(self):
        res = self.login(self.user).post("/api/merit_plot/", self.body(constraints=[]), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("constraints", res.json())


class StripDirectionMigrationTests(TestCase):
    def test_strips_and_logs(self):
        project = Project.objects.create(code="M", name="M")
        task = Task.objects.create(code="T", name="t", project=project, duration=60, priority=1.0, script={})
        both = Constraint.objects.create(
            task=task, type="SolarElevationConstraint", params={"max_elevation": -18, "direction": "both"}
        )
        rising = Constraint.objects.create(
            task=task, type="SolarElevationConstraint", params={"max_elevation": -12, "direction": "rising"}
        )
        other = Merit.objects.create(task=task, type="ConstantMerit", params={"merit": 1.0})

        module = importlib.import_module("pyobs_portal.api.migrations.0013_strip_solar_elevation_direction")
        with self.assertLogs(module.log, logging.WARNING) as logs:
            module.strip_direction(django_apps, None)

        both.refresh_from_db()
        rising.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(both.params, {"max_elevation": -18})
        self.assertEqual(rising.params, {"max_elevation": -12})
        self.assertEqual(other.params, {"merit": 1.0})
        self.assertEqual(len(logs.records), 1)
        self.assertIn("rising", logs.output[0])


class _OptionalLimits:
    """Stand-in for a constraint with optional limits (None = no limit)."""

    def __init__(self, min_value=None, max_value=None):
        self.min_value = min_value
        self.max_value = max_value

    @staticmethod
    def stricter_fields():
        return {"min_value": "higher", "max_value": "lower"}


class OptionalLimitTests(SimpleTestCase):
    """None in a stricter field means "no limit" (optional SolarElevationConstraint sides)."""

    def looser(self, submitted, glob):
        return restrictions._looser("X", submitted, glob)

    def test_submitted_none_is_looser_than_a_bound(self):
        errors = self.looser(_OptionalLimits(max_value=None), _OptionalLimits(max_value=-18))
        self.assertEqual(len(errors), 1)
        self.assertIn("X.max_value=no limit is looser", errors[0])
        self.assertEqual(len(self.looser(_OptionalLimits(min_value=None), _OptionalLimits(min_value=10))), 1)

    def test_global_none_accepts_anything(self):
        self.assertEqual(self.looser(_OptionalLimits(min_value=None), _OptionalLimits(min_value=None)), [])
        self.assertEqual(self.looser(_OptionalLimits(min_value=-50), _OptionalLimits(min_value=None)), [])

    def test_both_set_still_compared(self):
        self.assertEqual(self.looser(_OptionalLimits(max_value=-20), _OptionalLimits(max_value=-18)), [])
        self.assertEqual(len(self.looser(_OptionalLimits(max_value=-10), _OptionalLimits(max_value=-18))), 1)

    def test_bounds_text_skips_unlimited(self):
        self.assertEqual(restrictions._bounds_text(_OptionalLimits(max_value=-18)), "max_value <= -18")


def _solar_limits_optional():
    from pyobs.robotic.scheduler.constraints import SolarElevationConstraint

    try:
        return SolarElevationConstraint(max_elevation=None).max_elevation is None
    except Exception:
        return False


@unittest.skipUnless(_solar_limits_optional(), "pyobs-core without optional SolarElevationConstraint limits")
@override_settings(**RESTRICTED)
class OptionalSolarLimitTests(SimpleTestCase):
    """Real SolarElevationConstraint with None limits (pyobs-core#1129)."""

    def test_global_min_minus_90_is_no_limit(self):
        # GLOBALS has min_elevation=-90, normalised to None by core: any submitted min passes.
        c = ok_constraints()
        c[1] = {"class": C + "SolarElevationConstraint", "max_elevation": -18}
        self.assertEqual(restrictions.check_constraints(c), [])

    def test_submitted_without_max_is_rejected(self):
        c = ok_constraints()
        c[1] = {"class": C + "SolarElevationConstraint", "max_elevation": None}
        errors = restrictions.check_constraints(c)
        self.assertEqual(len(errors), 1)
        self.assertIn("max_elevation=no limit is looser", errors[0])

    def test_missing_text_omits_unlimited_side(self):
        errors = restrictions.check_constraints([dict(GLOBALS[0]), dict(GLOBALS[2])])
        self.assertIn("Missing required constraint SolarElevationConstraint (max_elevation <= -18)", errors[0])


# ── Allowed scripts (RESTRICTED_SCRIPTS) ────────────────────────────────────

S = "pyobs.robotic.scripts."
IMAGING = S + "imaging.imaging.ImagingScript"
IMAGING_SHORT = S + "imaging.ImagingScript"
IMAGING_ODD = S + "imaging.transitimaging.ImagingScript"  # imports fine, but is not a known spelling
TRANSIT = S + "imaging.transitimaging.TransitImagingScript"
SEQ = S + "control.sequential.SequentialRunner"
COND = S + "control.conditional.ConditionalRunner"
CASES = S + "control.cases.CasesRunner"
CALL = S + "utils.callmodule.CallModuleScript"
LOG = S + "utils.log.LogScript"
RESTRICTED_SCRIPT_SETTINGS = dict(RESTRICTIONS_ENABLED=True, RESTRICTED_SCRIPTS=[IMAGING, SEQ, COND, CASES])


def node(cls, **kwargs):
    return {"class": cls, **kwargs}


class ScriptCheckTests(SimpleTestCase):
    def check(self, script, allowed=(IMAGING, SEQ, COND, CASES)):
        with override_settings(RESTRICTED_SCRIPTS=list(allowed)):
            return restrictions.check_script(script)

    def test_none_is_unrestricted(self):
        with override_settings(RESTRICTED_SCRIPTS=None):
            self.assertEqual(restrictions.check_script(node(CALL)), [])
            self.assertEqual(restrictions.check_script({}), [])
            self.assertIsNone(restrictions.allowed_scripts())

    def test_empty_list_allows_nothing(self):
        self.assertEqual(len(self.check(node(IMAGING), allowed=[])), 1)
        self.assertEqual(len(self.check({}, allowed=[])), 1)

    def test_invalid_setting_allows_nothing(self):
        with override_settings(RESTRICTED_SCRIPTS="nope"):
            self.assertEqual(len(restrictions.check_script(node(IMAGING))), 1)

    def test_allowed_class_passes(self):
        self.assertEqual(self.check(node(IMAGING)), [])

    def test_other_class_fails_with_name(self):
        errors = self.check(node(CALL))
        self.assertEqual(len(errors), 1)
        self.assertIn(CALL, errors[0])

    def test_subclass_is_not_allowed(self):
        self.assertEqual(len(self.check(node(TRANSIT))), 1)

    def test_alias_of_allowed_class_passes(self):
        self.assertEqual(self.check(node(IMAGING_SHORT)), [])

    def test_setting_may_use_alias(self):
        self.assertEqual(self.check(node(IMAGING), allowed=[IMAGING_SHORT]), [])

    def test_unusual_import_path_fails(self):
        self.assertEqual(len(self.check(node(IMAGING_ODD))), 1)

    def test_missing_class_or_non_dict(self):
        for script in ({}, None, [], "x", {"class": ""}, {"class": 5}):
            self.assertEqual(len(self.check(script)), 1, script)

    def test_submitted_names_are_never_imported(self):
        from unittest.mock import patch

        with patch("pyobs_portal.api.schema.get_class_from_string") as importer:
            self.check(node("os.system"))
            self.check(node(SEQ, scripts=[node("subprocess.Popen")]))
        importer.assert_not_called()

    def test_unresolvable_entries_are_ignored(self):
        self.assertEqual(len(self.check(node(IMAGING), allowed=["no.Such", S + "script.Script"])), 1)

    def test_nested_allowed(self):
        self.assertEqual(self.check(node(SEQ, scripts=[node(IMAGING), node(SEQ, scripts=[node(IMAGING)])])), [])

    def test_nested_disallowed_child_has_path(self):
        errors = self.check(node(SEQ, scripts=[node(IMAGING), node(CALL)]))
        self.assertEqual(len(errors), 1)
        self.assertIn("script.scripts[1].class", errors[0])
        self.assertIn(CALL, errors[0])

    def test_disallowed_parent_with_allowed_children(self):
        errors = self.check(node(S + "control.parallel.ParallelRunner", scripts=[node(IMAGING)]))
        self.assertEqual(len(errors), 1)

    def test_nested_in_conditional_and_cases(self):
        cond = node(COND, true=node(IMAGING), false=node(CALL))
        self.assertIn("script.false.class", self.check(cond)[0])
        self.assertEqual(self.check(node(COND, true=node(IMAGING), false=None)), [])
        cases = node(CASES, cases={"a": node(IMAGING), "b": node(SEQ, scripts=[node(CALL)])})
        errors = self.check(cases)
        self.assertEqual(len(errors), 1)
        self.assertIn("script.cases.b.scripts[0].class", errors[0])

    def test_nested_alias_passes(self):
        self.assertEqual(self.check(node(SEQ, scripts=[node(IMAGING_SHORT)])), [])

    def test_nested_without_class_fails(self):
        self.assertEqual(len(self.check(node(SEQ, scripts=[{}]))), 1)
        self.assertEqual(len(self.check(node(SEQ, scripts=["x"]))), 1)

    def test_provider_nodes_are_not_scripts(self):
        provider = node("pyobs.robotic.utils.exptime.ConstantExposureTime", exposure_time=1.0)
        script = node(IMAGING, exposure_time=provider)
        self.assertEqual(self.check(script), [])

    def test_providers_hold_no_scripts(self):
        # Provider classes are not walked, which is only safe while none has a script field.
        from pyobs.robotic.scripts.script import Script

        from .schema import _PROVIDER_SCAN_PACKAGES, _polymorphic_field_base, _scan_concrete_subclasses

        for base, package in _PROVIDER_SCAN_PACKAGES.items():
            classes, _ = _scan_concrete_subclasses(package, base)
            for cls in classes:
                for name, info in cls.model_fields.items():
                    classified = _polymorphic_field_base(info.annotation)
                    self.assertFalse(classified and issubclass(classified[1], Script), f"{cls.__name__}.{name}")


class ScriptTreeFilterTests(SimpleTestCase):
    def filtered(self, allowed):
        from . import schema

        with override_settings(RESTRICTED_SCRIPTS=allowed):
            return restrictions.filter_script_tree(schema.script_tree())

    def leaves(self, tree, found=None):
        found = [] if found is None else found
        for key, value in tree.items():
            if key.startswith("$"):
                continue
            if "class" in value and "schema" in value:
                found.append(value["class"])
            else:
                self.leaves(value, found)
        return found

    def test_only_allowed_leaves_and_empty_folders_pruned(self):
        tree = self.filtered([IMAGING, LOG])
        self.assertEqual(sorted(self.leaves(tree)), sorted([S + "imaging.imaging.ImagingScript", S + "utils.log.LogScript"]))
        self.assertEqual(sorted(k for k in tree if not k.startswith("$")), ["imaging", "utils"])

    def test_polymorphic_script_candidates_filtered_providers_kept(self):
        from . import schema

        full = schema.script_tree()["$polymorphic"]
        tree = self.filtered([IMAGING])
        script_key = "pyobs.robotic.scripts.script.Script"
        self.assertEqual([c["class"] for c in tree["$polymorphic"][script_key]["candidates"]], [IMAGING])
        for key, entry in full.items():
            if key != script_key:
                self.assertEqual(tree["$polymorphic"][key], entry)

    def test_aliases_kept(self):
        from . import schema

        self.assertEqual(self.filtered([IMAGING])["$aliases"], schema.script_tree()["$aliases"])

    def test_empty_list(self):
        tree = self.filtered([])
        self.assertEqual(self.leaves(tree), [])
        self.assertEqual(tree["$polymorphic"]["pyobs.robotic.scripts.script.Script"]["candidates"], [])

    def test_none_returns_tree_as_is(self):
        from . import schema

        with override_settings(RESTRICTED_SCRIPTS=None):
            tree = schema.script_tree()
            self.assertIs(restrictions.filter_script_tree(tree), tree)


@override_settings(**RESTRICTED, **{k: v for k, v in RESTRICTED_SCRIPT_SETTINGS.items() if k != "RESTRICTIONS_ENABLED"})
class RestrictedScriptApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("r", "r@example.com", "pw")
        self.free = User.objects.create_user("f", "f@example.com", "pw")
        self.free.groups.add(Group.objects.get(name=restrictions.UNRESTRICTED_GROUP))
        self.admin = User.objects.create_superuser("a", "a@example.com", "pw")
        self.project = Project.objects.create(code="P", name="P")
        self.project.users.add(self.user, self.free)
        self.good = self.task("GOOD", node(IMAGING))
        self.bad = self.task("BAD", node(CALL))

    def task(self, code, script):
        task = Task.objects.create(code=code, name=code, project=self.project, duration=60, priority=1.0, script=script)
        Target.objects.create(task=task, name="X", type="sidereal", coords={"ra": 1.0, "dec": 2.0})
        for c in ok_constraints():
            typ = c["class"].split(".")[-1]
            Constraint.objects.create(task=task, type=typ, params={k: v for k, v in c.items() if k != "class"})
        return task

    def login(self, user):
        client = APIClient()
        client.force_authenticate(user=User.objects.get(pk=user.pk))
        return client

    def body(self, script, code="NEW"):
        return {
            "id": code,
            "name": "n",
            "project": "P",
            "duration": 60,
            "priority": 1.0,
            "script": script,
            "constraints": ok_constraints(),
            "merits": [],
            "target": {"class": "pyobs.robotic.scheduler.targets.SiderealTarget", "name": "X", "ra": 1.0, "dec": 2.0},
        }

    def post(self, user, script, code="NEW"):
        return self.login(user).post("/api/projects/P/tasks/", self.body(script, code), format="json")

    def patch(self, user, code, data):
        return self.login(user).patch(f"/api/tasks/{code}/", data, format="json")

    def test_create_allowed(self):
        self.assertEqual(self.post(self.user, node(IMAGING)).status_code, 201)

    def test_create_disallowed(self):
        res = self.post(self.user, node(CALL))
        self.assertEqual(res.status_code, 400)
        self.assertIn("script", res.json())

    def test_create_nested_disallowed(self):
        res = self.post(self.user, node(SEQ, scripts=[node(IMAGING), node(CALL)]))
        self.assertEqual(res.status_code, 400)
        self.assertIn("scripts[1]", res.json()["script"][0])

    def test_put_disallowed(self):
        res = self.login(self.user).put("/api/tasks/GOOD/", self.body(node(CALL), "GOOD"), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("script", res.json())

    def test_patch_new_disallowed_script(self):
        self.assertEqual(self.patch(self.user, "GOOD", {"script": node(CALL)}).status_code, 400)

    def test_patch_without_script_checks_stored_script(self):
        for data in ({"priority": 0.5}, {"active": True}):
            res = self.patch(self.user, "BAD", data)
            self.assertEqual(res.status_code, 400, data)
            self.assertIn("script", res.json())
        self.assertEqual(self.patch(self.user, "GOOD", {"priority": 0.5}).status_code, 200)

    def test_deactivate_always_allowed(self):
        self.assertEqual(self.patch(self.user, "BAD", {"active": False}).status_code, 200)

    def test_unrestricted_may_use_any_script(self):
        self.assertEqual(self.post(self.free, node(CALL)).status_code, 201)
        self.assertEqual(self.post(self.admin, node(CALL), "NEW2").status_code, 201)

    def test_none_does_not_restrict(self):
        with override_settings(RESTRICTED_SCRIPTS=None):
            self.assertEqual(self.post(self.user, node(CALL)).status_code, 201)

    def test_empty_list_blocks_everything(self):
        with override_settings(RESTRICTED_SCRIPTS=[]):
            self.assertEqual(self.post(self.user, node(IMAGING)).status_code, 400)

    def test_site_config(self):
        res = self.login(self.user).get("/api/site/").json()
        self.assertEqual(res["restrictions"]["allowed_scripts"], sorted([IMAGING, SEQ, COND, CASES]))
        with override_settings(RESTRICTED_SCRIPTS=None):
            res = self.login(self.user).get("/api/site/").json()
            self.assertIsNone(res["restrictions"]["allowed_scripts"])
        self.assertIsNone(self.login(self.free).get("/api/site/").json()["restrictions"])

    def leaves(self, tree, found=None):
        found = [] if found is None else found
        for key, value in tree.items():
            if key.startswith("$"):
                continue
            if "class" in value and "schema" in value:
                found.append(value["class"])
            else:
                self.leaves(value, found)
        return found

    def test_schema_endpoint_filtered_and_cache_not_polluted(self):
        from django.core.cache import cache

        cache.clear()
        restricted = self.login(self.user).get("/api/schema/scripts/").json()
        self.assertEqual(sorted(self.leaves(restricted)), sorted(c for c in [IMAGING, SEQ, COND, CASES]))
        free = self.login(self.free).get("/api/schema/scripts/").json()
        self.assertIn(CALL, self.leaves(free))
        again = self.login(self.user).get("/api/schema/scripts/").json()
        self.assertNotIn(CALL, self.leaves(again))

    def test_validate_script_reports_nested_class(self):
        script = node(SEQ, scripts=[node(IMAGING), node(CALL)])
        res = self.login(self.user).post("/api/validate_script/", script, format="json").json()
        self.assertFalse(res["valid"])
        self.assertEqual(res["errors"][0]["loc"], ["scripts", 1, "class"])
        res = self.login(self.free).post("/api/validate_script/", node(LOG, expression="True"), format="json").json()
        self.assertTrue(res["valid"])


class ScriptSystemCheckTests(SimpleTestCase):
    def ids(self, value, enabled=True):
        from .checks import check_restricted_scripts

        with override_settings(RESTRICTIONS_ENABLED=enabled, RESTRICTED_SCRIPTS=value):
            return [m.id for m in check_restricted_scripts()]

    def test_valid(self):
        self.assertEqual(self.ids([IMAGING, SEQ]), [])

    def test_not_a_list(self):
        self.assertEqual(self.ids("x"), ["api.E006"])
        self.assertEqual(self.ids([1]), ["api.E006"])

    def test_unknown_entry_and_non_scripts(self):
        self.assertEqual(self.ids(["no.Such"]), ["api.W003"])
        self.assertEqual(self.ids([S + "script.Script"]), ["api.W003"])
        self.assertEqual(self.ids(["pyobs.utils.time.Time"]), ["api.W003"])

    def test_empty_list(self):
        self.assertEqual(self.ids([]), ["api.W004"])

    def test_not_set(self):
        self.assertEqual(self.ids(None), ["api.W006"])

    def test_disabled(self):
        self.assertEqual(self.ids(None, enabled=False), [])
        self.assertEqual(self.ids("x", enabled=False), [])


class ScriptSettingsTests(SimpleTestCase):
    def reload(self, env):
        import os
        from unittest.mock import patch

        import pyobs_portal.settings as settings_module

        with patch.dict(os.environ, env):
            if "RESTRICTED_SCRIPTS" not in env:
                os.environ.pop("RESTRICTED_SCRIPTS", None)
            reloaded = importlib.reload(settings_module)
        try:
            return reloaded.RESTRICTED_SCRIPTS
        finally:
            importlib.reload(settings_module)

    def test_env_json_list(self):
        self.assertEqual(self.reload({"RESTRICTED_SCRIPTS": '["a.B"]'}), ["a.B"])

    def test_unset_is_none(self):
        self.assertIsNone(self.reload({}))
