import datetime
import logging

from django.conf import settings
from django.contrib.auth.models import User
from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator
from .validators import validate_finite

from pyobs.robotic.observation import ObservationState

PRIORITY_VALIDATORS = [validate_finite, MinValueValidator(0), MaxValueValidator(9999)]

log = logging.getLogger(__name__)


class Project(models.Model):
    code = models.CharField(max_length=10, primary_key=True)
    name = models.CharField(max_length=30)
    priority = models.FloatField(default=1.0, validators=PRIORITY_VALIDATORS)
    users = models.ManyToManyField(User, related_name="projects", blank=True)
    public = models.BooleanField(
        default=False,
        help_text="Public projects are accessible to every authenticated user; "
        "private projects only to their members.",
    )
    # NOTE: auto_now only bumps on a direct save() of this row -- it does NOT fire when `users`
    # membership changes (that's a through-table write, pyobs-core#848). A project's own content
    # (priority, public, ...) is covered; a pure membership change to an otherwise-unchanged
    # project is not reflected here.
    updated_at = models.DateTimeField(auto_now=True)
    # Last number used for a generated task code (issue #250). Only ever grows, so numbers are not
    # reused after a task is deleted. Bumped with a queryset update(), which leaves updated_at alone.
    task_counter = models.PositiveIntegerField(
        default=0,
        validators=[MaxValueValidator(999)],
        help_text="Last number used for a generated task code; at most 999. Reset to reuse numbers.",
    )

    class Meta:
        ordering = ["code"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(priority__gte=0, priority__lte=9999),
                name="project_priority_range",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.code})"


class Allocation(models.Model):
    """Maximum observing time for a project (issue #251). No row means unlimited.

    Only rows without a period are created for now; the period fields are there so semesters can
    be added later without a schema change. Usage is always computed from the observations
    (`allocation.py`), never stored here.
    """

    project = models.ForeignKey(Project, related_name="allocations", on_delete=models.CASCADE)
    hours = models.FloatField(validators=[validate_finite, MinValueValidator(0)])
    period_start = models.DateTimeField(null=True, blank=True, help_text="UTC, inclusive.")
    period_end = models.DateTimeField(null=True, blank=True, help_text="UTC, exclusive.")
    # Last exhausted state that sync_exhaustion() acted on, so it can tell when the state flips.
    # Not the source of truth: `exhausted` is always derived live from hours and usage.
    exhausted_at = models.DateTimeField(null=True, blank=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["project", "period_start"]
        constraints = [
            models.UniqueConstraint(
                fields=["project"],
                condition=models.Q(period_start__isnull=True, period_end__isnull=True),
                name="allocation_one_total_per_project",
            ),
            models.CheckConstraint(condition=models.Q(hours__gte=0), name="allocation_hours_positive"),
            models.CheckConstraint(
                condition=models.Q(period_start__isnull=True)
                | models.Q(period_end__isnull=True)
                | models.Q(period_start__lt=models.F("period_end")),
                name="allocation_period_order",
            ),
        ]

    def __str__(self):
        return f"{self.project.code}: {self.hours} h"


class Task(models.Model):
    # 30 = pyobs-archive Frame.REQNUM; <siteid>-<project>-NNN is at most 26 characters.
    code = models.CharField(max_length=30, primary_key=True)
    name = models.CharField(max_length=30)
    project = models.ForeignKey(Project, related_name="tasks", on_delete=models.CASCADE)
    duration = models.FloatField()
    priority = models.FloatField(validators=PRIORITY_VALIDATORS)
    script = models.JSONField()
    active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["code"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(priority__gte=0, priority__lte=9999),
                name="task_priority_range",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.code})"


class Constraint(models.Model):
    task = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name="constraints",
    )
    type = models.CharField(max_length=50)
    params = models.JSONField()

    class Meta:
        ordering = ["task", "type"]


class Merit(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="merits")
    type = models.CharField(max_length=50)
    params = models.JSONField()

    class Meta:
        ordering = ["task", "type"]


class Target(models.Model):
    task = models.OneToOneField(Task, on_delete=models.CASCADE, related_name="target")
    name = models.CharField(max_length=30)
    type = models.CharField(max_length=30)
    coords = models.JSONField()

    class Meta:
        ordering = ["task", "name"]


class Observation(models.Model):
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="observations"
    )
    start = models.DateTimeField()
    end = models.DateTimeField()
    state = models.CharField(
        max_length=15,
        choices=[(s, s) for s in ObservationState],
        default=ObservationState.PENDING,
    )
    target = models.JSONField(null=True, blank=True)
    obsnum = models.CharField(max_length=32, null=True, blank=True)
    # The scheduler's ranking value for this slot at planning time (merit times task priority times project
    # priority), as sent by pyobs-core's Observation.priority. NULL if the scheduler does not set one.
    priority = models.FloatField(null=True, blank=True)
    # Short text for the observer, as sent by pyobs-core's Observation.failure_reason. Everyone who may see the
    # observation sees it, and it is part of the push notification. Only for FAILED and ABORTED, see save().
    failure_reason = models.CharField(max_length=100, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start"]

    def save(self, *args, **kwargs):
        # E.g. a failed observation that is set to completed afterwards.
        if self.state not in (ObservationState.FAILED, ObservationState.ABORTED):
            self.failure_reason = None
        super().save(*args, **kwargs)


class Reservation(models.Model):
    """Time in which the telescope is used without the robot, e.g. for a public night.

    For planning only: pyobs-core keeps the blocked time free, but a reservation doesn't decide who is
    in control of the telescope.
    """

    start = models.DateTimeField(help_text="UTC, inclusive.")
    end = models.DateTimeField(help_text="UTC, exclusive.")
    reason = models.CharField(max_length=200)
    # Default True, since a wrong guess in this direction only costs time.
    cameras_unplugged = models.BooleanField(
        default=True,
        help_text="Cameras will be unplugged or used with other software, so they are warmed up before the start.",
    )
    created_by = models.ForeignKey(User, null=True, blank=True, editable=False, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start"]
        constraints = [
            models.CheckConstraint(condition=models.Q(start__lt=models.F("end")), name="reservation_order"),
        ]

    def __str__(self):
        return f"{self.start:%Y-%m-%d %H:%M} to {self.end:%Y-%m-%d %H:%M}: {self.reason}"

    @property
    def blocked_start(self) -> datetime.datetime:
        """Start of the time to keep free, which includes warming up the cameras if necessary."""
        if not self.cameras_unplugged:
            return self.start
        return self.start - datetime.timedelta(minutes=settings.RESERVATION_WARMUP_MINUTES)


class PushDevice(models.Model):
    """A phone with the app that gets the notifications of a user (see push.py)."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="push_devices")
    # From Firebase, one per installation of the app. Secret: never logged or sent back.
    token = models.CharField(max_length=512, unique=True)
    site = models.CharField(max_length=253)
    site_name = models.CharField(max_length=60, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"Device of {self.user.username}"


class NotificationSettings(models.Model):
    """What a user wants to be told about the observations of their projects. Without a row, the defaults apply."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="notification_settings")
    started = models.BooleanField(default=False)
    completed = models.BooleanField(default=True)
    failed = models.BooleanField(default=True)
    aborted = models.BooleanField(default=True)
    muted = models.ManyToManyField(Project, blank=True, related_name="+")

    class Meta:
        verbose_name_plural = "notification settings"

    def __str__(self) -> str:
        return f"Notifications of {self.user.username}"
