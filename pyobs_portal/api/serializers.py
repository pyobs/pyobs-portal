import inspect
import math
import re

from django.conf import settings
from django.contrib.auth.models import User
from django.utils import timezone
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework.validators import UniqueValidator
from rest_framework.exceptions import PermissionDenied, ValidationError
from astropy.coordinates import Angle
import astropy.units as u

import pyobs.robotic.scheduler.targets as _targets_module
from pyobs.robotic.scheduler.targets.target import Target as _TargetModel

from . import archive
from .allocation import usage_for_project
from .restrictions import NOT_CHECKED, check_task, is_restricted
from .models import Allocation, Task, Observation, Merit, Constraint, Project, Reservation, Target


def _target_type_to_class() -> dict[str, str]:
    """Map lowercase type key (e.g. "sidereal") to the real pyobs target class name."""
    return {
        name.replace("Target", "").lower(): name
        for name, obj in inspect.getmembers(_targets_module)
        if inspect.isclass(obj) and issubclass(obj, _TargetModel) and obj is not _TargetModel
    }


TARGET_TYPE_TO_CLASS = _target_type_to_class()


class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = User
        fields = ("id", "username", "email", "is_superuser", "password")

    def create(self, validated_data):
        password = validated_data.pop("password", None)
        user = User(**validated_data)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save()
        return user

    def update(self, instance, validated_data):
        password = validated_data.pop("password", None)
        user = super().update(instance, validated_data)
        if password:
            user.set_password(password)
            user.save()
        return user


class ConstraintSerializer(serializers.ModelSerializer):
    class Meta:
        model = Constraint
        fields = "__all__"

    def to_internal_value(self, data):
        if not isinstance(data, dict) or "class" not in data:
            raise ValidationError('Missing "class".')
        params = dict(data)
        typ = str(params.pop("class")).split(".")[-1]
        return {"type": typ, "params": params}

    def to_representation(self, instance):
        repr = {"class": "pyobs.robotic.scheduler.constraints." + instance.type}
        repr.update(**instance.params)
        return repr


class MeritSerializer(serializers.ModelSerializer):
    class Meta:
        model = Merit
        fields = "__all__"

    def to_internal_value(self, data):
        if not isinstance(data, dict) or "class" not in data:
            raise ValidationError('Missing "class".')
        params = dict(data)
        typ = str(params.pop("class")).split(".")[-1]
        return {"type": typ, "params": params}

    def to_representation(self, instance):
        repr = {"class": "pyobs.robotic.scheduler.merits." + instance.type}
        repr.update(**instance.params)
        return repr


class ObservationSerializer(serializers.ModelSerializer):
    archive_url = serializers.SerializerMethodField()

    class Meta:
        model = Observation
        fields = [
            "id",
            "task",
            "start",
            "end",
            "state",
            "target",
            "obsnum",
            "priority",
            "failure_reason",
            "archive_url",
        ]

    def get_archive_url(self, obs: Observation) -> str | None:
        return archive.archive_url(obs)

    def validate(self, attrs):
        """Writes need superuser or membership in the task's project (public only grants read)."""
        request = self.context.get("request")
        if request is None or request.user.is_superuser:
            return attrs
        user = request.user

        new_task = attrs.get("task")
        if new_task is not None:
            project = new_task.project
            # Hide tasks of private projects the user cannot even see, like an unknown one.
            if not (project.public or project.users.filter(pk=user.pk).exists()):
                raise ValidationError({"task": [f'Invalid pk "{new_task.pk}" - object does not exist.']})
        for task in (new_task, self.instance.task if isinstance(self.instance, Observation) else None):
            if task is not None and not task.project.users.filter(pk=user.pk).exists():
                raise PermissionDenied(
                    f"You are not a member of project {task.project_id}; public projects are read-only."
                )
        return attrs


_UNSET = object()


class ProjectSerializer(serializers.ModelSerializer):
    users = serializers.SlugRelatedField(many=True, slug_field="username", queryset=User.objects.all())
    # Maximum observing time in hours, null = unlimited (issue #251). Read back together with the
    # computed used_hours and exhausted in to_representation(). Pass a {code: Usage} dict as
    # context["usage"] to avoid one usage query per project in lists.
    allocation_hours = serializers.FloatField(allow_null=True, required=False, min_value=0, write_only=True)

    class Meta:
        model = Project
        fields = "__all__"

    def validate_allocation_hours(self, value):
        if value is not None and not math.isfinite(value):
            raise ValidationError("Must be a finite number.")
        return value

    def to_representation(self, instance):
        data = super().to_representation(instance)
        usage = (self.context.get("usage") or {}).get(instance.pk)
        hours, used, exhausted = usage if usage is not None else usage_for_project(instance)
        data.update(allocation_hours=hours, used_hours=round(used, 2), exhausted=exhausted)
        return data

    def create(self, validated_data):
        hours = validated_data.pop("allocation_hours", _UNSET)
        with transaction.atomic():
            project = super().create(validated_data)
            self._set_allocation(project, hours)
        return project

    def update(self, instance, validated_data):
        hours = validated_data.pop("allocation_hours", _UNSET)
        with transaction.atomic():
            project = super().update(instance, validated_data)
            self._set_allocation(project, hours)
        return project

    @staticmethod
    def _set_allocation(project: Project, hours) -> None:
        """Upsert or delete the project's allocation without period (signals bump the marker)."""
        if hours is _UNSET:
            return
        total = Allocation.objects.filter(project=project, period_start__isnull=True, period_end__isnull=True)
        if hours is None:
            for allocation in total:
                allocation.delete()
            return
        allocation = total.first() or Allocation(project=project)
        if allocation.pk is None or allocation.hours != hours:
            allocation.hours = hours
            allocation.save()


class TargetSerializer(serializers.ModelSerializer):
    class Meta:
        model = Target
        fields = ["name", "type", "coords"]

    def to_internal_value(self, data):
        if data is None:
            return None
        data = dict(data)  # don't mutate input
        klass = data.pop("class", "")
        name = data.pop("name")
        # extract type from class name
        typ = klass.split(".")[-1].replace("Target", "").lower()
        # parse hms/dms strings for sidereal targets
        if typ == "sidereal":
            if isinstance(data.get("ra"), str):
                data["ra"] = Angle(data["ra"], unit=u.hourangle).deg
            if isinstance(data.get("dec"), str):
                data["dec"] = Angle(data["dec"], unit=u.deg).deg
        # DynamicTarget: keep picker as nested object
        elif typ == "dynamic":
            coords = {k: v for k, v in data.items() if k != "picker"}
            if "picker" in data:
                coords["picker"] = data["picker"]
            return super().to_internal_value({"name": name, "type": typ, "coords": coords})
        # everything else goes into coords
        return super().to_internal_value({"name": name, "type": typ, "coords": data})

    def to_representation(self, instance):
        class_name = TARGET_TYPE_TO_CLASS.get(instance.type, f"{instance.type.capitalize()}Target")
        data = {
            "class": f"pyobs.robotic.scheduler.targets.{class_name}",
            "name": instance.name,
        }
        # DynamicTarget: preserve picker as nested object
        if instance.type == "dynamic" and "picker" in instance.coords:
            data["picker"] = instance.coords["picker"]
            coords = {k: v for k, v in instance.coords.items() if k != "picker"}
            data.update(coords)
        else:
            data.update(instance.coords)
        return data


MAX_GENERATED_TASKS = 999


def _next_task_code(project: Project) -> str:
    """Next free generated code, <SITEID>-<project>-NNN (issue #250).

    Must run inside a transaction: the project row is locked while the counter is bumped. The counter
    only grows, so numbers are not reused after a delete; numbers already taken by manual codes are
    skipped. A queryset update() is used on purpose, it leaves Project.updated_at (and with it the
    last-task-update marker pyobs-core polls) alone.
    """
    locked = Project.objects.select_for_update().get(pk=project.pk)
    prefix = f"{settings.SITEID}-" if settings.SITEID else ""
    prefix += re.sub(r"[^a-z0-9-]", "-", project.code.lower()) + "-"
    n = locked.task_counter
    while True:
        n += 1
        if n > MAX_GENERATED_TASKS:
            raise ValidationError(
                {"project": [f"Limit of {MAX_GENERATED_TASKS} generated task codes reached for project {project.code}."]}
            )
        code = f"{prefix}{n:03d}"
        if not Task.objects.filter(pk=code).exists():
            break
    Project.objects.filter(pk=project.pk).update(task_counter=n)
    return code


class TaskSerializer(serializers.ModelSerializer):
    code = serializers.CharField(
        max_length=30,
        required=False,
        allow_blank=True,
        validators=[UniqueValidator(queryset=Task.objects.all())],
    )
    constraints = ConstraintSerializer(many=True)
    merits = MeritSerializer(many=True)
    target = TargetSerializer(allow_null=True)
    project = serializers.SlugRelatedField(slug_field="code", queryset=Project.objects.all())

    class Meta:
        model = Task
        fields = "__all__"

    def to_internal_value(self, data):
        if "class" in data:
            del data["class"]
        if "id" in data:
            data["code"] = data.pop("id")
        if "code" in data:
            if self.instance is not None:
                # The code is the primary key: changing it would insert a copy of the task.
                if str(data["code"]).strip() != self.instance.pk:
                    raise ValidationError({"id": ["The task code cannot be changed."]})
                del data["code"]
            else:
                request = self.context.get("request")
                if request is not None and is_restricted(request.user):
                    # Restricted users never choose a code; checked here so that the uniqueness
                    # validator does not see the ignored value.
                    del data["code"]
        return super().to_internal_value(data)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["id"] = data.pop("code")
        return data

    def validate(self, attrs):
        """Writes need superuser or membership in the project (public only grants read)."""
        request = self.context.get("request")
        if request is None:
            return attrs
        user = request.user
        if user.is_superuser:
            return attrs

        new_project = attrs.get("project")
        if new_project is not None:
            # Hide private projects the user cannot even see, like an unknown slug.
            if not (new_project.public or new_project.users.filter(pk=user.pk).exists()):
                raise ValidationError(
                    {"project": [f"Object with code={new_project.code} does not exist."]}
                )
        for project in (new_project, self.instance.project if self.instance else None):
            if project is not None and not project.users.filter(pk=user.pk).exists():
                raise PermissionDenied(
                    f"You are not a member of project {project.code}; public projects are read-only."
                )

        if is_restricted(user):
            self._check_restrictions(attrs)
        return attrs

    def _check_restrictions(self, attrs):
        """Rules for restricted users (issue #198), on the task as it will be stored."""
        # Deactivating is always allowed, even for a task that breaks the rules.
        if self.partial and set(attrs) == {"active"} and attrs["active"] is False:
            return
        task = self.instance

        def stored(rows):
            return [{"type": row.type, "params": row.params} for row in rows.all()]

        constraints = attrs["constraints"] if "constraints" in attrs else stored(task.constraints) if task else []
        merits = attrs["merits"] if "merits" in attrs else stored(task.merits) if task else []
        if "target" in attrs:
            has_target = attrs["target"] is not None
        else:
            has_target = task is not None and Target.objects.filter(task=task).exists()
        priority = attrs.get("priority", task.priority if task else None)

        script = attrs["script"] if "script" in attrs else task.script if task else NOT_CHECKED

        errors = check_task(constraints, merits, has_target, priority, script)
        if errors:
            raise ValidationError(errors)

    def create(self, validated_data):
        merits_data = validated_data.pop("merits")
        constraints_data = validated_data.pop("constraints")
        target_data = validated_data.pop("target", None)
        code = validated_data.pop("code", "")
        with transaction.atomic():
            task = self._insert_task(code, validated_data)
            self._create_constraints(task, constraints_data)
            self._create_merits(task, merits_data)
            if target_data:
                self._create_target(task, target_data)
        return task

    @staticmethod
    def _insert_task(code: str, validated_data) -> Task:
        """Insert with the given code, or with a generated one if it is empty."""
        if code:
            try:
                with transaction.atomic():
                    return Task.objects.create(code=code, **validated_data)
            except IntegrityError:
                raise ValidationError({"id": ["task with this code already exists."]})
        # Another request may take the generated code between check and insert: retry.
        for _ in range(5):
            try:
                with transaction.atomic():
                    return Task.objects.create(code=_next_task_code(validated_data["project"]), **validated_data)
            except IntegrityError:
                continue
        raise ValidationError({"id": ["Could not generate a unique task code, try again."]})

    def update(self, task: Task, validated_data):
        merits_data = validated_data.pop("merits", None)
        constraints_data = validated_data.pop("constraints", None)
        has_target = "target" in validated_data
        target_data = validated_data.pop("target", None)
        super().update(task, validated_data)

        if constraints_data is not None:
            task.constraints.all().delete()
            self._create_constraints(task, constraints_data)
        if merits_data is not None:
            task.merits.all().delete()
            self._create_merits(task, merits_data)
        # A partial update without "target" (e.g. PATCH {"active": false}) must keep the target.
        if has_target:
            try:
                task.target.delete()
            except Task.target.RelatedObjectDoesNotExist:
                pass
            self._create_target(task, target_data)

        return task

    @staticmethod
    def _create_merits(task: Task, merits_data):
        for merit in merits_data:
            Merit.objects.create(task=task, **merit)

    @staticmethod
    def _create_constraints(task: Task, constraints_data):
        for constraint in constraints_data:
            Constraint.objects.create(task=task, **constraint)

    @staticmethod
    def _create_target(task: Task, target_data):
        if target_data is None:
            return
        Target.objects.create(task=task, **target_data)


class ReservationSerializer(serializers.ModelSerializer):
    blocked_start = serializers.DateTimeField(read_only=True)
    blocked_end = serializers.DateTimeField(source="end", read_only=True)
    created_by = serializers.SlugRelatedField(slug_field="username", read_only=True)

    class Meta:
        model = Reservation
        fields = (
            "id",
            "start",
            "end",
            "blocked_start",
            "blocked_end",
            "reason",
            "cameras_unplugged",
            "created_by",
        )

    def validate(self, attrs):
        start = attrs.get("start", getattr(self.instance, "start", None))
        end = attrs.get("end", getattr(self.instance, "end", None))
        if start >= end:
            raise ValidationError({"end": ["Must be after the start."]})
        if self.instance is None and end <= timezone.now():
            raise ValidationError({"end": ["Must not be in the past."]})

        # only the reserved times must not overlap, warming up during another reservation is fine
        others = Reservation.objects.filter(start__lt=end, end__gt=start)
        if self.instance is not None:
            others = others.exclude(pk=self.instance.pk)
        other = others.first()
        if other is not None:
            raise ValidationError(f"Overlaps with another reservation (UTC): {other}.")
        return attrs
