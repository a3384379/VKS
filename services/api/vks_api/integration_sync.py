"""A sync session owns only the receipts committed by its authorized requests."""

import os
from datetime import timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, func, or_, select, tuple_

from .integration_catalog import PREFIX
from .integration_identity import observe_binding
from .integration_models import ClientBinding, OperationLink, SyncEvent, SyncOperation, SyncSession
from .integration_requests import REQUEST, SITE_CALL, binding, code_or_none, iso_before
from .models import Entity, Job, Project, Revision, Selection, now, uid
from .object_store import ContentUnavailable, CorruptObject
from .prototype_contracts import PrototypeEnvelope
from .reading import ReadingService
from .service import DomainError

SYNC_PATHS = {
    ("POST", "/api/v3/projects/{pid}/interactive/tools/document/save"): "document",
    ("POST", "/api/v3/projects/{pid}/materials/versions"): "release",
    ("POST", "/api/v5/projects/{pid}/versions"): "release",
    ("PUT", "/api/v3/projects/{pid}/business-graphs/{graph_key}/authoring"): "graph",
    ("POST", "/api/v3/projects/{pid}/business-graphs/supplements/inline"): "graph_supplement",
    ("POST", "/api/v3/projects/{pid}/business-graphs/{graph_key}/generation/jobs"): "graph_preview",
    ("POST", "/api/v3/projects/{pid}/business-graphs/{graph_key}/generation/confirm"): "graph_confirm",
    ("POST", "/api/v5/projects/{pid}/graph-evolution/proposals/{proposal_id}/apply"): "graph_evolution",
    ("POST", "/api/v5/projects/{pid}/graph-evolution/offline-replays"): "graph_replay",
    ("POST", "/api/v5/projects/{pid}/graph-evolution/offline-replays/{operation_id}/retry"): "graph_replay",
}
JobPending = {"queued", "running", "retry_wait", "paused", "cancelling", "waiting"}
ProgressNumber = Annotated[int, Field(ge=0, le=1_000_000)]


class SyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SyncBegin(SyncInput):
    title: str = Field(min_length=1, max_length=160)


class SyncProgress(SyncInput):
    event_key: str = Field(min_length=1, max_length=90)
    phase: str = Field(min_length=1, max_length=160)
    done: ProgressNumber | None = None
    total: ProgressNumber | None = None

    @model_validator(mode="after")
    def valid_progress(self):
        if (self.done is None) != (self.total is None) or (
            self.total is not None and (self.total == 0 or self.done > self.total)
        ):
            raise ValueError("进度需同时提供完成数和有效总数")
        return self


class SyncComplete(SyncInput):
    completion_key: str = Field(min_length=1, max_length=90)
    outcome: Literal["completed", "failed", "cancelled"] = "completed"


class SyncResume(SyncInput):
    row_version: int = Field(ge=1)
    takeover: bool = False


class EventView(BaseModel):
    id: str
    phase: str
    sequence: int
    created_at: str
    done: int | None
    total: int | None
    source: Literal["client"] = "client"


class ChangeView(BaseModel):
    job_state: str | None = Field(default=None, exclude_if=lambda v: v is None)
    kind: str
    target_id: str
    stable_id: str | None
    scope_id: str | None
    digest: str | None
    role: str
    request_id: str
    call_id: str
    title: str | None = None
    original_sync_id: str | None = None
    created_at: str


class FailedOperationView(BaseModel):
    id: str
    action: str | None = None
    target_ids: list[str] = Field(default_factory=list)
    graph_key: str | None = None
    error_code: str
    updated_at: str


class SyncView(BaseModel):
    id: str
    client_id: str
    client_label: str
    title: str
    state: str
    row_version: int
    created_at: str
    last_activity_at: str
    closed_at: str | None
    events: list[EventView] = Field(default_factory=list)
    changes: list[ChangeView] = Field(default_factory=list)
    events_more: bool = False
    changes_more: bool = False
    failures: list[FailedOperationView] = Field(default_factory=list)
    failures_more: bool = False


def enabled():
    return os.getenv("VKS_INTEGRATION_SYNC", "1") == "1"


def missing():
    return DomainError("VKS_NOT_FOUND", "未找到同步会话", 404)


def conflict(message):
    return DomainError("VKS_STATE_CONFLICT", message, 409)


def own_binding(service, session, actor, pid, *, discover=False):
    if not enabled():
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "同步入口已暂停", 503)
    service.require(session, actor, pid, "knowledge:edit")
    assigned = None if actor.human else binding(session, pid, actor)
    if not assigned and discover and not actor.human and actor.credential_id:
        assigned = observe_binding(session, pid, actor.credential_id)
    if not assigned or assigned.inactive:
        raise DomainError("VKS_FORBIDDEN", "请使用具有编辑权限的项目令牌或 OAuth 项目授权", 403)
    return assigned


def get_row(session, pid, sync_id, lock=False):
    statement = select(SyncSession).where(SyncSession.project_id == pid, SyncSession.id == str(sync_id))
    if lock:
        statement = statement.with_for_update()
    if row := session.scalar(statement):
        return row
    raise missing()


def own_row(session, actor, pid, sync_id, assigned, *, lock=False):
    row = get_row(session, pid, sync_id, lock)
    if row.client_id != assigned.client_id or row.identity_ref != actor.credential_id:
        raise missing()
    return row


def jobs(session, row):
    return select(Job.state).join(
        OperationLink, and_(OperationLink.target_id == Job.id, OperationLink.project_id == Job.project_id),
    ).where(OperationLink.sync_id == row.id, OperationLink.target_kind == "job")


def pending_jobs(sync_id):
    return select(OperationLink.id).outerjoin(
        Job, and_(OperationLink.target_id == Job.id, OperationLink.project_id == Job.project_id),
    ).where(
        OperationLink.sync_id == sync_id, OperationLink.target_kind == "job",
        or_(Job.id.is_(None), Job.state.in_(JobPending)),
    ).limit(1)


def pending_job(session, row):
    return session.scalar(pending_jobs(row.id)) is not None


def expired(session, row):
    return (
        row.state == "active"
        and row.last_activity_at < iso_before(timedelta(minutes=30))
        and not pending_job(session, row)
    )


def verify_open(session, row):
    if row.state != "active" or expired(session, row):
        raise conflict("该会话已封口或等待恢复")


def touched(row):
    row.last_activity_at = now()
    row.row_version += 1


def bind_write_target(*identities):
    context = REQUEST.get()
    if context and context.write_scope:
        context.write_targets = tuple(map(str, identities))


def operation_key(scope, key):
    return sha256(repr((scope, key)).encode()).hexdigest()


def unbound_graph_failure(operation, old_scope):
    return operation.state == "failed" and operation.scope == old_scope and operation.write_target is None


def attach_transaction(service, session):
    context = REQUEST.get()
    if not context or not context.sync or not context.actor:
        return
    assigned = own_binding(service, session, context.actor, context.project)
    if session.bind.dialect.name == "postgresql":
        # Workers secure the project before attaching a sync receipt.
        session.scalar(select(Project.id).where(Project.id == context.project).with_for_update())
    row = own_row(session, context.actor, context.project, context.sync, assigned, lock=True)
    verify_open(session, row)
    context.verified_sync = row.id
    site = SITE_CALL.get()
    parent = site or context.hosted
    call_id = parent.id if parent else context.id
    session.info["vks_sync_receipt"] = (row, context.id, call_id)
    touched(row)
    if context.write_key is None:
        return None
    old_scope = sha256(context.write_scope.encode()).hexdigest()
    scoped_path = repr((context.write_scope, *context.write_targets)) if context.write_targets else context.write_scope
    scope = sha256(scoped_path.encode()).hexdigest()
    operation_id = operation_key("explicit" if context.explicit_operation else scope, context.write_key)
    operation = session.get(SyncOperation, (row.id, operation_id))
    # These graph routes previously recorded the path but no version. An old failed
    # attempt has no committed target to reuse. Pin its first accepted retry under
    # the same session lock and keep its receipt identity.
    has_old_graph_scope = bool(context.write_targets and context.write_action in {
        "graph", "graph_supplement", "graph_preview", "graph_confirm",
    })
    if operation is None and has_old_graph_scope and not context.explicit_operation:
        previous = session.get(SyncOperation, (row.id, operation_key(old_scope, context.write_key)))
        if previous and (previous.scope == scope or unbound_graph_failure(previous, old_scope)):
            operation = previous
    required = not context.optional
    if operation and (
        operation.required != required
        or (operation.scope != scope and not (has_old_graph_scope and unbound_graph_failure(operation, old_scope)))
    ):
        raise conflict("同步操作标识已用于其他写入或必要性设置")
    if operation is None:
        operation = SyncOperation(
            project_id=row.project_id, sync_id=row.id, operation_id=operation_id,
            scope=scope, required=required,
        )
    else:
        operation.scope = scope
    session.info["vks_sync_operation"] = operation
    return operation


def finish_operation(session, operation, failure):
    deferred = session.info.pop("vks_sync_pending_error", None)
    if (failure is not None or deferred) and operation.state == "succeeded":
        # A later rejection cannot undo a previously committed write or replay.
        return
    _, operation.request_id, operation.call_id = session.info["vks_sync_receipt"]
    context = REQUEST.get()
    operation.write_target = {"action": context.write_action, "ids": context.write_targets, "graph": context.write_graph}
    operation.error_code = (
        (code_or_none(getattr(failure, "code", None)) or "VKS_INTERNAL_ERROR") if failure is not None else deferred
    )
    operation.state = "failed" if operation.error_code else "succeeded"
    operation.updated_at = now()
    session.add(operation)


def attach_job_receipt(session, job):
    # Workers inherit only the origin recorded when this job was accepted.
    # The caller has already fenced the attempt and verified its principal.
    sync_id = job.input_json.get("_integration_sync_id")
    if not sync_id:
        return
    link = session.scalar(select(OperationLink).where(
        OperationLink.project_id == job.project_id, OperationLink.sync_id == sync_id, OperationLink.target_kind == "job",
        OperationLink.target_id == job.id, OperationLink.role == "created",
    ).limit(1))
    if link:
        row = get_row(session, job.project_id, link.sync_id, lock=True)
        if row.state in ("active", "closing"):
            session.info["vks_sync_receipt"] = (row, link.request_id, link.call_id)
            touched(row)


def record(session, pid, kind, target, *, role="created", stable_id=None, scope_id=None, digest=None):
    receipt = session.info.get("vks_sync_receipt")
    if receipt is None or not target:
        return
    row, request_id, call_id = receipt
    if row.project_id != pid:
        return
    pending = session.info.setdefault("vks_sync_links", set())
    marker = (kind, str(target), role)
    if marker in pending:
        return
    pending.add(marker)
    exists = session.scalar(select(OperationLink.id).where(
        OperationLink.sync_id == row.id,
        OperationLink.target_kind == kind, OperationLink.target_id == str(target), OperationLink.role == role,
    ))
    if not exists:
        session.add(OperationLink(
            project_id=pid, sync_id=row.id, target_kind=kind, target_id=str(target), role=role,
            request_id=request_id, call_id=call_id, stable_id=stable_id, scope_id=scope_id, digest=digest,
        ))


def close_result(session, row):
    if row.state != "closing":
        return row.state
    if pending_job(session, row):
        return "closing"
    changed = session.scalar(select(OperationLink.id).where(
        OperationLink.sync_id == row.id, OperationLink.target_kind != "job",
        OperationLink.role.in_(("created", "legacy_graph_saved", "named")),
    ).limit(1))
    failed_job = session.scalar(jobs(session, row).where(
        Job.state.in_(("failed", "cancelled")),
        or_(Job.input_json["_integration_optional"].as_boolean().is_(None),
            Job.input_json["_integration_optional"].as_boolean().is_(False)),
    ).limit(1))
    failed_operation = session.scalar(select(SyncOperation.operation_id).where(
        SyncOperation.sync_id == row.id, SyncOperation.required.is_(True), SyncOperation.state == "failed",
    ).limit(1))
    if row.outcome in ("failed", "cancelled") or failed_job or failed_operation:
        return "partial" if changed else (row.outcome if row.outcome != "completed" else "failed")
    return "completed" if changed else "no_changes"


def finalize_closing(session, row):
    if row.state != "closing":
        return
    state = close_result(session, row)
    if state != "closing":
        row.state = state
        row.closed_at = now()
        touched(row)


def reconcile_ready(service):
    query = select(SyncSession).where(
        SyncSession.state == "closing", ~pending_jobs(SyncSession.id).exists(),
    ).order_by(SyncSession.close_requested_at, SyncSession.id).limit(50)
    with ReadingService(service).db() as session:
        if session.scalar(query.with_only_columns(SyncSession.id)) is None:
            return
    # Take only session locks here, after the job transaction has committed.
    with service.db() as session:
        for row in session.scalars(query.with_for_update(skip_locked=True)):
            finalize_closing(session, row)


def event_view(row):
    return EventView.model_validate(row, from_attributes=True)


def graph_receipt(service, session, actor, pid, link):
    from .business_graph_generation import read_graph_object
    from .business_graphs import BusinessGraphService
    from .versioning.service import VersionService

    versions = VersionService(service)
    release = versions._named(session, pid, link.scope_id)
    proposal = read_graph_object(service.objects, session, release, link.stable_id, link.target_id, link.digest)
    graphs = BusinessGraphService(service)
    analysis, release = graphs.reading.baseline(session, actor, pid, release_id=release.id, graph=True)
    choices, _ = graphs.reading.selections(session, analysis, release)
    if (graphs._menu_page(session, actor, pid, choices, proposal.graph.menu) is None
        or any(len(graphs._evidence(session, actor, pid, choices, rows)) != len(rows)
               for rows in (proposal.graph.evidence, proposal.inputs))):
        raise missing()
    return analysis, release, choices, proposal


def visible_link(service, session, actor, link):
    pid = link.project_id
    if link.target_kind == "document":
        revision = session.get(Revision, link.target_id)
        return bool(revision and service._visible_revision(session, actor, pid, revision, link.scope_id))
    if link.target_kind in ("job", "graph_scan"):
        if link.target_kind == "graph_scan" and not all(
            service._can(session, actor, pid, scope) for scope in ("source:read", "trace:read")
        ):
            return False
        job = session.get(Job, link.target_id)
        return bool(job and job.project_id == pid and (
            job.created_by == actor.id or service._can(session, actor, pid, "audit:read")
        ))
    versions_allowed = all(service._can(session, actor, pid, scope) for scope in ("source:read", "trace:read"))
    if not versions_allowed:
        return False
    from .versioning.service import VersionService

    versions = VersionService(service)
    try:
        if link.target_kind == "commit":
            versions._commit(session, pid, link.target_id)
        elif link.target_kind == "release":
            release = versions._named(session, pid, link.target_id)
            if release.storage_format == "legacy_manifest":
                service._saved_snapshot(session, actor, release)
        elif link.target_kind == "graph":
            graph_receipt(service, session, actor, pid, link)
        return True
    except (DomainError, ContentUnavailable, CorruptObject):
        return False


def original_sync(service, session, actor, link):
    if link.role != "replayed":
        return None
    query = select(OperationLink.sync_id).join(SyncSession, SyncSession.id == OperationLink.sync_id).where(
        OperationLink.project_id == link.project_id, OperationLink.target_kind == link.target_kind,
        OperationLink.target_id == link.target_id, OperationLink.scope_id == link.scope_id,
        OperationLink.role.in_(("created", "named", "legacy_graph_saved")),
        OperationLink.created_at <= link.created_at, OperationLink.sync_id != link.sync_id,
    )
    if not service._can(session, actor, link.project_id, "audit:read"):
        assigned = binding(session, link.project_id, actor)
        if not assigned or assigned.inactive:
            return None
        query = query.where(SyncSession.client_id == assigned.client_id, SyncSession.identity_ref == actor.credential_id)
    return session.scalar(query.order_by(OperationLink.created_at, OperationLink.id).limit(1))


def change_view(service, session, actor, link):
    title = None
    if link.target_kind == "document":
        title = session.get(Revision, link.target_id).name
    elif link.target_kind == "graph":
        title = link.stable_id
    return ChangeView(
        job_state=session.get(Job, link.target_id).state if link.target_kind == "graph_scan" else None,
        kind=link.target_kind, target_id=link.target_id, role=link.role, stable_id=link.stable_id,
        scope_id=link.scope_id, digest=link.digest, request_id=link.request_id, call_id=link.call_id,
        title=title, original_sync_id=original_sync(service, session, actor, link), created_at=link.created_at,
    )


def visible_failure_target(service, session, actor, pid, target):
    action, ids, key = target.get("action"), target.get("ids", []), target.get("graph")
    if action == "document" and len(ids) == 2 and service._can(session, actor, pid, "knowledge:read"):
        selection = session.get(Selection, tuple(ids))
        revision = session.get(Revision, selection.entity_revision_id) if selection else None
        entity = session.get(Entity, ids[1]) if revision else None
        if entity and entity.type == "document" and service._visible_revision(session, actor, pid, revision, ids[0]):
            return ids, None
    if action == "graph" and len(ids) == 1 and key:
        from .business_graph_authoring import GraphAuthoring
        from .business_graphs import BusinessGraphService

        try:
            GraphAuthoring(BusinessGraphService(service))._read(session, actor, pid, key, ids[0])
        except (DomainError, ContentUnavailable, CorruptObject):
            pass
        else:
            return ids, key
    return [], None


def sync_view(service, session, actor, row, *, detail=False, events_offset=0, changes_offset=0, failures_offset=0):
    state = "interrupted" if expired(session, row) else row.state
    # A closing or finished outcome can disclose hidden work. Users without the
    # whole-project scope see the lifecycle and the independently visible links.
    if (
        actor.credential_id != row.identity_ref and state not in ("active", "interrupted", "closing")
        and not all(service._can(session, actor, row.project_id, scope) for scope in ("source:read", "trace:read"))
    ):
        state = "closed"
    result = SyncView(
        id=row.id, title=row.title, client_label=row.client_label, client_id=row.client_id, state=state,
        row_version=row.row_version, created_at=row.created_at, last_activity_at=row.last_activity_at,
        closed_at=row.closed_at,
    )
    if detail:
        own_operation = actor.credential_id == row.identity_ref and service._can(
            session, actor, row.project_id, "knowledge:edit",
        )
        full_audit = all(service._can(session, actor, row.project_id, scope)
                         for scope in ("audit:read", "source:read", "trace:read"))
        if own_operation or full_audit:
            failures = list(session.scalars(select(SyncOperation).where(
                SyncOperation.sync_id == row.id, SyncOperation.required.is_(True), SyncOperation.state == "failed",
            ).order_by(SyncOperation.updated_at.desc(), SyncOperation.operation_id.desc())
             .offset(failures_offset).limit(31)))
            for operation in failures[:30]:
                target = operation.write_target or {}
                ids, graph_key = visible_failure_target(service, session, actor, row.project_id, target)
                result.failures.append(FailedOperationView(
                    id=operation.operation_id, action=target.get("action"), target_ids=ids, graph_key=graph_key,
                    error_code=operation.error_code or "VKS_INTERNAL_ERROR", updated_at=operation.updated_at,
                ))
            result.failures_more = len(failures) > 30
        events = list(session.scalars(select(SyncEvent).where(SyncEvent.sync_id == row.id)
                     .order_by(SyncEvent.sequence).offset(events_offset).limit(31)))
        result.events = [event_view(event) for event in events[:30]]
        result.events_more = len(events) > 30
        query = select(OperationLink).where(OperationLink.sync_id == row.id)
        if not all(service._can(session, actor, row.project_id, scope) for scope in ("source:read", "trace:read")):
            query = query.where(OperationLink.target_kind.in_(("document", "job")))
        links = session.scalars(
            query.order_by(OperationLink.created_at, OperationLink.id).execution_options(yield_per=64),
        )
        skipped = 0
        for link in links:
            if not visible_link(service, session, actor, link):
                continue
            if skipped < changes_offset:
                skipped += 1
                continue
            if len(result.changes) == 30:
                result.changes_more = True
                break
            result.changes.append(change_view(service, session, actor, link))
    return result


def cursor_scope(*fields):
    return sha256(repr(fields).encode()).hexdigest()[:20]


def bounded_page(query, model, cursor, limit, scope, *, ascending=False):
    if cursor:
        fingerprint, separator, marker = cursor.partition(":")
        created, slash, row_id = marker.partition("/")
        if fingerprint != scope or not separator or not slash or len(created) > 40 or len(row_id) != 36:
            raise DomainError("VKS_INVALID_INPUT", "分页游标与当前范围不一致", 422)
        position, boundary = tuple_(model.created_at, model.id), tuple_(created, row_id)
        query = query.where(position > boundary if ascending else position < boundary)
    ordering = (model.created_at, model.id) if ascending else (model.created_at.desc(), model.id.desc())
    return query.order_by(*ordering).limit(None if limit is None else limit + 1)


def next_cursor(rows, limit, scope):
    return f"{scope}:{rows[limit - 1].created_at}/{rows[limit - 1].id}" if len(rows) > limit else None


def install_sync_routes(app, service, actor, envelope):
    actor_dependency = Depends(actor)
    path = PREFIX + "/sync-sessions"
    reading = ReadingService(service)

    @app.post(path, status_code=201, response_model=PrototypeEnvelope[SyncView])
    def begin(pid: str, payload: SyncBegin, request: Request, response: Response, a=actor_dependency,
              idempotency_key: str = Header(..., min_length=1, max_length=90)):
        with service.db() as session:
            assigned = own_binding(service, session, a, pid, discover=True)
            created = False

            def create():
                nonlocal created
                row = SyncSession(
                    id=uid(), project_id=pid, client_id=assigned.client_id, identity_ref=a.credential_id,
                    client_label=assigned_label(session, assigned), title=payload.title,
                )
                session.add(row)
                session.flush()
                created = True
                return {"id": row.id}

            reply = service.idem(session, a, pid, "sync.begin", idempotency_key, payload.model_dump(), create)
            row = own_row(session, a, pid, reply["id"], assigned)
            if not created:
                response.status_code = 200
            if context := REQUEST.get():
                context.verified_sync = row.id
            return envelope(request, sync_view(service, session, a, row))

    @app.post(path + "/{sid}/events", response_model=PrototypeEnvelope[EventView])
    def progress(pid: str, sid: UUID, payload: SyncProgress, request: Request, a=actor_dependency):
        with service.db() as session:
            assigned = own_binding(service, session, a, pid)
            row = own_row(session, a, pid, sid, assigned, lock=True)
            if context := REQUEST.get():
                context.verified_sync = row.id
            found = session.scalar(select(SyncEvent).where(SyncEvent.sync_id == row.id, SyncEvent.event_key == payload.event_key))
            if found:
                if (found.phase, found.done, found.total) != (payload.phase, payload.done, payload.total):
                    raise conflict("阶段键已用于不同进度")
                return envelope(request, event_view(found))
            verify_open(session, row)
            sequence = (session.scalar(select(func.max(SyncEvent.sequence)).where(SyncEvent.sync_id == row.id)) or 0) + 1
            if sequence > 10000:
                raise DomainError("VKS_LIMIT_EXCEEDED", "同步阶段记录达到上限", 413)
            event = SyncEvent(project_id=pid, sync_id=row.id, sequence=sequence, **payload.model_dump())
            session.add(event)
            touched(row)
            session.flush()
            return envelope(request, event_view(event))

    @app.post(path + "/{sid}/complete", response_model=PrototypeEnvelope[SyncView])
    def complete(pid: str, sid: UUID, payload: SyncComplete, request: Request, response: Response, a=actor_dependency):
        with service.db() as session:
            # Existing sessions can finish during the creation freeze.
            service.require(session, a, pid, "knowledge:edit")
            assigned = binding(session, pid, a)
            if not assigned or assigned.inactive:
                raise missing()
            row = own_row(session, a, pid, sid, assigned, lock=True)
            if context := REQUEST.get():
                context.verified_sync = row.id
            if row.completion_key:
                if (row.completion_key, row.outcome) != (payload.completion_key, payload.outcome):
                    raise conflict("该会话已收到其他结束请求")
            else:
                row.completion_key, row.outcome = payload.completion_key, payload.outcome
                row.close_requested_at = now()
                row.state = "closing"
                touched(row)
            finalize_closing(session, row)
            if row.state == "closing":
                response.status_code = 202
            return envelope(request, sync_view(service, session, a, row))

    @app.post(path + "/{sid}/resume", response_model=PrototypeEnvelope[SyncView])
    def resume(pid: str, sid: UUID, payload: SyncResume, request: Request, a=actor_dependency):
        with service.db() as session:
            assigned = own_binding(service, session, a, pid)
            row = get_row(session, pid, sid, lock=True)
            if row.client_id != assigned.client_id:
                raise missing()
            changed_identity = row.identity_ref != a.credential_id
            if changed_identity and not payload.takeover:
                raise missing()
            service._version(row.row_version, payload.row_version)
            if not expired(session, row):
                raise conflict("只有失联且未封口的会话可恢复")
            if changed_identity:
                previous = session.get(ClientBinding, (pid, row.identity_ref))
                if not previous or not previous.inactive or previous.client_id != row.client_id:
                    raise conflict("旧凭据尚未停用或归属待核实")
                service.audit(session, a, pid, "integration.sync.takeover", row.id, metadata={"client_id": row.client_id})
                row.identity_ref = a.credential_id
            touched(row)
            return envelope(request, sync_view(service, session, a, row))

    def detail_row(session, actor, pid, sid, *, lock=False):
        service.require(session, actor, pid)
        row = get_row(session, pid, sid, lock)
        if not service._can(session, actor, pid, "audit:read"):
            assigned = binding(session, pid, actor)
            if not assigned or assigned.inactive or assigned.client_id != row.client_id or row.identity_ref != actor.credential_id:
                raise missing()
        if context := REQUEST.get():
            context.verified_sync = row.id
        return row

    @app.get(path + "/{sid}", response_model=PrototypeEnvelope[SyncView])
    def detail(pid: str, sid: UUID, request: Request, offset: int = Query(0, ge=0, le=10000),
               events_offset: int | None = Query(None, ge=0, le=10000),
               changes_offset: int | None = Query(None, ge=0, le=10000),
               failures_offset: int = Query(0, ge=0, le=10000), a=actor_dependency):
        paging = {
            "events_offset": offset if events_offset is None else events_offset,
            "changes_offset": offset if changes_offset is None else changes_offset,
            "failures_offset": failures_offset,
        }
        with reading.db() as session:
            row = detail_row(session, a, pid, sid)
            if row.state != "closing" or pending_job(session, row):
                return envelope(request, sync_view(service, session, a, row, detail=True, **paging))
        with service.db() as session:
            row = detail_row(session, a, pid, sid, lock=True)
            finalize_closing(session, row)
            return envelope(request, sync_view(service, session, a, row, detail=True, **paging))

    @app.get(path + "/{sid}/document-revisions/{rid}")
    def document_revision(pid: str, sid: UUID, rid: UUID, request: Request, a=actor_dependency):
        from .documents import DocumentService

        with reading.db() as session:
            service.require(session, a, pid, "audit:read")
            row = get_row(session, pid, sid)
            link = session.scalar(select(OperationLink).where(
                OperationLink.sync_id == row.id, OperationLink.project_id == pid,
                OperationLink.target_id == str(rid), OperationLink.target_kind == "document",
            ).limit(1))
            if not link or not visible_link(service, session, a, link):
                raise missing()
            revision = session.get(Revision, link.target_id)
            document = session.get(Entity, revision.entity_id)
            if not document or document.project_id != pid or document.id != link.stable_id or document.type != "document":
                raise missing()
            worker = DocumentService(service)
            chapters = [
                chapter for chapter in worker._sections(session, document, revision)
                if service._visible_revision(session, a, pid, chapter, link.scope_id)
            ]
            # Require the same rights for the full original as the normal document reader.
            if not service._can(session, a, pid, "knowledge:edit"):
                original = worker.read_revision(a, document.id, revision.id)
            else:
                original = worker._dto(session, document, revision, sections=chapters)
            return envelope(request, {"title": revision.name, **original})

    @app.get(path)
    def history(pid: str, request: Request, client: UUID | None = None, cursor: str = Query("", max_length=110),
                limit: int = Query(30, ge=1, le=100), a=actor_dependency):
        with reading.db() as session:
            service.require(session, a, pid, "audit:read")
            query = select(SyncSession).where(SyncSession.project_id == pid)
            if client:
                query = query.where(SyncSession.client_id == str(client))
            scope = cursor_scope(pid, a.id, "sync", client)
            rows = list(session.scalars(bounded_page(query, SyncSession, cursor, limit, scope)))
            return envelope(request, [sync_view(service, session, a, row) for row in rows[:limit]],
                            next_cursor=next_cursor(rows, limit, scope))


def assigned_label(session, assigned):
    from .integration_models import ExternalClient

    return session.get(ExternalClient, assigned.client_id).label
