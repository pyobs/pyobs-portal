"""The API for notifications: the devices of a user, and what they want to be told (see push.py)."""

from django.db import transaction
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import push
from .models import NotificationSettings, Project, PushDevice

# More than anyone has. The ones not seen for the longest time go first.
MAX_DEVICES = 20


class DeviceSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=512)
    # What the app calls this site: comes back in each message, so that it knows where to look.
    site = serializers.RegexField(r"^[A-Za-z0-9.-]+$", max_length=253)
    site_name = serializers.CharField(max_length=60, required=False, allow_blank=True, default="")


class TokenSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=512)


class EventsSerializer(serializers.Serializer):
    started = serializers.BooleanField(required=False)
    completed = serializers.BooleanField(required=False)
    failed = serializers.BooleanField(required=False)
    aborted = serializers.BooleanField(required=False)


class SettingsSerializer(serializers.Serializer):
    events = EventsSerializer(required=False)
    muted = serializers.ListField(child=serializers.CharField(max_length=10), required=False)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def register_device(request):
    """Add a device, or say that it is still there. A device belongs to who signed in on it last."""
    serializer = DeviceSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = dict(serializer.validated_data)
    with transaction.atomic():
        PushDevice.objects.update_or_create(token=data.pop("token"), defaults={**data, "user": request.user})
        keep = PushDevice.objects.filter(user=request.user).order_by("-updated_at").values_list("pk", flat=True)
        PushDevice.objects.filter(user=request.user).exclude(pk__in=list(keep[:MAX_DEVICES])).delete()
    return Response(status=204)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def remove_device(request):
    """Remove one of the user's devices. One that isn't there is fine: it is gone either way."""
    serializer = TokenSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    PushDevice.objects.filter(user=request.user, token=serializer.validated_data["token"]).delete()
    return Response(status=204)


@api_view(["GET", "PATCH"])
@permission_classes([IsAuthenticated])
def notification_settings(request):
    """What the user is told about, and for which of their projects not."""
    projects = Project.objects.filter(users=request.user)
    if request.method == "PATCH":
        serializer = SettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        muted = data.get("muted")
        if muted is not None:
            unknown = sorted(set(muted) - set(projects.values_list("code", flat=True)))
            if unknown:
                raise serializers.ValidationError({"muted": [f"Not one of your projects: {', '.join(unknown)}"]})
        with transaction.atomic():
            chosen, _ = NotificationSettings.objects.get_or_create(user=request.user)
            events = data.get("events") or {}
            if events:
                for name, value in events.items():
                    setattr(chosen, name, value)
                chosen.save(update_fields=list(events))
            if muted is not None:
                chosen.muted.set(muted)

    chosen = NotificationSettings.objects.filter(user=request.user).first() or NotificationSettings(user=request.user)
    muted = set(chosen.muted.values_list("code", flat=True)) if chosen.pk else set()
    return Response(
        {
            "available": push.enabled(),
            "events": {name: getattr(chosen, name) for name in push.EVENTS.values()},
            "projects": [{"code": p.code, "name": p.name, "muted": p.code in muted} for p in projects],
        }
    )
