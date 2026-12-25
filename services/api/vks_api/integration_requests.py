"""Bounded observations from verified API identities and the in-process Site gateway."""

import logging
import os
import re
import sqlite3
from collections import Counter, OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic
from uuid import UUID

from sqlalchemy import create_engine, delete, event, func, select, text, tuple_, update
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from .connector_source import ROOT  # noqa: F401 - load the shared connector

# isort: split
from vks_connect.observation import CALL_HEADER, HostedCall, from_header, secret
from vks_connect.sync import SYNC_OPERATION_PATTERN

# isort: split
from .integration_activity import check_eligible
from .integration_identity import observe_binding
from .integration_models import AccessHour, AccessRequest, ClientBinding, ExternalClient
from .models import now, uid
from .reading import ReadingService
from .service import Actor, DomainError

SITE_CALL = ContextVar("vks_site_call", default=None)
REQUEST = ContextVar("vks_integration_request", default=None)
ERROR_CODE = re.compile(r"VKS_[A-Z_]{1,58}")
SYNC_OPERATION_ID = re.compile(SYNC_OPERATION_PATTERN)


@dataclass
class RequestContext:
    id: str
    read_snapshot: object | None = field(default=None, repr=False, init=False)
    started: str = field(default_factory=now)
    clock: float = field(default_factory=monotonic)
    actor: Actor | None = None
    authorized: bool = False
    project: str | None = None
    sync: str | None = None
    verified_sync: str | None = None
    error_code: str | None = None
    hosted: HostedCall | None = None
    write_scope: str | None = None
    write_action: str | None = None
    write_targets: tuple[str, ...] = ()
    write_graph: str | None = None
    write_key: str | None = None
    explicit_operation: bool = False
    optional: bool = False


@dataclass
class SiteCall:
    operation: str
    id: str = field(default_factory=uid)
    started: str = field(default_factory=now)
    clock: float = field(default_factory=monotonic)
    children: list = field(default_factory=list)
    status: int = 200
    error_code: str | None = None


def iso_before(delta):
    return (datetime.now(UTC) - delta).isoformat().replace("+00:00", "Z")


def elapsed(clock):
    return int((monotonic() - clock) * 1000)


def code_or_none(code):
    return code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else None


def retention_days(name, default):
    result = int(os.getenv(name, str(default)))
    if result < 1:
        raise ValueError(f"{name} must be a positive number of days")
    return result


class RequestCollector:
    def __init__(self, service):
        self.service = service
        self.enabled = os.getenv("VKS_INTEGRATION_REQUESTS", "1") == "1"
        self.request_days = retention_days("VKS_INTEGRATION_REQUEST_RETENTION_DAYS", 14)
        self.hour_days = retention_days("VKS_INTEGRATION_HOUR_RETENTION_DAYS", 180)
        self.queue = Queue(maxsize=1024)
        self.stop = Event()
        self.lock = Lock()
        self.gaps = OrderedDict()
        self.thread = None
        self.lifetimes = 0

    def record(self, rows):
        if self.enabled:
            try:
                self.queue.put_nowait(rows)
            except Full:
                self.drop(rows)

    def drop(self, rows):
        with self.lock:
            for pid, count in Counter(row["project_id"] for row in rows).items():
                self.gaps[pid] = self.gaps.pop(pid, 0) + count
                if len(self.gaps) > 128:
                    self.gaps.popitem(last=False)

    def dropped(self, pid):
        with self.lock:
            return self.gaps.get(pid, 0)

    def run(self):
        engine = self.service.engine
        sqlite = engine.dialect.name == "sqlite"
        if sqlite and engine.url.database in (None, "", ":memory:"):
            self.flush(self.service.db)
            return
        writer = create_engine(
            engine.url, pool_size=1, max_overflow=0,
            connect_args={"timeout": 0.5} if sqlite else {},
        )
        if sqlite:
            @event.listens_for(writer, "connect")
            def configure(connection, _record):
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA synchronous=FULL")
        sessions = sessionmaker(writer)

        @contextmanager
        def transaction():
            self.service._check_data_volume()
            with sessions.begin() as session:
                if sqlite:
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                yield session

        try:
            self.flush(transaction)
        finally:
            writer.dispose()

    def _persist(self, transaction, rows):
        # Retrying in a new transaction is safe: only newly inserted request IDs count.
        # A large workspace snapshot can hold the writer lock for tens of
        # seconds. Keep this one bounded batch, never requeue duplicates.
        for delay in (0.05, 0.15, 0.4, 0.8, 1.6, *([2.0] * 20), None):
            try:
                with transaction() as session:
                    persist_observations(session, rows)
                return
            except OperationalError as exc:
                code = getattr(exc.orig, "sqlite_errorcode", 0) or 0
                if code & 0xff not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or delay is None:
                    raise
                if self.stop.wait(delay):
                    raise

    def flush(self, transaction):
        last_cleanup = monotonic()
        while not self.stop.is_set() or not self.queue.empty():
            rows = []
            try:
                first = self.queue.get(timeout=0.2)
                if first is None:
                    continue
                rows.extend(first)
                deadline = monotonic() + 0.035
                while len(rows) < 100 and (remaining := deadline - monotonic()) > 0:
                    batch = self.queue.get(timeout=remaining)
                    if batch is None:
                        break
                    rows.extend(batch)
            except Empty:
                pass
            if rows:
                try:
                    self._persist(transaction, rows)
                except (DomainError, OSError, SQLAlchemyError) as exc:
                    self.drop(rows)
                    logging.getLogger(__name__).warning(
                        "Integration observation flush failed (%s, %s, %d rows)", type(exc).__name__,
                        getattr(getattr(exc, "orig", None), "sqlite_errorname", "unknown"), len(rows),
                    )
            if monotonic() - last_cleanup > 300:
                last_cleanup = monotonic()
                try:
                    self.cleanup(transaction)
                except (DomainError, OSError, SQLAlchemyError) as exc:
                    logging.getLogger(__name__).warning("Integration observation cleanup failed (%s)", type(exc).__name__)

    def cleanup(self, transaction, *, budget=0.25):
        deadline = monotonic() + budget
        batch_size = 1000
        expired = select(AccessRequest.id).where(
            AccessRequest.created_at < iso_before(timedelta(days=self.request_days)),
        ).order_by(AccessRequest.created_at, AccessRequest.id).limit(batch_size)
        hour_pk = (AccessHour.project_id, AccessHour.hour, AccessHour.origin, AccessHour.state)
        old_hours = select(*hour_pk).where(
            AccessHour.hour < iso_before(timedelta(days=self.hour_days))[:13],
        ).order_by(AccessHour.hour, AccessHour.project_id, AccessHour.origin, AccessHour.state).limit(batch_size)
        deletions = [
            delete(AccessRequest).where(AccessRequest.id.in_(expired)),
            delete(AccessHour).where(tuple_(*hour_pk).in_(old_hours)),
        ]
        while deletions and monotonic() < deadline and not self.stop.is_set():
            for statement in deletions[:]:
                with transaction() as session:
                    count = session.execute(statement.execution_options(synchronize_session=False)).rowcount
                if count < batch_size:
                    deletions.remove(statement)
                if monotonic() >= deadline:
                    break

    @contextmanager
    def running(self):
        with self.lock:
            self.lifetimes += 1
            if self.enabled and self.lifetimes == 1:
                self.stop.clear()
                self.thread = Thread(target=self.run, daemon=True, name="vks-request-collector")
                self.thread.start()
        try:
            yield
        finally:
            with self.lock:
                self.lifetimes -= 1
                thread = self.thread if self.lifetimes == 0 else None
                if thread:
                    self.stop.set()
                    try:
                        self.queue.put_nowait(None)
                    except Full:
                        pass
            if thread:
                thread.join(timeout=2)


def prepare_record_batch(session, rows):
    identities = {(row["project_id"], row["_identity_ref"]) for row in rows if row.get("_identity_ref")}
    bindings = {key: observe_binding(session, *key) for key in sorted(identities)}
    result = {}
    for row in rows:
        values = {"sync_id": None, **row, "check_kind": None}
        identity = values.pop("_identity_ref", None)
        if identity:
            assigned = bindings[row["project_id"], identity]
            if assigned and assigned.active_from <= row["created_at"] and (
                assigned.inactive_at is None or row["created_at"] < assigned.inactive_at
            ):
                values["client_id"] = assigned.client_id
        result[row["id"]] = values
    # Only an explicitly configured client can mark future reads. Ignore caller-provided
    # hints, the client display name and loopback addresses (also used by proxies).
    candidates = [
        row for row in result.values()
        if row.get("client_id") and check_eligible(row["operation"], row["parent_id"], row["sync_id"])
    ]
    if candidates:
        defaults = dict(session.execute(select(ExternalClient.id, ExternalClient.check_kind).where(
            ExternalClient.id.in_({row["client_id"] for row in candidates}),
            ExternalClient.check_kind.is_not(None),
        )).all())
        for row in candidates:
            row["check_kind"] = defaults.get(row["client_id"])
    return result


def dialect_insert(session):
    if session.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


def persist_observations(session, rows):
    table = AccessRequest.__table__
    records = prepare_record_batch(session, rows)
    parents = sorted({
        row["parent_id"] or row["id"] for row in records.values()
        if row["origin"] == "gateway" or (row["origin"] == "gateway_child" and row["sync_id"])
    })
    if session.bind.dialect.name == "postgresql":
        # A parent and child can be flushed by separate API workers.
        for parent in parents:
            lock = int.from_bytes(sha256(f"vks-observation:{parent}".encode()).digest()[:8], "big", signed=True)
            session.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": lock})
    inserted = set(session.scalars(dialect_insert(session)(table).values(list(records.values()))
        .on_conflict_do_nothing(index_elements=["id"]).returning(table.c.id)))
    aggregate_attempts(session, [records[row_id] for row_id in inserted])
    if parents:
        child = table.alias("child")
        verified = select(func.min(child.c.sync_id)).where(
            child.c.parent_id == table.c.id, child.c.project_id == table.c.project_id,
            child.c.origin == "gateway_child", child.c.sync_id.is_not(None),
        ).having(func.count(func.distinct(child.c.sync_id)) == 1).scalar_subquery()
        session.execute(update(table).where(
            table.c.id.in_(parents), table.c.origin == "gateway", table.c.parent_id.is_(None),
            table.c.sync_id.is_(None), verified.is_not(None),
        ).values(sync_id=verified, check_kind=None))


def aggregate_attempts(session, rows):
    totals = Counter(
        (row["project_id"], row["created_at"][:13], row["origin"], row["state"])
        for row in rows if row["parent_id"] is None
    )
    if totals:
        table = AccessHour.__table__
        update = dialect_insert(session)(table).values([
            {"project_id": pid, "hour": hour, "origin": origin, "state": state, "attempts": count}
            for (pid, hour, origin, state), count in sorted(totals.items())
        ])
        session.execute(update.on_conflict_do_update(
            index_elements=["project_id", "hour", "origin", "state"],
            set_={"attempts": table.c.attempts + update.excluded.attempts},
        ))


def identify(request, actor):
    context = REQUEST.get()
    if context is None:
        return
    context.actor = actor
    context.project = request.path_params.get("pid") or request.path_params.get("project_id")
    if not actor.human and (value := request.headers.get(CALL_HEADER)):
        verified = from_header(value, secret(), request.headers.get("authorization", "")[7:])
        if verified and verified.project == context.project:
            from .mcp_gateway import TOOLS

            if verified.name in TOOLS:
                context.hosted = verified
    operation = request.headers.get("x-vks-sync-operation")
    optional = request.headers.get("x-vks-sync-optional")
    if reference := request.headers.get("x-vks-sync-session"):
        from .integration_sync import SYNC_PATHS

        path = getattr(request.scope.get("route"), "path", "")
        action = SYNC_PATHS.get((request.method, path))
        if not action or not context.project:
            raise DomainError("VKS_INVALID_INPUT", "此操作不接受同步会话", 422)
        try:
            context.sync = str(UUID(reference))
        except ValueError:
            raise DomainError("VKS_INVALID_INPUT", "同步会话标识无效", 422) from None
        if (operation is not None and not SYNC_OPERATION_ID.fullmatch(operation)) or optional not in (None, "1"):
            context.sync = None
            raise DomainError("VKS_INVALID_INPUT", "同步操作标识或可选设置无效", 422)
        context.write_scope = f"{request.method} {request.url.path}"
        context.write_action = action
        context.write_graph = request.path_params.get("graph_key")
        context.write_key = operation or request.headers.get("idempotency-key") or context.id
        context.explicit_operation = operation is not None
        context.optional = optional == "1"
    elif operation is not None or optional is not None:
        raise DomainError("VKS_INVALID_INPUT", "同步操作必须指定同步会话", 422)


def binding(session, project, actor):
    return session.get(ClientBinding, (project, actor.credential_id)) if actor.credential_id else None


def observe_rest(collector, request, context, status):
    a, pid = context.actor, context.project
    route = getattr(request.scope.get("route"), "path", "")
    call = SITE_CALL.get()
    if not collector.enabled or not a or a.human or not pid or not route or route.endswith("/tasks"):
        return
    if "/integrations/" in route and not call and not context.hosted:
        return
    if route.endswith("/internal-calls"):
        return
    if not context.authorized:
        try:
            with ReadingService(collector.service).db() as session:
                if not collector.service._can(session, a, pid, "knowledge:read"):
                    return
        except (DomainError, OSError, SQLAlchemyError):
            return
    row = {
        "id": context.id, "created_at": context.started, "project_id": pid,
        "client_id": None, "_identity_ref": a.credential_id,
        "sync_id": context.verified_sync, "parent_id": call.id if call else context.hosted.id if context.hosted else None,
        "origin": "site_child" if call else "gateway_child" if context.hosted else "rest", "operation": f"{request.method} {route}",
        "duration_ms": elapsed(context.clock), "http_status": status, "error_code": context.error_code,
        "state": "accepted" if status == 202 else "succeeded" if status < 400 else "failed",
    }
    if call:
        if len(call.children) < 32:
            call.children.append(row)
        else:
            collector.drop([row])
    else:
        collector.record([row])


@contextmanager
def observe_site(collector, operation):
    call = SiteCall(operation)
    token = SITE_CALL.set(call)
    try:
        yield call
    except BaseException:
        call.status = 500 if call.status == 200 else call.status
        raise
    finally:
        SITE_CALL.reset(token)
        if call.children:
            first = call.children[0]
            sync_ids = {row["sync_id"] for row in call.children if row["sync_id"]}
            success = call.status < 400 and call.error_code is None
            collector.record([{
                "id": call.id, "project_id": first["project_id"], "client_id": first["client_id"],
                "_identity_ref": first["_identity_ref"],
                "sync_id": next(iter(sync_ids)) if len(sync_ids) == 1 else None,
                "parent_id": None, "origin": "site", "operation": call.operation,
                "created_at": call.started, "duration_ms": elapsed(call.clock), "http_status": call.status,
                "error_code": call.error_code,
                "state": ("accepted" if any(row["state"] == "accepted" for row in call.children) else "succeeded")
                if success else "failed",
            }, *call.children])


def install_gateway_observation(app, service, actor, envelope, collector):
    from typing import Annotated, Literal

    from fastapi import Depends, Request
    from pydantic import BaseModel, ConfigDict, Field

    class Outcome(BaseModel):
        model_config = ConfigDict(extra="forbid")
        outcome: Literal["succeeded", "failed", "accepted"]
        error_code: str | None = Field(default=None, max_length=64)

    @app.post("/api/v5/projects/{pid}/integrations/internal-calls", include_in_schema=False)
    def finish(pid: str, payload: Outcome, request: Request, a: Annotated[Actor, Depends(actor)]):
        context = REQUEST.get()
        call = context.hosted if context else None
        if not call:
            raise DomainError("VKS_NOT_FOUND", "未找到接入", 404)
        with ReadingService(service).db() as session:
            service.require(session, a, pid)
        stamp = datetime.fromtimestamp(call.started / 1000, UTC).isoformat().replace("+00:00", "Z")
        collector.record([{
            "id": call.id, "created_at": stamp, "parent_id": None, "project_id": pid,
            "client_id": None, "_identity_ref": a.credential_id,
            "origin": "gateway", "operation": call.name, "http_status": 200, "state": payload.outcome,
            "error_code": code_or_none(payload.error_code),
            "duration_ms": max(0, int(datetime.now(UTC).timestamp() * 1000) - call.started),
        }])
        return envelope(request, {"observed": True})
