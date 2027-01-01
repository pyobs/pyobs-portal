from django.contrib import admin

from .models import *


class AllocationInline(admin.TabularInline):
    model = Allocation
    fields = ["hours", "exhausted_at"]
    readonly_fields = ["exhausted_at"]
    extra = 0
    max_num = 1  # one total per project until periods are supported (issue #251)


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "priority", "public", "usage"]
    inlines = [AllocationInline]

    @admin.display(description="Used / allocated (h)")
    def usage(self, obj: Project) -> str:
        from .allocation import format_usage, usage_for_project

        return format_usage(*usage_for_project(obj))


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    list_display = ["start", "end", "reason", "created_by", "cameras_unplugged"]


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "project", "duration", "priority"]


@admin.register(Constraint)
class ConstraintAdmin(admin.ModelAdmin):
    list_display = ["task", "type", "params"]


@admin.register(Merit)
class MeritAdmin(admin.ModelAdmin):
    list_display = ["task", "type", "params"]


@admin.register(Target)
class TargetAdmin(admin.ModelAdmin):
    list_display = ["task", "name", "type", "coords"]


@admin.register(Observation)
class ObservationAdmin(admin.ModelAdmin):
    list_display = ["task", "start", "end", "state"]


@admin.register(PushDevice)
class PushDeviceAdmin(admin.ModelAdmin):
    # Without the token, which is a secret.
    list_display = ["user", "site", "created_at", "updated_at"]
    fields = readonly_fields = ["user", "site", "site_name", "created_at", "updated_at"]

    def has_add_permission(self, request) -> bool:
        return False


@admin.register(NotificationSettings)
class NotificationSettingsAdmin(admin.ModelAdmin):
    list_display = ["user", "started", "completed", "failed", "aborted"]
