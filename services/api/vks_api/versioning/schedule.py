"""Enqueue explicitly enabled backup schedules through the normal dispatcher."""

import os

from sqlalchemy import select

from ..jobs import current_actor
from ..models import Job, now
from ..reading import ReadingService
from ..service import DomainError, future
from .models import BackupSchedule
from .storage import _owner, write_fence


def _data(row):
    return (
        {
            "enabled": row.enabled,
            "interval_hours": row.interval_hours,
            "project_id": row.project_id,
            "next_run_at": row.next_run_at,
        }
        if row
        else {"enabled": False, "interval_hours": 24}
    )


def read(service, actor, *, session=None):
    from contextlib import nullcontext

    _owner(service, actor)
    with (nullcontext(session) if session is not None else ReadingService(service).db()) as s:
        return _data(s.get(BackupSchedule, 1))


def configure(service, actor, pid, enabled, interval):
    _owner(service, actor)
    if enabled and not os.getenv("VKS_RESTIC_REPOSITORY"):
        raise DomainError("VKS_BACKUP_FAILED", "启用计划前需要配置 restic 仓库", 409)
    with service.db() as s:
        service.require(s, actor, pid, "project:manage")
        write_fence(s)
        row = s.get(BackupSchedule, 1)
        if row is None:
            row = BackupSchedule(id=1)
            s.add(row)
        row.actor_id = actor.id
        row.project_id = pid
        row.enabled = enabled
        row.interval_hours = interval
        row.next_run_at = future(interval * 3600)
        return _data(row)


def enqueue_due(service):
    if not os.getenv("VKS_RESTIC_REPOSITORY"):
        return
    with service.db() as s:
        row = s.scalar(
            select(BackupSchedule)
            .where(BackupSchedule.enabled.is_(True), BackupSchedule.next_run_at <= now())
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return
        active_job = s.scalar(
            select(Job.id)
            .where(
                Job.kind == "instance_backup",
                Job.state.in_(("queued", "running", "retry_wait", "cancelling")),
            )
            .limit(1)
        )
        if active_job:
            return
        try:
            actor = current_actor(service, row.actor_id, row.project_id, s)
            _owner(service, actor)
            service.require(s, actor, row.project_id, "project:manage")
        except DomainError:
            row.enabled = False
            return
        service._new_job(s, actor, row.project_id, "instance_backup", {})
        row.next_run_at = future(row.interval_hours * 3600)
