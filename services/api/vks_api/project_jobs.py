"""A bounded task summary for the active Studio project."""

from uuid import UUID

from fastapi import Depends, Query, Request
from sqlalchemy import String, case, cast, func, select
from sqlalchemy.orm import defer

from .graph_preview_jobs import KIND
from .integration_sync import JobPending, bounded_page, cursor_scope, next_cursor
from .models import Job
from .reading import ReadingService
from .service import JOB_SCOPES, DomainError
from .task_outcomes import task_outcome_counts

ACTIVE = JobPending - {"paused"}


def visible_tasks(service, session, actor, pid):
    kinds = [kind for kind, scope in JOB_SCOPES.items() if service._can(session, actor, pid, scope)]
    query = select(Job).options(defer(Job.error_json)).where(
        Job.project_id == pid, Job.created_by == actor.id, Job.kind.in_(kinds),
    )
    for scope in ("source:read", "trace:read"):
        if not service._can(session, actor, pid, scope):
            auth = Job.input_json["_authorization"]["scopes"]
            query = query.where(auth.is_not(None), ~cast(auth, String).like(f'%"{scope}"%'))
    return query


def install_project_jobs(app, service, actor, envelope):
    actor_dependency = Depends(actor)
    reading = ReadingService(service)

    @app.get("/api/v5/projects/{pid}/tasks")
    def tasks(
        pid: str, request: Request, active: bool = False, graph_only: bool = False,
        release_id: UUID | None = None, analysis_set_id: UUID | None = None,
        cursor: str = Query("", max_length=110), limit: int = Query(25, ge=1, le=100), build_summary: bool = False,
        state: str | None = None, a=actor_dependency,
    ):
        with reading.db() as s:
            service.require(s, a, pid)
            query = visible_tasks(service, s, a, pid)
            if release_id and analysis_set_id:
                raise DomainError("VKS_INVALID_SCOPE", "请选择一个任务范围", 422)
            if graph_only or release_id or analysis_set_id or build_summary:
                query = query.where(Job.kind == KIND)
            if release_id:
                query = query.where(Job.input_json["source_release_id"].as_string() == str(release_id))
            if analysis_set_id:
                query = query.where(Job.input_json["form"]["analysis_set_id"].as_string() == str(analysis_set_id))
            metadata = {}
            if build_summary:
                graph = Job.input_json["graph_key"].as_string()
                scoped = query.with_only_columns(Job.id, func.row_number().over(
                    partition_by=graph, order_by=(case((Job.state.in_(ACTIVE), 0), else_=1),
                                                 Job.created_at.desc(), Job.id.desc()),
                ).label("position")).subquery()
                latest = s.scalars(select(Job).options(defer(Job.error_json)).join(scoped, scoped.c.id == Job.id)
                                  .where(scoped.c.position == 1)
                                  .order_by(Job.created_at.desc(), Job.id.desc()).limit(512))
                metadata = {
                    "active_count": s.scalar(query.where(Job.state.in_(ACTIVE)).with_only_columns(func.count())),
                    "latest_builds": [task_view(job) for job in latest],
                }
            if active:
                query = query.where(Job.state.in_(ACTIVE))
            if state == "failed":
                query = query.where(Job.state == "failed")
            elif state == "succeeded":
                query = query.where(Job.state == "succeeded")
            elif state:
                raise DomainError("VKS_INVALID_INPUT", "未知的任务状态筛选", 422)
            scope = cursor_scope(pid, a.id, "tasks", active, graph_only, release_id, analysis_set_id, *([state] if state else []))
            rows = list(s.scalars(bounded_page(query, Job, cursor, limit, scope)))
            full_sources = all(service._can(s, a, pid, cap) for cap in ("source:read", "trace:read"))
            return envelope(
                request, [task_view(job, full_sources=full_sources) for job in rows[:limit]],
                next_cursor=next_cursor(rows, limit, scope), **metadata,
            )


def task_view(job, *, full_sources=False):
    # A history page should not open every AI preview's candidate artifacts.
    # That task's dedicated endpoint applies its per-item checks on demand.
    graph = job.kind == KIND
    result = {
        "id": job.id, "kind": job.kind, "state": job.state, "stage": job.stage,
        "progress": None if graph else job.progress, "created_at": job.created_at, "updated_at": job.updated_at,
        "started_at": job.input_json.get("_run_started_at"), "can_cancel": job.state in {"queued", "running", "retry_wait", "paused"},
        "can_retry": job.state in {"failed", "cancelled"} and graph and not job.input_json.get("_graph_sent"),
    }
    if graph:
        result.update({
            "graph_key": job.input_json["graph_key"], "source_release_id": job.input_json["source_release_id"],
            "analysis_set_id": job.input_json["form"]["analysis_set_id"],
            "preview_id": job.result_json.get("preview_id"),
            "adopted_revision_id": job.result_json.get("adopted_revision_id"),
            "adopted_commit_id": job.result_json.get("adopted_commit_id"),
        })
    if full_sources:
        if job.kind == "explanation_batch":
            from .explanation_batches import batch_state

            batch = batch_state(job, set(job.input_json.get("items", {})))
            batch["unprocessed"] = max(0, batch["total"] - batch["processed"])
            counts = task_outcome_counts(job.kind, batch)
        elif job.kind in {
            "document_reference_rebuild", "associate_all", "material_migrate", "import", "import_preview",
            "version_compare",
        }:
            counts = task_outcome_counts(job.kind, job.result_json or {})
        else:
            counts = {}
        if counts:
            result["outcome_counts"] = counts
    return result
