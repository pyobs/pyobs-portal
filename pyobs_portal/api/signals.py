import logging

from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from .models import Allocation, Observation, ObservationState, Task

log = logging.getLogger(__name__)


def cancel_pending_observations(task: Task) -> int:
    """Cancels a task's still-pending observations, e.g. when the task is deactivated or
    deleted (pyobs-portal#135) -- otherwise they sit stale, referencing a task the API no
    longer serves. In-progress observations are left running, matching what pyobs-core's
    mastermind self-heal (pyobs-core#852) already assumes."""
    now = timezone.now()
    # QuerySet.update() bypasses auto_now, so stamp updated_at explicitly to keep the
    # last_observation_update marker accurate (same pattern as mark_window_expired/
    # CancelObservations, issue #83).
    count = task.observations.filter(state=ObservationState.PENDING).update(
        state=ObservationState.CANCELED, updated_at=now
    )
    if count:
        log.info("Canceled %d pending observation(s) for task %s.", count, task.code)
    return count


@receiver(post_save, sender=Task)
def cancel_pending_observations_on_deactivate(sender, instance: Task, **kwargs) -> None:
    if not instance.active:
        cancel_pending_observations(instance)


@receiver(pre_delete, sender=Task)
def cancel_pending_observations_on_delete(sender, instance: Task, **kwargs) -> None:
    cancel_pending_observations(instance)


# ── Notifications (push.py) ──────────────────────────────────────────────────


@receiver(pre_save, sender=Observation)
def remember_observation_state(sender, instance: Observation, **kwargs) -> None:
    """The state in the database, for notify_on_observation. Not read for the pending ones of a new schedule."""
    from . import push

    instance._state_before = None
    if push.enabled() and instance.pk and instance.state in push.EVENTS:
        instance._state_before = Observation.objects.filter(pk=instance.pk).values_list("state", flat=True).first()


@receiver(post_save, sender=Observation)
def notify_on_observation(sender, instance: Observation, **kwargs) -> None:
    from . import push

    push.observation_changed(instance, instance._state_before)


# ── Project allocation (issue #251) ──────────────────────────────────────────


@receiver(post_save, sender=Observation)
def sync_allocation_on_observation(sender, instance: Observation, **kwargs) -> None:
    """Start and end of an observation change the project's used time.

    Pending observations are skipped: they are not counted, and a bulk POST of a schedule would
    otherwise run one usage query per observation.
    """
    from .allocation import COUNTED_STATES, sync_exhaustion

    if instance.state not in COUNTED_STATES:
        return
    project_id = Task.objects.filter(pk=instance.task_id).values_list("project_id", flat=True).first()
    if project_id is not None and Allocation.objects.filter(project_id=project_id).exists():
        sync_exhaustion(project_id)


@receiver(post_delete, sender=Task)
def sync_allocation_on_task_delete(sender, instance: Task, **kwargs) -> None:
    """Deleting a task deletes its observations and gives their time back.

    Hooked on Task, not Observation: a post_delete receiver on Observation would stop Django from
    fast-deleting observations (delete_old_observations removes up to 100,000 per run). Observations
    deleted one by one in the Django admin are picked up by the periodic sync_allocations task.
    """
    from .allocation import sync_exhaustion

    if Allocation.objects.filter(project_id=instance.project_id).exists():
        sync_exhaustion(instance.project_id)


@receiver(post_save, sender=Allocation)
def sync_allocation_on_save(sender, instance: Allocation, **kwargs) -> None:
    """An allocation edit is a project edit: always move the marker, then act on the new state."""
    from .allocation import bump_project, sync_exhaustion

    bump_project(instance.project_id)
    sync_exhaustion(instance.project_id)


@receiver(post_delete, sender=Allocation)
def sync_allocation_on_delete(sender, instance: Allocation, **kwargs) -> None:
    """No allocation means unlimited: move the marker so an exhausted project is scheduled again."""
    from .allocation import bump_project

    bump_project(instance.project_id)
