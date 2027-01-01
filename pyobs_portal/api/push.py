"""Push notifications for the members of a project when one of its observations has finished, failed or was aborted.

signals.py calls observation_changed() when the state of an observation changes. What to send is decided and sent by a
Celery task, so that saving an observation never waits for it or fails because of it. A message that cannot be sent is
lost: it would be of little use later.

Messages go through Google (Firebase Cloud Messaging), so they only have the name of the task, the state, the site
and the short reason of a failure, which pyobs-core takes from a list of fixed texts.
"""

import functools
import logging
import warnings
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from .models import NotificationSettings, Observation, ObservationState, PushDevice

log = logging.getLogger(__name__)

# The states that can be reported, as fields of NotificationSettings.
EVENTS = {
    ObservationState.IN_PROGRESS: "started",
    ObservationState.COMPLETED: "completed",
    ObservationState.FAILED: "failed",
    ObservationState.ABORTED: "aborted",
}
# An observation that ended longer ago is old news: after a crash, the mastermind marks what was left as aborted.
_MAX_AGE = timedelta(hours=1)
_HTTP_TIMEOUT = 10  # seconds


def enabled() -> bool:
    return bool(settings.FIREBASE_CREDENTIALS_FILE)


def observation_changed(obs: Observation, before: str | None) -> None:
    """Report a change of state, `before` is None for a new observation. Never raises."""
    if not enabled() or obs.state not in EVENTS or obs.state == before:
        return
    # Only what was running can have finished. A start also counts for an observation that is added as running.
    if obs.state != ObservationState.IN_PROGRESS and before != ObservationState.IN_PROGRESS:
        return
    if obs.end < timezone.now() - _MAX_AGE:
        return
    transaction.on_commit(functools.partial(_enqueue, obs.pk, EVENTS[ObservationState(obs.state)]))


def _enqueue(pk: int, event: str) -> None:
    from .tasks import send_notifications

    try:
        # Without waiting for a broker that is down, and not sent any more if the worker was down for long.
        send_notifications.apply_async((pk, event), retry=False, expires=_MAX_AGE.total_seconds())
    except Exception:
        log.exception("Could not queue the notifications for observation %s.", pk)


def devices_for(obs: Observation, event: str) -> list[PushDevice]:
    """The devices of the members of the project who want to know about this event.

    Members only: neither superusers nor readers of a public project are told about everything.
    """
    project = obs.task.project
    members = User.objects.filter(projects=project, is_active=True)
    # Without a row the defaults of the model apply.
    default = NotificationSettings._meta.get_field(event).get_default()
    chosen = dict(NotificationSettings.objects.filter(user__in=members).values_list("user_id", event))
    muted = set(NotificationSettings.objects.filter(muted=project).values_list("user_id", flat=True))
    wanted = [u for u in members.values_list("pk", flat=True) if u not in muted and chosen.get(u, default)]
    return list(PushDevice.objects.filter(user__in=wanted))


def notify(pk: int, event: str) -> None:
    """Send the messages about one observation."""
    obs = Observation.objects.select_related("task__project").filter(pk=pk).first()
    if obs is None or not enabled():
        return
    devices = devices_for(obs, event)
    if not devices:
        return
    title = f"{obs.task.name or obs.task.code}: {event}"
    reason = obs.failure_reason if event in ("failed", "aborted") else None
    sent, gone, failed = 0, [], 0
    for device in devices:
        # For the app: which page to open.
        site = device.site_name or device.site
        data = {"type": "observation", "event": event, "site": device.site, "observation": str(obs.pk)}
        try:
            if _send(device.token, title, f"{site}: {reason}" if reason else site, data):
                sent += 1
            else:
                gone.append(device.pk)
        except Exception as exc:
            failed += 1
            # Never with the token: whoever has it and a key can send messages to the device.
            log.warning("Could not send a notification about observation %s: %s", pk, type(exc).__name__)
    if gone:
        PushDevice.objects.filter(pk__in=gone).delete()
    log.info("Observation %s %s: %d sent, %d failed, %d device(s) gone.", pk, event, sent, failed, len(gone))


@functools.cache
def _app() -> Any:
    import firebase_admin
    from firebase_admin import credentials

    certificate = credentials.Certificate(settings.FIREBASE_CREDENTIALS_FILE)
    return firebase_admin.initialize_app(certificate, name="pyobs-portal", options={"httpTimeout": _HTTP_TIMEOUT})


def _send(token: str, title: str, body: str, data: dict[str, str]) -> bool:
    """Send one message. False if the device does not exist any more, other problems raise."""
    from firebase_admin import messaging
    from firebase_admin.exceptions import NotFoundError

    with warnings.catch_warnings():
        # The app registers with a token, as for the PushNotifier of pyobs-core (pyobs-core#1238).
        warnings.filterwarnings("ignore", message=r"Message\.token is deprecated", category=DeprecationWarning)
        message = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            data=data,
            android=messaging.AndroidConfig(priority="high", ttl=_MAX_AGE),
            token=token,
        )
    try:
        messaging.send(message, app=_app())
    except NotFoundError:
        return False
    return True
