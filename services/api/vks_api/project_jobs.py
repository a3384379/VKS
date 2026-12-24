"""A bounded task summary for the active Studio project."""

from typing import Literal
from uuid import UUID

from fastapi import Depends, Query, Request
from sqlalchemy import String, and_, case, cast, func, literal, or_, select, text
from sqlalchemy.orm import defer

from .owner_snapshot import snapshot_read
from .business_graph_overview import gap_overview
from .business_graphs import BusinessGraphService
from .graph_preview_jobs import KIND
from .graph_read_facts import read_facts
from .integration_models import GraphPreviewCheckpoint
from .integration_sync import JobPending, bounded_page, cursor_scope, next_cursor
from .models import Job
from .reading import ReadingService
from .service import JOB_SCOPES, DomainError, canonical, sha
from .task_outcomes import task_outcome_counts

ACTIVE = JobPending - {"paused"}
GRAPH_SCAN = "graph_evolution_scan"


def visible_tasks(service, session, actor, pid, *, project=False):
    kinds = [kind for kind, scope in JOB_SCOPES.items() if service._can(session, actor, pid, scope)]
    own = [Job.created_by == actor.id, Job.kind.in_(kinds)]
    for scope in ("source:read", "trace:read"):
        if not service._can(session, actor, pid, scope):
            auth = Job.input_json["_authorization"]["scopes"]
            own.extend((auth.is_not(None), ~cast(auth, String).like(f'%"{scope}"%')))
    visibility = or_(and_(*own), Job.created_by != actor.id) if project else and_(*own)
    return select(Job).options(defer(Job.error_json)).where(Job.project_id == pid, visibility)


def audit_task_view(job):
    return {
        "id": job.id, "kind": job.kind, "state": job.state, "stage": job.stage,
        "progress": None if job.kind in (KIND, "graph_evolution_scan") else job.progress,
        "created_at": job.created_at, "updated_at": job.updated_at,
        "started_at": job.input_json.get("_run_started_at"),
        "can_cancel": False, "can_retry": False, "diagnostics_restricted": True,
    }


def task_views(s, actor, rows, *, full_sources=False):
    from .ai_gateway import ModelUsage

    own_failed = [j for j in rows if j.created_by == actor.id and j.kind == KIND and j.state in ("failed", "cancelled")]
    checkpoint_errors = dict(s.execute(select(GraphPreviewCheckpoint.job_id, Job.error_json["code"].as_string())
        .join(Job, Job.id == GraphPreviewCheckpoint.job_id).where(
            Job.id.in_([j.id for j in own_failed]), Job.state == "failed", Job.cancel_requested.is_(False),
            Job.error_json["code"].as_string().in_(("VKS_VERSION_CONFLICT", "VKS_MODEL_NOT_CONFIGURED")),
        )).all()) if own_failed else {}
    usage_ids = {j.input_json.get("_graph_usage_id") for j in own_failed}
    usage_ids.discard(None)
    usage = {uid: (state, pid) for uid, state, pid in s.execute(select(
        ModelUsage.id, ModelUsage.state, ModelUsage.project_id,
    ).where(ModelUsage.id.in_(usage_ids))).all()} if usage_ids else {}
    legacy_previews = {
        j.id: checkpoint_errors[j.id] for j in own_failed
        if checkpoint_errors.get(j.id) == "VKS_VERSION_CONFLICT" or (
            checkpoint_errors.get(j.id) == "VKS_MODEL_NOT_CONFIGURED"
            and usage.get(j.input_json.get("_graph_usage_id")) == ("succeeded", j.project_id)
        )
    }
    return [
        task_view(j, full_sources=full_sources, legacy_preview=legacy_previews.get(j.id),
                  proven_unsent=usage.get(j.input_json.get("_graph_usage_id")) == ("not_sent", j.project_id))
        if j.created_by == actor.id else audit_task_view(j)
        for j in rows
    ]


def install_project_jobs(app, service, actor, envelope):
    actor_dependency = Depends(actor)
    reading = ReadingService(service)
    graphs = BusinessGraphService(service)

    @app.get("/api/v5/projects/{pid}/tasks")
    @snapshot_read
    def tasks(
        pid: str, request: Request, active: bool = False, graph_only: bool = False,
        release_id: UUID | None = None, analysis_set_id: UUID | None = None,
        cursor: str = Query("", max_length=110), limit: int = Query(25, ge=1, le=100), build_summary: bool = False,
        include_latest_builds: bool = True,
        state: str | None = None, visibility: Literal["mine", "project"] = "mine", a=actor_dependency,
    ):
        with reading.db() as s:
            service.require(s, a, pid)
            can_audit = service._can(s, a, pid, "audit:read")
            if visibility == "project" and not can_audit:
                raise DomainError("VKS_FORBIDDEN", "当前身份无法查看项目任务摘要", 403)
            if visibility == "project" and (release_id or analysis_set_id or build_summary):
                raise DomainError("VKS_INVALID_SCOPE", "项目任务摘要不按资料版本查询", 422)
            query = visible_tasks(service, s, a, pid, project=visibility == "project")
            if release_id and analysis_set_id:
                raise DomainError("VKS_INVALID_SCOPE", "请选择一个任务范围", 422)
            single = Job.kind == KIND
            scan = and_(Job.kind == GRAPH_SCAN, Job.input_json["auto_graph"]["source"].as_string().is_not(None))
            if graph_only or release_id or analysis_set_id or build_summary:
                query = query.where(single if release_id else or_(single, scan))
            if release_id:
                query = query.where(Job.input_json["source_release_id"].as_string() == str(release_id))
            if analysis_set_id:
                aid = str(analysis_set_id)
                query = query.where(or_(and_(single, Job.input_json["form"]["analysis_set_id"].as_string() == aid),
                                        and_(scan, Job.input_json["analysis_set_id"].as_string() == aid)))
            metadata = {"can_audit_tasks": can_audit}
            can_source = service._can(s, a, pid, "source:read")
            can_trace = service._can(s, a, pid, "trace:read")
            if build_summary:
                archived = Job.result_json["preview_archived"].as_boolean().is_(True)
                can_build = service._can(s, a, pid, JOB_SCOPES[KIND])
                metadata.update({
                    "active_count": s.scalar(query.where(Job.state.in_(ACTIVE)).with_only_columns(func.count())),
                    "build_visibility": sha(canonical([
                        a.id, can_source, can_trace, can_build,
                    ])),
                })
                if (can_source and can_trace and can_build and (analysis_set_id or release_id)
                        and service.engine.dialect.name == "sqlite"):
                    scope = f"analysis:{analysis_set_id}" if analysis_set_id else f"release:{release_id}"
                    metadata["build_revision"] = s.scalar(text(
                        "SELECT revision FROM graph_build_revision WHERE project=:pid AND creator=:actor AND scope=:scope"
                    ), {"pid": pid, "actor": a.id, "scope": scope}) or "0"
                if include_latest_builds:
                    graph = Job.input_json["graph_key"].as_string()
                    scoped = query.where(single).with_only_columns(Job.id, func.row_number().over(
                        partition_by=graph, order_by=(case((Job.state.in_(ACTIVE), 0), else_=1),
                                                     Job.created_at.desc(), Job.id.desc()),
                    ).label("position")).subquery()
                    latest = s.scalars(select(Job).options(defer(Job.error_json)).join(scoped, scoped.c.id == Job.id)
                                      .where(scoped.c.position == 1, ~archived)
                                      .order_by(Job.created_at.desc(), Job.id.desc()).limit(512))
                    metadata["latest_builds"] = task_views(s, a, list(latest))
                query = query.where(~archived)
            if active:
                condition = Job.state.in_(sorted(ACTIVE))
                if s.bind.dialect.name == "sqlite":
                    # The predicate must match the active-page partial index.
                    condition = Job.state.in_(
                        [literal(value, literal_execute=True) for value in sorted(ACTIVE)]
                    )
                query = query.where(condition)
            if state == "failed":
                query = query.where(Job.state == "failed")
            elif state == "succeeded":
                query = query.where(Job.state == "succeeded")
            elif state:
                raise DomainError("VKS_INVALID_INPUT", "未知的任务状态筛选", 422)
            scope = cursor_scope(pid, a.id, "tasks", active, graph_only, release_id, analysis_set_id,
                                 *([state] if state else []), *([visibility] if visibility != "mine" else []))
            rows = list(s.scalars(bounded_page(query, Job, cursor, limit, scope)))
            page = task_views(s, a, rows[:limit], full_sources=can_source and can_trace)
            if graph_only and not build_summary and (release_id or analysis_set_id):
                keys = {row["graph_key"] for row in page if row.get("graph_key")}
                if keys:
                    try:
                        with read_facts(s, pid):
                            overview = gap_overview(
                                graphs, a, pid, str(release_id) if release_id else None,
                                str(analysis_set_id) if analysis_set_id else None, summary=True, directory=True,
                                include_supplement_status=False, session=s, graph_keys=keys,
                            )
                    except DomainError as error:
                        if error.status not in (403, 404):
                            raise
                    else:
                        metadata["graph_labels"] = {row.graph_key: row.module_label for row in overview.modules}
            return envelope(
                request, page,
                next_cursor=next_cursor(rows, limit, scope), **metadata,
            )


def task_view(job, *, full_sources=False, legacy_preview=None, proven_unsent=False):
    # A history page should not open every AI preview's candidate artifacts.
    # That task's dedicated endpoint applies its per-item checks on demand.
    graph = job.kind == KIND
    scan = job.kind == GRAPH_SCAN
    result = {
        "id": job.id, "kind": job.kind, "state": job.state, "stage": job.stage,
        "progress": None if graph or scan else job.progress, "created_at": job.created_at, "updated_at": job.updated_at,
        "started_at": job.input_json.get("_run_started_at"), "can_cancel": job.state in {"queued", "running", "retry_wait", "paused"},
        "can_retry": job.state in {"failed", "cancelled"} and graph and not job.result_json.get("preview_archived")
        and (bool(legacy_preview) or proven_unsent or not job.input_json.get("_graph_sent")),
    }
    if scan:
        result.update({key: job.input_json.get(key) for key in ("run_id", "analysis_set_id")})
        if flags := job.input_json.get("auto_graph"):
            data = job.result_json.get("auto_result", {})
            previews = len(data.get("previews", ()))
            result["automatic_graph"] = True
            result["graph_operation"] = ("preview" if flags.get("preview") or previews else
                                         "analysis" if flags.get("analyze_only") else "update")
            result["graph_preview_count"] = previews
            result["graph_saved_count"] = len(data.get("updates", ()))
    if graph:
        result.update({
            "graph_key": job.input_json["graph_key"], "source_release_id": job.input_json["source_release_id"],
            "analysis_set_id": job.input_json["form"].get("analysis_set_id"),
            "preview_id": job.id if legacy_preview else job.result_json.get("preview_id"),
            "preview_stale": legacy_preview == "VKS_VERSION_CONFLICT" or job.result_json.get("preview_stale", False),
            "preview_recoverable": bool(legacy_preview),
            "adopted_revision_id": job.result_json.get("adopted_revision_id"),
            "adopted_commit_id": job.result_json.get("adopted_commit_id"),
        })
        if job.result_json.get("preview_archived"):
            result["preview_archived"] = True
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
