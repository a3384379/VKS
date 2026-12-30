from __future__ import annotations
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlite3 import SQLITE_FULL
from threading import RLock, Event, Thread
import logging
import threading
import errno
import hashlib
import io
import json
import os
import secrets
import zipfile
from sqlalchemy import create_engine, select, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.pool import StaticPool
from .models import *
from . import identity as team_identity

READ = "knowledge:read"
ALL_SCOPES = {
    READ,
    "project:manage",
    "source:read",
    "trace:read",
    "source:import",
    "analysis:run",
    "links:propose",
    "knowledge:edit",
    "knowledge:edit",
    "capture:run",
    "knowledge:export",
    "audit:read",
    "knowledge:edit",
}
MACHINE_SCOPES = ALL_SCOPES - {"project:manage"}
ROLE_SCOPES = {
    "viewer": {READ, "knowledge:export"},
    "editor": {READ, "knowledge:edit", "source:import", "analysis:run", "links:propose", "knowledge:export"},
    "maintainer": ALL_SCOPES,
    "admin": ALL_SCOPES,
}
WORKSPACE_CAPABILITIES = (
    "bundle_import",
    "explicit_bindings",
    "markdown",
    "openapi_index",
    "safe_explanation",
    "ready",
    "immutable_releases",
    "scoped_tokens",
    "mcp_stdio",
    "mcp_http_oauth",
    "java_spring_mybatis_ast",
    "immutable_scenarios",
    "controlled_browser_runner",
    "source_snapshots",
    "document_workflow",
    "version_proposals",
    "optional_model_gateway",
)
SOURCE_TYPES = {"symbol", "sql", "table"}
JOB_SCOPES = {
    "knowledge_task": "analysis:run",
    "import": "source:import",
    "import_preview": "source:import",
    "material_migrate": "knowledge:edit",
    "document_reference_rebuild": "knowledge:edit",
    "knowledge_change_prepare": "knowledge:edit",
    "knowledge_change_batch_prepare": "knowledge:edit",
    "knowledge_maintenance_run": "knowledge:edit",
    "associate_all": "knowledge:edit",
    "reassociation_preview": "knowledge:edit",
    "explanation_batch": "knowledge:edit",
    "index": "analysis:run",
    "generate_documents": "analysis:run",
    "suggest_links": "analysis:run",
    "detect_drift": "analysis:run",
    "capture": "capture:run",
    "prototype_preview": "capture:run",
    "export": "knowledge:export",
    "instance_backup": "project:manage",
    "historical_vector_index": "project:manage",
    "version_restore": "knowledge:edit",
    "version_compare": "knowledge:read",
    "graph_generation_preview": "knowledge:edit",
    "graph_evolution_scan": "knowledge:edit",
}
RELATION_TYPES = {
    "contains",
    "renders",
    "handler_of",
    "may_call",
    "observed_during",
    "confirmed_trigger",
    "implements",
    "maps_to_sql",
    "reads_table",
    "writes_table",
    "documents",
    "depends_on",
    "supersedes",
}


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def future(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class DomainError(Exception):
    def __init__(self, code, message, status=422, details=None, retryable=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}
        self.retryable = retryable


@dataclass(frozen=True)
class Actor:
    id: str
    scopes: frozenset[str]
    human: bool = False
    project_id: str | None = None
    credential_id: str | None = None
    csrf_token: str = ""


def storage_full_error(exc):
    source = exc.orig if isinstance(exc, OperationalError) else exc
    if (
        getattr(source, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))
        or getattr(source, "sqlite_errorcode", None) == SQLITE_FULL
        or getattr(source, "sqlstate", None) == "53100"
    ):
        return DomainError("VKS_STORAGE_FULL", "实例存储空间不足，请释放空间后重试。", 507, retryable=True)
    return None


class Service:
    def __init__(self, data_dir=None, database_url=None, *, initialize=True):
        from .knowledge_locator import studio_base_url
        from .object_store import ObjectStore
        from . import graph_evolution_models  # noqa: F401 - register tables
        from . import integration_models  # noqa: F401 - register tables
        from .versioning import models as versioning_models  # noqa: F401 - register tables

        self.studio_base_url = studio_base_url(os.getenv("VKS_STUDIO_BASE_URL", ""))
        # Register all mapped tables before migrations or first-boot create_all.
        from . import (  # noqa: F401 - mapped-table registration
            knowledge,
            scenarios,
            jobs,
            oauth,
            ai_gateway,
            documents,
            document_change_set_models,
            knowledge_maintenance_models,
            versions,
            relationships,
            modules,
            project_profile,
            materials,
            material_sync,
            document_presentation,
            diagram_statistics,
            bulk_association,
            prototype_scan,
            scan_pipeline,
        )

        self.data_dir = Path(data_dir or os.getenv("VKS_DATA_DIR", ".vks")).resolve()
        self.personal_mode = os.getenv("VKS_PERSONAL_MODE", "0") == "1"
        self.expected_instance_id = os.getenv("VKS_EXPECTED_INSTANCE_ID")
        self._check_data_volume()
        if initialize:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.data_dir.chmod(0o700)
        self.objects = ObjectStore(self.data_dir)
        from .versioning.prototype_files import PrototypeRuntimeCache

        self.prototype_runtime = PrototypeRuntimeCache()
        self.checkpoints = None
        if initialize:
            self.objects.directory.mkdir(exist_ok=True)
        from .connection import database_url as configured_database_url

        url = database_url or configured_database_url(f"sqlite:///{self.data_dir}/vks.db")
        args = {"check_same_thread": False, "timeout": 30} if url.startswith("sqlite") else {}
        opts = (
            {"poolclass": StaticPool}
            if url in ("sqlite://", "sqlite:///:memory:")
            else {
                "pool_size": max(5, int(os.getenv("VKS_DB_POOL_SIZE", "20"))),
                "max_overflow": 10,
            }
        )
        if url.startswith("sqlite") and "pool_size" in opts:
            # Prepared statements retain the last bindings (including large IN lists).
            # Reuse idle connections first instead of warming every page cache.
            args["cached_statements"] = 6
            opts["pool_use_lifo"] = True
        self.engine = create_engine(url, connect_args=args, **opts)
        from .read_projections import Projections
        self.projections = Projections(self)
        if url.startswith("sqlite"):

            @event.listens_for(self.engine, "connect")
            def sqlite_config(conn, record):
                from .versioning.storage import next_digest

                conn.create_function("vks_next_digest", 1, next_digest)
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA synchronous=FULL")
                if "pool_size" in opts:
                    # File-backed connections keep separate caches across
                    # requests. Bound idle readers without changing durability.
                    conn.execute("PRAGMA cache_size=-1024")
                conn.create_function(
                    "vks_casefold",
                    1,
                    lambda value: value.casefold() if isinstance(value, str) else "",
                    deterministic=True,
                )
                conn.create_function(
                    "vks_json_casefold",
                    1,
                    lambda value: canonical(json.loads(value)).casefold() if value is not None else "",
                    deterministic=True,
                )

        if initialize and url.startswith("sqlite"):
            with self.engine.connect() as connection:
                from .personal_migration import migrate_sqlite

                # WAL lets permission-scoped readers proceed while a short
                # writer transaction commits. FULL retains durable fsync;
                # in-memory SQLite retains its native journal mode.
                if url not in ("sqlite://", "sqlite:///:memory:"):
                    connection.exec_driver_sql("PRAGMA journal_mode=WAL")
                migrate_sqlite(connection)
                from .versioning.migration import migrate_sqlite_releases

                migrate_sqlite_releases(connection)
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                from .query_indexes import ensure_sqlite_query_indexes, install_sqlite_build_revisions

                # Existing SQLite tables need additive indexes before create_all
                # (which only creates indexes for newly created tables).
                ensure_sqlite_query_indexes(connection)
                Base.metadata.create_all(connection)
                from .query_indexes import install_endpoint_indexes, install_storage_reads

                from .read_projections import install
                install(connection)
                install_endpoint_indexes(connection)
                install_storage_reads(connection)
                install_sqlite_build_revisions(connection)
                from .versioning.migration import add_external_text_columns, migrate_sqlite_restore_receipts

                add_external_text_columns(connection)
                migrate_sqlite_restore_receipts(connection)
                if "quarantined_at" not in {
                    row[1] for row in connection.exec_driver_sql("PRAGMA table_info(v5_object_catalog)")
                }:
                    connection.exec_driver_sql("ALTER TABLE v5_object_catalog ADD COLUMN quarantined_at VARCHAR(40)")
                from .input_versions import install_sqlite

                install_sqlite(connection)
                from .graph_read_facts import install_sqlite as install_graph_read_facts

                install_graph_read_facts(connection)
                from .graph_progress_outline import install_sqlite as install_graph_progress_outline

                install_graph_progress_outline(connection)
                from .graph_progress_evidence import install_sqlite as install_graph_progress_evidence

                install_graph_progress_evidence(connection)
                if "metadata_json" not in {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(relation)")}:
                    connection.exec_driver_sql(
                        "ALTER TABLE relation ADD COLUMN metadata_json JSON NOT NULL DEFAULT '{}'"
                    )
                if "menu_groups" not in {
                    row[1] for row in connection.exec_driver_sql("PRAGMA table_info(prototype_settings)")
                }:
                    connection.exec_driver_sql(
                        "ALTER TABLE prototype_settings ADD COLUMN menu_groups JSON NOT NULL DEFAULT '{}'"
                    )
                connection.commit()
        elif initialize and os.getenv("VKS_AUTO_MIGRATE") == "1":
            Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(self.engine, expire_on_commit=False, info={"vks_objects": self.objects})
        self.objects.sessions = self.Session
        storage_marker = self.data_dir / "object-storage-format"
        self.catalogue_writes = os.getenv("VKS_OBJECT_STORAGE_FORMAT") == "vks-catalogue-1" or (
            storage_marker.is_file() and storage_marker.read_text().strip() == "vks-catalogue-1"
        )
        self.lock = RLock()
        self.stop = Event()
        self.thread = None
        self.pipeline_thread = None
        self.pipeline_lock = RLock()
        self.pipeline_executor = None
        self.pipeline_futures = {}
        self.maintenance_executor = None
        self.maintenance_futures = {}
        self.last_dispatch = {}
        self.bootstrap_token = self._private_setting(
            "bootstrap-token", lambda: os.getenv("VKS_BOOTSTRAP_TOKEN") or secrets.token_urlsafe(32)
        )
        self.owner_id = self._private_setting("owner-id", uid)

    def _check_data_volume(self):
        if not self.expected_instance_id:
            return
        identity = self.data_dir / "owner-id"
        try:
            if not identity.is_symlink() and identity.read_text(encoding="utf-8").strip() == self.expected_instance_id:
                return
        except (OSError, UnicodeError):
            pass
        raise DomainError("VKS_STORAGE_UNAVAILABLE", "实例数据卷不可用或实例标识不一致", 503, retryable=True)

    def _private_setting(self, name, generate):
        target = self.data_dir / name
        if not target.exists():
            temporary = self.data_dir / (".init-" + secrets.token_hex(12))
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w") as handle:
                    handle.write(generate())
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    pass
            finally:
                temporary.unlink(missing_ok=True)
        return target.read_text().strip()

    @contextmanager
    def db(self, *, bound=None):
        from .inference_pipeline import WRITE_SESSION

        shared = WRITE_SESSION.get()
        if shared is not None and shared[0] is self:
            yield shared[1]
            return
        with self.lock:
            self._check_data_volume()
            failure = None
            try:
                with self.Session(bind=bound if bound is not None else self.engine) as s, s.begin():
                    if self.engine.dialect.name == "sqlite":
                        connection = s.connection()
                        if self.checkpoints is not None:
                            self.checkpoints.prepare_writer(connection)
                        connection.exec_driver_sql("BEGIN IMMEDIATE")
                    from .versioning import tracking

                    tracking.start(s)
                    with self.objects.bound(s):
                        from .integration_sync import attach_transaction, finish_operation

                        operation = attach_transaction(self, s)
                        if operation is None:
                            yield s
                            self._check_data_volume()
                            tracking.finish(self, s)
                        else:
                            # Hold the session lock while rolling back a rejected business
                            # write and persisting its outcome independently of observations.
                            try:
                                with s.begin_nested():
                                    yield s
                                    self._check_data_volume()
                                    tracking.finish(self, s)
                            except Exception as exc:
                                failure = exc
                            finish_operation(s, operation, failure)
                if failure is not None:
                    raise failure
                for pid, aid in s.info.get("vks_changed_drafts", ()):
                    self.projections.changed(pid, aid)
            except StaleDataError as e:
                raise DomainError("VKS_VERSION_CONFLICT", "当前内容已更新，请重新加载", 412) from e
            except IntegrityError as e:
                raise DomainError("VKS_STATE_CONFLICT", "对象唯一性或引用约束冲突，请重新加载", 409) from e
            except (OperationalError, OSError) as e:
                if failure := storage_full_error(e):
                    raise failure from e
                raise

    def start_worker(self):
        from .jobs import dispatch_mode, run_local_pipeline, run_pending

        mode = dispatch_mode()
        if mode == "external" or (self.thread and self.thread.is_alive()):
            return
        self.stop.clear()

        def loop(tick):
            while not self.stop.wait(0.2):
                try:
                    tick()
                    self.last_dispatch[threading.current_thread().name] = now()
                except Exception as error:
                    logging.getLogger(__name__).error("Background dispatch failed (%s)", type(error).__name__)
                    self.stop.wait(1)

        self.thread = Thread(
            target=loop,
            args=(lambda: run_pending(self, run_pipeline=False, background=True),),
            daemon=True,
            name="vks-durable-dispatcher",
        )
        if mode == "local":
            self.pipeline_thread = Thread(
                target=loop, args=(lambda: run_local_pipeline(self),), daemon=True, name="vks-pipeline-dispatcher"
            )
            self.pipeline_thread.start()
        self.thread.start()
        self.read_worker = Thread(target=loop, args=(self.projections.idle,), daemon=True, name="vks-read-refresh")
        self.read_worker.start()

    def stop_worker(self):
        self.stop.set()
        if getattr(self, "read_worker", None):
            self.read_worker.join(timeout=5)
        if self.pipeline_thread:
            self.pipeline_thread.join(timeout=5)
        if self.thread:
            self.thread.join(timeout=5)
        with self.pipeline_lock:
            maintenance = self.maintenance_executor
            self.maintenance_executor = None
            executor = self.pipeline_executor
            self.pipeline_executor = None
        if maintenance:
            maintenance.shutdown(wait=True, cancel_futures=True)
            self.maintenance_futures.clear()
        if executor:
            # Drain in-flight model requests before the database is disposed.
            # Unstarted futures leave their durable jobs queued for next boot.
            executor.shutdown(wait=True, cancel_futures=True)
        with self.pipeline_lock:
            self.pipeline_futures.clear()

    def audit(self, s, actor, pid, action, rid, outcome="succeeded", metadata=None):
        if pid and actor and outcome == "succeeded":
            s.info.setdefault("v5_audit_actors", {})[pid] = (actor.id if isinstance(actor, Actor) else actor, action)
        s.add(
            Audit(
                project_id=pid,
                actor_id=actor.id if isinstance(actor, Actor) else actor,
                action=action,
                resource_id=rid,
                outcome=outcome,
                metadata_json=metadata or {},
            )
        )

    def login(self, token):
        return team_identity.bootstrap_login(self, token)

    def authenticate(self, secret, kind=None):
        if kind in (None, "token") and isinstance(secret, str) and secret.count(".") == 2:
            from .oauth import authenticate

            return authenticate(self, secret)
        return team_identity.authenticate(self, secret, kind)

    def session_data(self, actor):
        return team_identity.session_data(self, actor)

    def logout(self, actor):
        with self.db() as s:
            c = s.get(Credential, actor.credential_id)
            if c:
                c.revoked = True

    def require(self, s, actor, pid, scope=READ, *, include_scopes=False):
        from .inference_pipeline import CURRENT_PIPELINE
        from .jobs import PERSONAL_TASK

        pipeline = CURRENT_PIPELINE.get()
        if self.personal_mode and (
            PERSONAL_TASK.get() == (self, pid) or pipeline is not None and pipeline.service is self
        ):
            project = s.get(Project, pid)
            if project is None:
                raise DomainError("VKS_NOT_FOUND", "未找到对象", 404)
            return (project, None) if include_scopes else project
        authorized = team_identity.authorize_project(self, s, actor, pid, scope, include_scopes=include_scopes)
        from .integration_requests import REQUEST

        if (context := REQUEST.get()) and context.project == pid and context.actor == actor:
            context.authorized = True
        return authorized

    def _can(self, s, actor, pid, scope):
        transaction = s.get_transaction()
        if s.info.get("vks_permission_transaction") is not transaction:
            s.info["vks_permissions"] = {}
            s.info["vks_permission_transaction"] = transaction
        cache = s.info.setdefault("vks_permissions", {})
        key = (actor.id, actor.human, actor.project_id, actor.credential_id, actor.scopes, pid, scope)
        if key not in cache:
            try:
                self.require(s, actor, pid, scope)
                cache[key] = True
            except DomainError:
                cache[key] = False
        return cache[key]

    def _version(self, value, expected):
        if expected is None:
            raise DomainError("VKS_VERSION_CONFLICT", "需要 If-Match 版本", 412, {"current_version": value})
        if str(expected).strip('"') != str(value):
            raise DomainError(
                "VKS_VERSION_CONFLICT", "当前内容已更新，请重新加载后合并", 412, {"current_version": value}
            )

    def _idempotency_lock(self, s, actor, pid, operation, key):
        if not key or len(key) > 128:
            raise DomainError("VKS_INVALID_INPUT", "需要 1–128 字符的 Idempotency-Key")
        if self.engine.dialect.name == "postgresql":
            lock_key = int.from_bytes(
                hashlib.sha256(f"{pid}:{actor.id}:{operation}:{key}".encode()).digest()[:8], "big", signed=True
            )
            s.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key})

    def _idempotency_record(self, s, actor, pid, operation, key, payload_hash):
        ready = s.info.get("vks_ready_idempotency", {}) if operation == "interactive.binding.save" else {}
        identity = (pid, actor.id, operation, key)
        row = ready[identity] if identity in ready else s.scalar(
            select(Idempotency).where(
                Idempotency.project_id == pid,
                Idempotency.actor_id == actor.id,
                Idempotency.operation == operation,
                Idempotency.key == key,
            )
        )
        if row and row.payload_hash != payload_hash:
            raise DomainError("VKS_IDEMPOTENCY_CONFLICT", "相同幂等键对应不同内容", 409)
        return row

    def idem(self, s, actor, pid, operation, key, payload, fn):
        self._idempotency_lock(s, actor, pid, operation, key)
        h = sha(canonical(payload))
        if row := self._idempotency_record(s, actor, pid, operation, key, h):
            if operation == "snapshot.save":
                release_id = row.response_json.get("id")
                release = s.get(Release, release_id) if release_id else None
                if not release or release.project_id != pid or release.analysis_set_id != payload["analysis_set_id"]:
                    raise DomainError("VKS_INTEGRITY_ERROR", "保存记录与发布版不一致", 409)
                return self._saved_snapshot(s, actor, release)
            if operation in {
                "propose_links",
                "journey.create",
                "journey.update",
                "journey.propose_from_states",
            }:
                self._check_sensitive_replay(s, actor, pid, row.response_json)
            return row.response_json
        result = fn()
        s.flush()
        row = Idempotency(
            project_id=pid, actor_id=actor.id, operation=operation, key=key, payload_hash=h, response_json=result
        )
        s.add(row)
        ready = s.info.get("vks_ready_idempotency", {}) if operation == "interactive.binding.save" else {}
        identity = (pid, actor.id, operation, key)
        if identity in ready:
            ready[identity] = row
        return result

    def _check_sensitive_replay(self, s, actor, pid, response):
        """Reauthorize cached text without replaying its write or changing facts."""
        if isinstance(response, list):
            for value in response:
                self._check_sensitive_replay(s, actor, pid, value)
        elif isinstance(response, dict):
            if {"id", "from_revision_id", "to_revision_id", "relation_type"} <= response.keys():
                row = s.get(Relation, response["id"])
                if (
                    not row
                    or row.project_id != pid
                    or not self._visible_relation(s, actor, pid, row)
                    or not all(
                        self._visible_revision(s, actor, pid, s.get(Revision, response[key]), row.analysis_set_id)
                        for key in ("from_revision_id", "to_revision_id")
                    )
                    or not all(
                        (ev := s.get(Evidence, eid)) and self._visible_evidence(s, actor, pid, ev)
                        for eid in response.get("evidence_ids", [])
                    )
                ):
                    raise DomainError("VKS_NOT_FOUND", "缓存关系的当前来源不可访问", 404)
            if "revision_id" in response and ("journey_id" in response or "decision" in response):
                row = s.get(Revision, response["revision_id"])
                if not row or row.project_id != pid or not self._visible_revision(s, actor, pid, row):
                    raise DomainError("VKS_NOT_FOUND", "缓存流程修订的当前来源不可访问", 404)
            for value in response.values():
                if isinstance(value, (dict, list)):
                    self._check_sensitive_replay(s, actor, pid, value)

    def project_dto(self, p):
        d = {
            "id": p.id,
            "key": p.key,
            "name": p.name,
            "description": p.description,
            "status": p.status,
            "row_version": p.row_version,
        }
        if p.current_release_id:
            d["current_release_id"] = p.current_release_id
        return d

    def list_projects(self, actor, cursor=None, limit=20, query=None):
        from .reading import ReadingService

        with ReadingService(self).db() as s:
            if READ not in actor.scopes:
                raise DomainError("VKS_FORBIDDEN", "需要 knowledge:read 权限", 403)
            if actor.human:
                q = (
                    select(Project)
                    .join(Member, Member.project_id == Project.id)
                    .where(Member.user_id == actor.id, Member.status == "active")
                )
            elif actor.credential_id and actor.credential_id.startswith("oauth:"):
                from .oauth import project_ids

                q = select(Project).where(Project.id.in_(project_ids(self, s, actor)))
            else:
                q = select(Project).where(Project.id == actor.project_id)
            # Keep permission filtering before search, pagination and metadata.
            rows = s.scalars(q.order_by(Project.created_at, Project.id)).all()
            if query and query.strip():
                search = query.strip().casefold()
                rows = [p for p in rows if search in p.name.casefold() or search in p.key.casefold()]
            if cursor:
                ids = [p.id for p in rows]
                if cursor not in ids:
                    raise DomainError("VKS_INVALID_INPUT", "分页游标无效")
                rows = rows[ids.index(cursor) + 1 :]
            return [self.project_dto(p) for p in rows[:limit]], rows[limit - 1].id if len(rows) > limit else None

    def create_project(self, actor, payload, key):
        if not actor.human or actor.id != self.owner_id or "project:manage" not in actor.scopes:
            raise DomainError("VKS_FORBIDDEN", "需要实例管理员身份", 403)
        with self.db() as s:

            def create():
                if s.scalar(select(Project).where(Project.key == payload["key"])):
                    raise DomainError("VKS_STATE_CONFLICT", "项目 key 已存在", 409)
                p = Project(
                    id=uid(),
                    key=payload["key"],
                    name=payload["name"],
                    description=payload.get("description", ""),
                    owner_id=actor.id,
                    row_version=1,
                    status="active",
                )
                s.add(p)
                s.flush()
                s.add(Member(project_id=p.id, user_id=actor.id, role="admin"))
                self.audit(s, actor, p.id, "project.create", p.id)
                return self.project_dto(p)

            return self.idem(s, actor, "instance", "project.create", key, payload, create)

    def get_project(self, actor, pid):
        with self.db() as s:
            return self.project_dto(self.require(s, actor, pid))

    def patch_project(self, actor, pid, payload, version):
        from .portable_embed_scope import RELEASE_PREFIX

        with self.db() as s:
            p = self.require(s, actor, pid, "project:manage")
            self._version(p.row_version, version)
            if payload.get("current_release_id"):
                r = s.get(Release, payload["current_release_id"])
                if not r or r.project_id != pid or r.release_no.startswith(RELEASE_PREFIX):
                    raise DomainError("VKS_NOT_FOUND", "未找到发布版", 404)
            for k, v in payload.items():
                if v is not None:
                    setattr(p, k, v)
            p.row_version += 1
            self.audit(s, actor, pid, "project.update", pid)
            return self.project_dto(p)

    def analysis_dto(self, a):
        return {
            "id": a.id,
            "project_id": a.project_id,
            "key": a.key,
            "name": a.name,
            "state": a.state,
            "sources": a.sources,
            "ruleset_version": a.ruleset_version,
            "selection_version": a.selection_version,
            "runtime_alignment": a.runtime_alignment,
            "created_at": a.created_at,
        }

    def _visible_sources(self, s, actor, pid, sources):
        from .reading import ReadingService, artifact_policy, chunks

        sources = list(sources)
        if not sources:
            return []
        source_allowed, trace_allowed = ReadingService(self).permissions(s, actor, pid)
        snapshot_ids = {source.get("source_snapshot_id") for source in sources}
        visible = set()
        hidden = set()
        for batch in chunks(snapshot_ids):
            scope = (Artifact.project_id == pid, Artifact.snapshot_id.in_(batch))
            if source_allowed and trace_allowed:
                visible.update(s.scalars(select(Artifact.snapshot_id).distinct().where(*scope)))
                continue
            for artifact in s.scalars(select(Artifact).where(*scope)):
                if artifact.snapshot_id in hidden:
                    continue
                policy = artifact_policy(s, artifact)
                if ReadingService.policy_visible(
                    artifact.kind, artifact.sensitivity, policy, source_allowed, trace_allowed
                ):
                    visible.add(artifact.snapshot_id)
                else:
                    hidden.add(artifact.snapshot_id)
        visible.difference_update(hidden)
        return [source for source in sources if source.get("source_snapshot_id") in visible]

    def analysis_public(self, s, actor, a):
        return {**self.analysis_dto(a), "sources": self._visible_sources(s, actor, a.project_id, a.sources)}

    def entity_dto(self, s, r, extended=False):
        e = s.get(Entity, r.entity_id)
        d = {
            "entity_id": e.id,
            "entity_revision_id": r.id,
            "type": e.type,
            "name": r.name,
            "content_sha256": r.content_sha256,
            "semantic_content_sha256": r.semantic_content_sha256,
            "schema_version": "1.0",
        }
        if extended:
            d.update(
                id=e.id,
                revision_id=r.id,
                display_name=r.name,
                stable_key=e.stable_key,
                content=r.content,
                metadata={
                    name: value for name, value in r.metadata_json.items()
                    if name not in {
                        "reference_sidecar", "reference_sidecar_sha256", "document_embeds", "document_embeds_sha256",
                        "knowledge_properties",
                    }
                },
                locator=r.locator,
                artifact_id=r.artifact_id,
                row_version=r.metadata_json.get("row_version", 1),
            )
        return d

    @staticmethod
    def relation_dto(r):
        return {
            "id": r.id,
            "analysis_set_id": r.analysis_set_id,
            "from_revision_id": r.from_revision_id,
            "to_revision_id": r.to_revision_id,
            "relation_type": r.relation_type,
            "excluded": r.excluded,
            "validity_status": r.validity_status,
            "causal_basis": r.causal_basis,
            "evidence_ids": r.evidence_ids,
            "reason": r.reason,
            "row_version": r.row_version,
            **(
                {key: r.metadata_json[key] for key in ("origin", "reference_ids", "occurrence_count")}
                if (r.metadata_json or {}).get("origin") == "document_reference" else {}
            ),
            **(
                {"prototype_scope": r.metadata_json["prototype_scope"]}
                if (r.metadata_json or {}).get("prototype_scope")
                else {}
            ),
        }

    def evidence_dto(self, e, max_chars=8000):
        return {
            "id": e.id,
            "evidence_kind": e.evidence_kind,
            "artifact_id": e.artifact_id,
            "content_sha256": e.content_sha256,
            "locator": {key: value for key, value in e.locator.items() if not key.startswith("_")},
            "excerpt": e.excerpt[:max_chars],
            "extractor_version": e.locator.get("_extractor_version")
            or (
                "vks-controlled-runner-1"
                if e.evidence_kind == "observed" and e.locator.get("source_kind") == "runtime_capture"
                else "vks-explicit-1"
            ),
            "captured_at": e.created_at,
        }

    def job_dto(self, j):
        from .jobs import TIMED_STUDIO_JOBS, job_timing

        d = {
            "id": j.id,
            "project_id": j.project_id,
            "kind": j.kind,
            "state": j.state,
            "progress": j.progress,
            "completeness": j.completeness,
            "stage": j.stage,
            "attempt": j.attempt,
            "created_at": j.created_at,
            "created_by": j.created_by,
            "updated_at": j.updated_at,
            "issue_count": j.issue_count,
            "result_refs": j.result_json.get("result_refs", []),
        }
        if j.kind in TIMED_STUDIO_JOBS:
            d["timing"] = job_timing(j)
        if j.result_json:
            d["result"] = j.result_json
        if j.error_json:
            d["error"] = j.error_json
        return d

    def release_dto(self, r):
        return {
            "id": r.id,
            "project_id": r.project_id,
            "analysis_set_id": r.analysis_set_id,
            "release_no": r.release_no,
            "manifest_sha256": r.manifest_sha256,
            "published_at": r.created_at,
            "published_by": r.published_by,
        }

    def _selected(self, s, actor, pid, analysis_set_id=None, release_id=None):
        p = self.require(s, actor, pid)
        if analysis_set_id and release_id:
            raise DomainError("VKS_INVALID_INPUT", "release_id 与 analysis_set_id 只能选择一个")
        if release_id:
            r = s.get(Release, release_id)
            if not r or r.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到发布版", 404)
            if r.storage_format != "legacy_manifest":
                raise DomainError("VKS_VERSION_FORMAT_UNSUPPORTED", "请使用 5.0 阅读入口", 409)
            return s.get(Analysis, r.analysis_set_id), r
        if analysis_set_id:
            a = s.get(Analysis, analysis_set_id)
            if not a or a.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到分析集合", 404)
            release = s.scalar(select(Release).where(Release.analysis_set_id == a.id))
            if not release:
                self.require(s, actor, pid, "knowledge:edit")
            return a, release
        if self._can(s, actor, pid, "knowledge:edit"):
            from .portable_embed_scope import normal_analysis

            a = s.scalar(select(Analysis).where(Analysis.project_id == pid, normal_analysis()).order_by(Analysis.created_at.desc()))
            return a, s.scalar(select(Release).where(Release.analysis_set_id == a.id)) if a else None
        if p.current_release_id:
            r = s.get(Release, p.current_release_id)
            if r.storage_format != "legacy_manifest":
                raise DomainError("VKS_VERSION_FORMAT_UNSUPPORTED", "请使用 5.0 阅读入口", 409)
            return s.get(Analysis, r.analysis_set_id), r
        return None, None

    def _revisions(self, s, aid):
        return list(
            s.scalars(
                select(Revision)
                .join(Selection, Selection.entity_revision_id == Revision.id)
                .where(Selection.analysis_set_id == aid)
            )
        )

    def _relations(self, s, a, release=None):
        if release:
            return [relation_payload(row) for row in release.manifest_json["relations"]]
        return [self.relation_dto(r) for r in s.scalars(select(Relation).where(Relation.analysis_set_id == a.id)).all()]

    def _prototype_page_for_action(self, s, action, aid):
        return s.scalar(
            select(Revision)
            .join(Selection, Selection.entity_revision_id == Revision.id)
            .join(Entity, Entity.id == Revision.entity_id)
            .where(
                Selection.analysis_set_id == aid,
                Selection.entity_id == Entity.id,
                Entity.project_id == action.project_id,
                Entity.type == "page",
                Entity.stable_key == action.metadata_json.get("page_key"),
            )
        )

    def _visible_revision(self, s, actor, pid, r, analysis_set_id=None):
        from .reading import artifact_policy, scenario_trace_required, scenario_source_required

        if not r or r.project_id != pid:
            return False
        entity = s.get(Entity, r.entity_id)
        if not entity or entity.project_id != pid:
            return False
        art = s.get(Artifact, r.artifact_id) if r.artifact_id else None
        if r.artifact_id and (not art or art.project_id != pid):
            return False
        complete = self._can(s, actor, pid, "source:read") and self._can(s, actor, pid, "trace:read")
        policy = artifact_policy(s, art) if art and not complete else {}
        source_restricted = entity.type in SOURCE_TYPES or (
            art and (art.kind == "source" or art.sensitivity == "confidential" or policy.get("requires_source_read"))
        )
        trace_restricted = art and (art.kind in ("trace", "capture") or policy.get("requires_trace_read"))
        if not complete and entity.type == "scenario" and scenario_trace_required(r.metadata_json):
            trace_restricted = True
            source_restricted = source_restricted or scenario_source_required(s, pid, r.metadata_json)
        if (source_restricted and not self._can(s, actor, pid, "source:read")) or (
            trace_restricted and not self._can(s, actor, pid, "trace:read")
        ):
            return False
        if analysis_set_id and entity.type == "action" and r.metadata_json.get("prototype_action"):
            page = self._prototype_page_for_action(s, r, analysis_set_id)
            return bool(
                page and page.metadata_json.get("prototype_manifest") and self._visible_revision(s, actor, pid, page)
            )
        return True

    def _visible_relation(self, s, actor, pid, relation):
        from .reading import relation_policy, ReadingService

        policy = relation_policy(s, relation)
        return ReadingService.policy_visible(
            "knowledge",
            "internal",
            policy,
            self._can(s, actor, pid, "source:read"),
            self._can(s, actor, pid, "trace:read"),
        )

    def _visible_evidence(self, s, actor, pid, e):
        from .reading import artifact_policy

        if not e or e.project_id != pid:
            return False
        a = s.get(Artifact, e.artifact_id)
        if not a or a.project_id != pid:
            return False
        if self._can(s, actor, pid, "source:read") and self._can(s, actor, pid, "trace:read"):
            return True
        policy = artifact_policy(s, a)
        return (
            ((a.kind != "source" and not policy.get("requires_source_read")) or self._can(s, actor, pid, "source:read"))
            and (
                (a.kind not in ("trace", "capture") and not policy.get("requires_trace_read"))
                or self._can(s, actor, pid, "trace:read")
            )
            and (a.sensitivity != "confidential" or self._can(s, actor, pid, "source:read"))
        )

    def workspace(self, actor, pid, analysis_set_id=None, release_id=None):
        from sqlalchemy.orm import load_only

        from .portable_embed_scope import normal_analysis, normal_release

        from .reading import (
            UNKNOWN, ReadingService, iter_analysis_evidence, preload_relation_policies,
            project_prototype_metadata, relation_is_visible,
        )

        reading = ReadingService(self)
        with reading.db() as s:
            p = self.require(s, actor, pid)
            a, release = reading.baseline(s, actor, pid, analysis_set_id, release_id)
            can_edit = self._can(s, actor, pid, "knowledge:edit")
            analyses = (
                list(s.scalars(select(Analysis).where(
                    Analysis.project_id == pid, normal_analysis(),
                ).order_by(Analysis.created_at.desc())))
                if can_edit
                else []
            )
            releases = list(
                s.scalars(
                    select(Release)
                    .options(
                        load_only(
                            Release.id,
                            Release.project_id,
                            Release.analysis_set_id,
                            Release.release_no,
                            Release.manifest_sha256,
                            Release.created_at,
                            Release.published_by,
                        )
                    )
                    .where(Release.project_id == pid, normal_release())
                    .order_by(Release.created_at.desc())
                )
            )
            choices, index = reading.selections(s, a, release)
            permitted = reading.visible_ids(s, actor, pid, choices)
            revs = reading.revision_rows(s, permitted.values())
            entities = project_prototype_metadata(s, pid, [self.entity_dto(s, r, True) for r in revs])
            visible = {r.id for r in revs}
            rels = (
                [
                    r
                    for r in reading.edge_rows(s, a.id, index, selected=visible)
                    if r["from_revision_id"] in visible and r["to_revision_id"] in visible
                ]
                if a
                else []
            )
            evidence_rows = list(iter_analysis_evidence(s, a.id)) if a else []
            reading.preload(s, evidence=evidence_rows)
            evs = [e for e in evidence_rows if self._visible_evidence(s, actor, pid, e)]
            allowed_e = {e.id for e in evs}
            for r in rels:
                r["evidence_ids"] = [eid for eid in r["evidence_ids"] if eid in allowed_e]
            source_allowed, trace_allowed = reading.permissions(s, actor, pid)
            preload_relation_policies(s, rows=rels, source_allowed=source_allowed, trace_allowed=trace_allowed)
            rels = [
                r
                for r in rels
                if relation_is_visible(
                    r,
                    visible,
                    allowed_e,
                    s=s,
                    source_allowed=source_allowed,
                    trace_allowed=trace_allowed,
                )
            ]
            names = {e["entity_revision_id"]: e["name"] for e in entities}
            rels = [dict(r, from_name=names[r["from_revision_id"]], to_name=names[r["to_revision_id"]]) for r in rels]
            jobs = []
            if can_edit:
                private_graph_jobs = ("graph_generation_preview", "graph_evolution_scan")
                recent = select(Job).where(
                    Job.project_id == pid,
                    Job.kind.not_in(private_graph_jobs) | (Job.created_by == actor.id),
                ).order_by(Job.created_at.desc()).limit(30)
                for job in s.scalars(recent):
                    try:
                        jobs.append(reading.job_dto(s, actor, job))
                    except DomainError as error:
                        # A graph author's scopes can also narrow after enqueue.
                        if job.kind not in private_graph_jobs or error.code != "VKS_NOT_FOUND":
                            raise
            audit = (
                [
                    self.audit_dto(e)
                    for e in s.scalars(
                        select(Audit).where(Audit.project_id == pid).order_by(Audit.created_at.desc()).limit(30)
                    )
                ]
                if self._can(s, actor, pid, "audit:read")
                else []
            )
            actions = [e for e in entities if e["type"] == "action" and e["metadata"].get("status") != "removed"]
            confirmed = {
                r["from_revision_id"] for r in rels if (r["excluded"] is False) and r["validity_status"] == "valid"
            }
            from .runtime import backup_status, status

            runtime = status(self, s, pid)
            from .models import PrototypeSettings

            settings = s.get(PrototypeSettings, pid)
            pages = [e for e in entities if e["type"] == "page"]
            page_by_key = {e["stable_key"]: e for e in pages if e["metadata"].get("prototype_manifest")}
            order = [key for key in (settings.menu_order if settings else []) if key in page_by_key]
            entry = page_by_key.get(settings.entry_page_key) if settings else None
            if entry:
                prototype = entry["metadata"]["prototype_manifest"]
                if not any(
                    state["stateKey"] == prototype["defaultStateKey"] and state.get("surface")
                    for state in prototype["states"]
                ):
                    entry = None
            sort_order = {key: index for index, key in enumerate(order)}
            pages.sort(key=lambda page: sort_order.get(page["stable_key"], len(sort_order)))
            scope_analyses = {row.id: row for row in analyses}
            if a:
                scope_analyses[a.id] = a
            sources_by_id = {
                source.get("source_snapshot_id"): source for row in scope_analyses.values() for source in row.sources
            }
            readable_sources = {
                row["source_snapshot_id"] for row in self._visible_sources(s, actor, pid, sources_by_id.values())
            }

            def public_analysis(row):
                sources = [source for source in row.sources if source.get("source_snapshot_id") in readable_sources]
                return dict(self.analysis_dto(row), sources=sources)

            selected_analysis = public_analysis(a) if a else None
            sources = selected_analysis["sources"] if a else []
            return {
                "prototype_settings": {
                    "entry_page_id": entry["id"] if entry else None,
                    "menu_order": order,
                    "menu_groups": {
                        key: label
                        for key, label in (settings.menu_groups if settings else {}).items()
                        if key in page_by_key
                    },
                    "row_version": settings.row_version if settings else 0,
                },
                "runtime_status": runtime,
                **({"backup_status": backup_status(self)} if actor.human and actor.id == self.owner_id else {}),
                "project": self.project_dto(p),
                "analysis_sets": [public_analysis(x) for x in analyses],
                "selected_analysis_set": selected_analysis,
                "selected_release": self.release_dto(release) if release else None,
                "releases": [self.release_dto(r) for r in releases],
                "entities": entities,
                "relations": rels,
                "evidence": [self.evidence_dto(e) for e in evs],
                "documents": [e for e in entities if e["type"] == "document"],
                "pages": pages,
                "actions": actions,
                "scenarios": [e for e in entities if e["type"] == "scenario"],
                "sources": sources,
                "jobs": jobs,
                "audit_events": audit,
                "capabilities": list(WORKSPACE_CAPABILITIES),
                "unknowns": list(UNKNOWN),
                "stats": {
                    "sources": len(sources),
                    "scenarios": len([e for e in entities if e["type"] == "scenario"]),
                    "actions": len(actions),
                    "linked_actions": len({e["entity_revision_id"] for e in actions} & confirmed),
                    "active_relations": len([r for r in rels if (r["excluded"] is False)]),
                    "excluded_relations": len([r for r in rels if r["excluded"]]),
                    "broken_relations": len([r for r in rels if r["validity_status"] == "broken"]),
                    "documents": len([e for e in entities if e["type"] == "document"]),
                },
            }

    def create_upload(self, actor, pid, payload, *, resumable=False):
        from .upload_parts import progress, resume

        with self.db() as s:
            self.require(s, actor, pid, "source:import")
            u = resume(self, s, actor, pid, payload) if resumable else None
            if u is None:
                u = Upload(
                    id=uid(),
                    artifact_id=uid(),
                    project_id=pid,
                    created_by=actor.id,
                    expires_at=future(3600),
                    complete=False,
                    **payload,
                )
                s.add(u)
            return {
                "upload_session_id": u.id,
                "artifact_id": u.artifact_id,
                "upload_url": f"/api/v1/projects/{pid}/uploads/{u.id}",
                "expires_at": u.expires_at,
                **(progress(self, u) if resumable else {}),
            }

    def _put_object(self, data):
        self._check_data_volume()
        if not self.catalogue_writes:
            return self.objects.put_legacy(data)
        from .versioning.storage import write_fence

        if (session := self.objects.current.get()) is not None:
            write_fence(session)
            return self.objects.put(session, data).hash
        with self.db() as session:
            write_fence(session)
            return self.objects.put(session, data).hash

    def put_upload(self, actor, pid, upload_id, data):
        with self.db() as s:
            self.require(s, actor, pid, "source:import")
            u = s.get(Upload, upload_id)
            if not u or u.project_id != pid or u.created_by != actor.id:
                raise DomainError("VKS_NOT_FOUND", "未找到上传会话", 404)
            if u.expires_at < now():
                raise DomainError("VKS_STATE_CONFLICT", "上传会话已过期", 409)
            if len(data) != u.size_bytes or sha(data) != u.sha256:
                raise DomainError("VKS_INVALID_INPUT", "上传内容的大小或 SHA-256 不匹配")
            def complete():
                was_complete = u.complete
                self._put_object(data)
                u.complete = True
                self.audit(s, actor, pid, "upload.complete", u.artifact_id)
                return {
                    "artifact_id": u.artifact_id, "complete": True,
                    **({"new_stored_bytes": s.info.get("vks_catalogue_added_bytes", 0)}
                       if self.catalogue_writes and not was_complete else {}),
                }

            return self.idem(s, actor, pid, "upload.complete", u.id, {"sha256": u.sha256}, complete)

    def _upload_data(self, s, actor, pid, artifact_id):
        u = s.scalar(
            select(Upload).where(Upload.artifact_id == artifact_id, Upload.project_id == pid, Upload.complete == True)
        )
        if not u or u.created_by != actor.id:
            raise DomainError("VKS_NOT_FOUND", "未找到已完成的上传", 404)
        from .versioning.storage import write_fence

        write_fence(s)
        if u.expires_at <= now() and not self.objects.exists(u.sha256, session=s):
            raise DomainError("VKS_STATE_CONFLICT", "上传已过期并清理，请重新上传", 409)
        data = self.objects.read(u.sha256)
        if len(data) != u.size_bytes or sha(data) != u.sha256:
            raise DomainError("VKS_INVALID_INPUT", "上传对象完整性检查失败")
        return data, u

    def _parse(self, data, project_key):
        from packages.analyzers.vks_ingest import parse_bundle, BundleError

        try:
            parsed = parse_bundle(data, project_key)
            if parsed.studio_manifest:
                from .studio_bundle import describe_studio

                describe_studio(parsed)
            return parsed
        except BundleError as e:
            raise DomainError(
                "VKS_INVALID_INPUT", e.message, 422, {"reason_code": e.code, **getattr(e, "details", {})}
            ) from e

    def preflight(self, actor, pid, payload):
        if payload["kind"] != "bundle":
            from .knowledge import ImportService

            return ImportService(self).preview(actor, pid, payload)
        with self.db() as s:
            p = self.require(s, actor, pid, "source:import")
            if payload["kind"] != "bundle" or len(payload["artifact_ids"]) != 1:
                raise DomainError("VKS_INVALID_INPUT", "此轮预检支持单个 .vksbundle.zip 包")
            data, u = self._upload_data(s, actor, pid, payload["artifact_ids"][0])
            key = p.key

        bundle = self._parse(data, key)
        return {
            "valid": True,
            "project_key": bundle.manifest["project_key"],
            "baseline_key": bundle.manifest["baseline_key"],
            "file_count": len(bundle.artifacts),
            "size_bytes": sum(x["size_bytes"] for x in bundle.artifacts),
            "entity_count": len(bundle.entities),
            "relation_count": len(bundle.relations),
            "source_count": len(bundle.sources),
            "issues": bundle.issues,
            "allow_platform_llm": bool(bundle.manifest.get("allow_platform_llm", False)),
            "capabilities": ["readonly_import", "explicit_bindings", "java_spring_mybatis_ast"],
        }

    def _new_job(self, s, actor, pid, kind, payload, *, dispatch=True, linked_to_sync=True):
        # Reserved server context: callers cannot inject or widen this ceiling.
        authorization = {
            "version": 1,
            "actor_id": actor.id,
            "project_id": pid,
            "kind": kind,
            "scopes": sorted(scope for scope in actor.scopes if self._can(s, actor, pid, scope)),
        }
        job_input = dict(payload, _authorization=authorization)
        job_input.pop("_integration_sync_id", None)
        job_input.pop("_integration_optional", None)
        if linked_to_sync and (receipt := s.info.get("vks_sync_receipt")) and receipt[0].project_id == pid:
            job_input["_integration_sync_id"] = receipt[0].id
            operation = s.info.get("vks_sync_operation")
            if operation is not None and not operation.required:
                job_input["_integration_optional"] = True
        j = Job(
            id=uid(),
            project_id=pid,
            kind=kind,
            state="queued" if dispatch else "paused",
            created_by=actor.id,
            input_json=job_input,
            attempt=0,
            stage="VALIDATE",
            progress=0,
            completeness="none",
        )
        s.add(j)
        s.flush()
        if dispatch:
            s.add(Outbox(job_id=j.id, dispatched=False))
        self.audit(s, actor, pid, "job.create", j.id, metadata={"kind": kind})
        from .integration_sync import record

        if linked_to_sync:
            record(s, pid, "job", j.id)
        return j

    def import_bundle(self, actor, pid, payload, key):
        if payload["kind"] != "bundle":
            from .knowledge import ImportService

            return ImportService(self).enqueue(actor, pid, payload, key)
        with self.db() as s:
            self.require(s, actor, pid, "source:import")
            if payload["kind"] != "bundle":
                raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "此轮请将 Markdown / 原型整理为显式绑定包导入", 503)
            if len(payload["artifact_ids"]) != 1:
                raise DomainError("VKS_INVALID_INPUT", "bundle 只允许一个上传对象")
            self._upload_data(s, actor, pid, payload["artifact_ids"][0])
            return self.idem(
                s,
                actor,
                pid,
                "import",
                key,
                payload,
                lambda: self.job_dto(self._new_job(s, actor, pid, "import", payload)),
            )

    def demo_import(self, actor, pid, key):
        with self.db() as s:
            p = self.require(s, actor, pid, "source:import")
            project_key = p.key
        path = Path(__file__).resolve().parents[3] / "fixtures" / "charge-demo.vksbundle.zip"
        if not path.exists():
            raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "合成样例包尚未生成", 503)
        data = path.read_bytes()
        # Re-key only the bundled synthetic fixture; ordinary uploads always remain byte-preserved.
        if project_key != "charge-demo":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                files = {i.filename: z.read(i) for i in z.infolist() if not i.is_dir()}
            m = json.loads(files["manifest.json"])
            m["project_key"] = project_key
            for ref in ("uiManifest", "bindings"):
                if ref in m:
                    rp = m[ref]["path"]
                    obj = json.loads(files[rp])
                    obj["projectKey"] = project_key
                    files[rp] = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()
                    m[ref]["sha256"] = sha(files[rp])
                    for a in m["artifacts"]:
                        if a["path"] == rp:
                            a["sha256"] = sha(files[rp])
                            a["size_bytes"] = len(files[rp])
            for source in m["sources"]:
                records = [
                    {k: a[k] for k in ("path", "sha256", "size_bytes")}
                    for a in m["artifacts"]
                    if a["source_id"] == source["source_id"]
                ]
                records.sort(key=lambda x: x["path"])
                source["content_sha256"] = sha(canonical(records))
            files["manifest.json"] = json.dumps(m, ensure_ascii=False).encode()
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for name, content in files.items():
                    z.writestr(name, content)
            data = out.getvalue()
        # Upload and enqueue through the same handles and parser as user-provided material.
        payload = {
            "filename": "charge-demo.vksbundle.zip",
            "size_bytes": len(data),
            "sha256": sha(data),
            "media_type": "application/zip",
        }
        with self.db() as s:
            cached = s.scalar(
                select(Idempotency).where(
                    Idempotency.project_id == pid,
                    Idempotency.actor_id == actor.id,
                    Idempotency.operation == "demo_import",
                    Idempotency.key == key,
                )
            )
            if cached:
                return cached.response_json
        upload = self.create_upload(actor, pid, payload)
        self.put_upload(actor, pid, upload["upload_session_id"], data)
        job = self.import_bundle(actor, pid, {"kind": "bundle", "artifact_ids": [upload["artifact_id"]]}, "demo:" + key)
        with self.db() as s:
            s.add(
                Idempotency(
                    project_id=pid,
                    actor_id=actor.id,
                    operation="demo_import",
                    key=key,
                    payload_hash=sha("{}"),
                    response_json=job,
                )
            )
        return job

    def run_pending(self):
        from .jobs import run_pending

        return run_pending(self)

    def process_job(self, jid):
        from .jobs import execute_job

        return execute_job(self, jid)

    def _commit_bundle(self, s, pid, owner, bundle, analysis_id=None, *, actor=None):
        from .knowledge import persist_bundle

        return persist_bundle(self, s, pid, owner, bundle, analysis_id, actor=actor)

    def get_job(self, actor, jid, pid=None, *, summary=False):
        from .reading import ReadingService

        reading = ReadingService(self)
        with reading.db() as s:
            j = s.get(Job, jid)
            if not j or (pid and j.project_id != pid):
                raise DomainError("VKS_NOT_FOUND", "未找到任务", 404)
            self.require(s, actor, j.project_id)
            if summary and j.created_by != actor.id:
                from .project_jobs import audit_task_view

                self.require(s, actor, j.project_id, "audit:read")
                return audit_task_view(j)
            if not self._can(s, actor, j.project_id, "knowledge:edit") and j.created_by != actor.id:
                raise DomainError("VKS_NOT_FOUND", "未找到任务", 404)
            dto = reading.job_dto(s, actor, j)
            if j.kind == "detect_drift" and "result" in dto:
                from .versions import VersionService

                dto["result"] = VersionService(self).public_report(actor, j.project_id, dto["result"], s)
            if not dto.get("diagnostics_restricted"):
                from .task_outcomes import task_outcome_counts

                counts = task_outcome_counts(j.kind, dto.get("result", {}))
                if counts:
                    dto["outcome_counts"] = counts
            return dto

    def cancel_job(self, actor, jid, reason="用户取消", pid=None):
        with self.db() as s:
            j = s.get(Job, jid)
            if not j or (pid and j.project_id != pid):
                raise DomainError("VKS_NOT_FOUND", "未找到任务", 404)
            self.require(s, actor, j.project_id)
            s.refresh(j, with_for_update=True)
            if not self._can(s, actor, j.project_id, "project:manage"):
                if j.created_by != actor.id:
                    raise DomainError("VKS_FORBIDDEN", "只能取消自己发起的任务", 403)
                self.require(s, actor, j.project_id, JOB_SCOPES[j.kind])
            if j.state in ("queued", "retry_wait", "paused"):
                j.state = "cancelled"
                j.stage = "CANCELLED"
                j.cancel_requested = True
            elif j.state == "running":
                j.state = "cancelling"
                j.cancel_requested = True
            self.audit(s, actor, j.project_id, "job.cancel", jid, metadata={"reason": reason[:500]})
            if j.kind in ("import_preview", "reassociation_preview", "explanation_batch", "historical_vector_index", "version_restore", "version_compare", "graph_generation_preview") or j.input_json.get("_prototype_batch"):
                from .reading import ReadingService

                return ReadingService(self).job_dto(s, actor, j)
            return self.job_dto(j)

    def retry_job(self, actor, jid):
        with self.db() as s:
            j = s.get(Job, jid)
            if not j:
                raise DomainError("VKS_NOT_FOUND", "未找到任务", 404)
            self.require(s, actor, j.project_id, JOB_SCOPES[j.kind])
            from .versioning.library_exports import FIXED, validate

            fixed_export = j.kind == "export" and FIXED in j.input_json
            if fixed_export or j.kind == "graph_generation_preview":
                s.scalar(select(Project.id).where(Project.id == j.project_id).with_for_update())
            if j.kind == "prototype_preview":
                from .prototype_previews import require_idle_preview

                if not actor.human:
                    raise DomainError("VKS_FORBIDDEN", "请在 Studio 中主动更新预览", 403)
                s.scalar(select(Project).where(Project.id == j.project_id).with_for_update())
            s.refresh(j, with_for_update=True)
            if j.created_by != actor.id and not self._can(s, actor, j.project_id, "project:manage"):
                raise DomainError("VKS_FORBIDDEN", "只能重试自己发起的任务", 403)
            if j.kind == "graph_evolution_scan" and j.input_json.get("_graph_window"):
                raise DomainError("VKS_STATE_CONFLICT", "请在原 Studio 窗口打开项目发现并继续分析", 409)
            if j.state not in ("cancelled", "failed"):
                raise DomainError("VKS_STATE_CONFLICT", "只有失败或取消的任务可重试", 409)
            if j.kind == "graph_generation_preview":
                from .graph_preview_jobs import model_submission_unknown, recover

                if recover(self, s, actor, j):
                    return self.job_dto(j)
                if model_submission_unknown(s, j):
                    raise DomainError("VKS_STATE_CONFLICT", "模型请求已发出，请核对结果后创建新的生成任务", 409)
                j.input_json = dict(j.input_json, _graph_sent=False)
            if j.kind == "prototype_preview":
                require_idle_preview(s, j.project_id)
            if fixed_export:
                from .versioning.service import VersionService
                from .versioning.storage import write_fence

                write_fence(s)
                validate(VersionService(self), s, actor, j)
            j.state = "queued"
            j.cancel_requested = False
            j.error_json = {}
            j.progress = 0
            j.stage = "VALIDATE"
            j.updated_at = now()
            if j.kind == "graph_generation_preview":
                outbox = s.scalar(select(Outbox).where(Outbox.job_id == j.id))
                if outbox:
                    outbox.dispatched = False
                from .jobs import DispatchState

                dispatch = s.scalar(select(DispatchState).where(DispatchState.job_id == j.id))
                if dispatch:
                    dispatch.state = "pending"
                    dispatch.next_attempt_at = now()
            if j.kind == "associate_all":
                j.result_json = {**j.result_json, "processing_epoch": j.attempt + 1}
            self.audit(s, actor, j.project_id, "job.retry", jid)
            if j.kind in ("reassociation_preview", "explanation_batch", "historical_vector_index", "version_restore", "version_compare"):
                from .reading import ReadingService

                return ReadingService(self).job_dto(s, actor, j)
            return self.job_dto(j)

    def set_relation_state(self, actor, rid, payload, version):
        from .relationships import RelationshipService

        return RelationshipService(self).set_state(actor, rid, payload, version)

    def _verify_relation(self, s, r):
        selected = set(
            s.scalars(select(Selection.entity_revision_id).where(Selection.analysis_set_id == r.analysis_set_id))
        )
        if r.from_revision_id not in selected or r.to_revision_id not in selected:
            raise DomainError("VKS_INVALID_EVIDENCE", "关系引用不属于当前基线")
        for eid in r.evidence_ids:
            ev = s.get(Evidence, eid)
            if not ev or ev.project_id != r.project_id or ev.analysis_set_id != r.analysis_set_id:
                raise DomainError("VKS_INVALID_EVIDENCE", "证据不属于当前项目和基线")
        if not r.evidence_ids:
            raise DomainError("VKS_INVALID_EVIDENCE", "关系缺少证据")
        fr = s.get(Revision, r.from_revision_id)
        to = s.get(Revision, r.to_revision_id)
        f = s.get(Entity, fr.entity_id)
        t = s.get(Entity, to.entity_id)
        a, b = f.type, t.type
        legal = {
            "references": (r.metadata_json or {}).get("origin") == "document_reference"
            and a in ("document", "section") and b in ("document", "section"),
            "documents": a != "section" and b == "section",
            "has_business_point": a == "action" and b == "business_point",
            "supported_by_section": a == "business_point" and b == "section",
            "renders": a in ("page", "symbol") and b in ("action", "page"),
            "handler_of": a == "symbol" and b in ("action", "api"),
            "may_call": a in ("action", "symbol", "api") and b in ("api", "symbol"),
            "observed_during": a in ("action", "api") and b in ("action", "api"),
            "confirmed_trigger": a == "action" and b == "api",
            "implements": a in ("api", "symbol") and b in ("symbol", "api"),
            "maps_to_sql": a == "symbol" and b == "sql",
            "reads_table": a in ("sql", "symbol") and b == "table",
            "writes_table": a in ("sql", "symbol") and b == "table",
            "contains": a in ("document", "page", "scenario", "symbol")
            and (
                a != b
                or (
                    a == "symbol"
                    and fr.metadata_json.get("kind") in ("class", "interface")
                    and to.metadata_json.get("kind") in ("method", "constructor")
                    and f.id != t.id
                )
            ),
            "depends_on": f.id != t.id,
            "supersedes": a == b and f.id != t.id,
        }
        if not legal.get(r.relation_type, False):
            raise DomainError("VKS_INVALID_EVIDENCE", "关系端点类型不符合约束")
        if r.relation_type == "has_business_point":
            page = self._prototype_page_for_action(s, fr, r.analysis_set_id)
            prototype = page.metadata_json.get("prototype_manifest", {}) if page else {}
            states = {
                row["stateKey"]
                for row in prototype.get("states", [])
                if any(anchor["actionKey"] == f.stable_key for anchor in row["anchors"])
            }
            scope = (r.metadata_json or {}).get("prototype_scope", {}).get("states", [])
            if (
                not fr.metadata_json.get("prototype_action")
                or fr.metadata_json.get("status") == "removed"
                or not states
                or not set(scope) <= states
            ):
                raise DomainError("VKS_INVALID_EVIDENCE", "业务点关联缺少当前版本的准确动作热区")

    def candidates(self, actor, aid):
        with self.db() as s:
            a = s.get(Analysis, aid)
            if not a:
                raise DomainError("VKS_NOT_FOUND", "未找到分析集合", 404)
            self.require(s, actor, a.project_id, "knowledge:edit")
            rows = []
            for r in s.scalars(select(Relation).where(Relation.analysis_set_id == aid)):
                if not self._visible_relation(s, actor, a.project_id, r):
                    continue
                if not all(
                    self._visible_revision(s, actor, a.project_id, s.get(Revision, rid), aid)
                    for rid in (r.from_revision_id, r.to_revision_id)
                ):
                    continue
                ids = [
                    eid
                    for eid in r.evidence_ids
                    if self._visible_evidence(s, actor, a.project_id, s.get(Evidence, eid))
                ]
                if ids:
                    rows.append(dict(self.relation_dto(r), evidence_ids=ids))
            return rows

    def propose_links(self, actor, pid, payload, key):
        with self.db() as s:
            self.require(s, actor, pid, "links:propose")
            a = s.get(Analysis, payload["analysis_set_id"])
            if not a or a.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到分析集合", 404)
            if a.state == "frozen":
                raise DomainError("VKS_STATE_CONFLICT", "已发布集合不可修改", 409)

            def create():
                rows = []
                for c in payload["candidates"]:
                    if c["relation_type"] not in RELATION_TYPES:
                        raise DomainError("VKS_INVALID_INPUT", "关系类型无效")
                    if c["causal_basis"] == "correlated_runtime" or c["relation_type"] == "confirmed_trigger":
                        raise DomainError("VKS_INVALID_EVIDENCE", "此轮没有经过服务器核验的运行因果证据")
                    r = s.scalar(
                        select(Relation).where(
                            Relation.analysis_set_id == a.id,
                            Relation.from_revision_id == c["from_revision_id"],
                            Relation.to_revision_id == c["to_revision_id"],
                            Relation.relation_type == c["relation_type"],
                        )
                    )
                    if not r:
                        r = Relation(
                            id=uid(),
                            project_id=pid,
                            analysis_set_id=a.id,
                            excluded=False,
                            validity_status="valid",
                            row_version=1,
                            **c,
                        )
                        self._verify_relation(s, r)
                        s.add(r)
                    if not self._visible_relation(s, actor, pid, r) or not all(
                        self._visible_revision(s, actor, pid, s.get(Revision, rid), a.id)
                        for rid in (r.from_revision_id, r.to_revision_id)
                    ):
                        raise DomainError("VKS_NOT_FOUND", "未找到可访问的关系端点", 404)
                    if not all(self._visible_evidence(s, actor, pid, s.get(Evidence, eid)) for eid in r.evidence_ids):
                        raise DomainError("VKS_NOT_FOUND", "未找到可访问的关系证据", 404)
                    rows.append(r)
                a.selection_version += 1
                self.audit(s, actor, pid, "links.propose", a.id)

                return {"candidates": [self.relation_dto(row) for row in rows]}

            return self.idem(s, actor, pid, "propose_links", key, payload, create)

    def _manifest(self, s, a, revisions=None):
        if revisions is None:
            revisions = self._revisions(s, a.id)
        selections = [
            {"entity_id": r.entity_id, "entity_revision_id": r.id, "content_sha256": r.content_sha256}
            for r in revisions
        ]
        selections.sort(key=lambda x: x["entity_id"])
        selected = {row.id for row in revisions}
        anchors = {row.id for row in revisions if row.metadata_json.get("interactive_anchor")}
        relation_rows = [
            r
            for r in s.scalars(select(Relation).where(Relation.analysis_set_id == a.id))
            if r.from_revision_id in selected and r.to_revision_id in selected
            # Studio needs the persisted removal decision when a snapshot is
            # reopened or transported. Other rejected candidates stay omitted.
            and (not r.excluded or (r.relation_type == "has_business_point" and r.from_revision_id in anchors))
        ]
        # Legacy business points have no explicit reference order. Keep the
        # chronological order used by the live binding projection in new snapshots.
        other_edges = sorted((r for r in relation_rows if r.relation_type != "supported_by_section"), key=lambda r: r.id)
        source_edges = sorted(
            (r for r in relation_rows if r.relation_type == "supported_by_section"), key=Relation.citation_order
        )
        relations = [self.relation_dto(r) for r in (*other_edges, *source_edges)]
        manifest = {
            "schema_version": "1.0",
            "analysis_set_id": a.id,
            "project_id": a.project_id,
            "selection_version": a.selection_version,
            "sources": a.sources,
            "selections": selections,
            "relations": relations,
            "runtime_alignment": a.runtime_alignment,
            "ruleset_version": a.ruleset_version,
        }
        from .document_presentation import DocumentPresentation, KEY

        presentation = s.get(DocumentPresentation, a.id)
        if presentation:
            manifest[KEY] = dict(presentation.settings)
        return manifest

    @staticmethod
    def _release_catalog(pid):
        from .portable_embed_scope import normal_release

        return select(Release).where(Release.project_id == pid, normal_release()).order_by(
            Release.created_at.desc(), Release.id.desc(),
        )

    def releases(self, actor, pid):
        with self.db() as s:
            self.require(s, actor, pid)
            return [self.release_dto(r) for r in s.scalars(self._release_catalog(pid))]

    def evidence_project(self, actor, eid):
        with self.db() as s:
            e = s.get(Evidence, eid)
            if not e:
                raise DomainError("VKS_NOT_FOUND", "未找到证据", 404)
            self.require(s, actor, e.project_id)
            return e.project_id

    def get_evidence(self, actor, pid, ids, max_chars=8000, *, release_id=None):
        from .reading import ReadingService

        with self.db() as s:
            self.require(s, actor, pid)
            if release_id is not None:
                if not release_id:
                    raise DomainError("VKS_INVALID_SCOPE", "需要保存版本 ID")
                reading = ReadingService(self)
                analysis, release = reading.baseline(s, actor, pid, release_id=release_id)
                if not release or not analysis:
                    raise DomainError("VKS_NOT_FOUND", "未找到保存版本", 404)
                choices, index = reading.selections(s, analysis, release)
                visible = set(reading.visible_ids(s, actor, pid, choices).values())
                referenced = {
                    eid
                    for relation in reading.edge_rows(s, analysis.id, index, selected=visible)
                    if not relation["excluded"] and self._visible_relation(s, actor, pid, relation)
                    for eid in relation["evidence_ids"]
                }
                if not set(ids) <= referenced:
                    raise DomainError("VKS_NOT_FOUND", "未找到证据", 404)
            rows = []
            for eid in ids:
                e = s.get(Evidence, eid)
                if not e or e.project_id != pid or not self._visible_evidence(s, actor, pid, e):
                    raise DomainError("VKS_NOT_FOUND", "未找到证据", 404)
                if release_id is not None and e.analysis_set_id != analysis.id:
                    raise DomainError("VKS_NOT_FOUND", "未找到证据", 404)
                if release_id is None and not self._can(s, actor, pid, "knowledge:edit") and not s.scalar(
                    select(Release).where(Release.analysis_set_id == e.analysis_set_id)
                ):
                    raise DomainError("VKS_NOT_FOUND", "未找到证据", 404)
                rows.append(self.evidence_dto(e, max_chars))
                self.audit(s, actor, pid, "evidence.read", e.id)
            return rows

    def graph(
        self,
        actor,
        pid,
        eid,
        analysis_set_id=None,
        release_id=None,
        depth=2,
        max_nodes=50,
        relation_types=None,
        extended=False,
    ):
        from .reading import ReadingService

        return ReadingService(self).graph(
            actor, pid, eid, analysis_set_id, release_id, depth, max_nodes, relation_types, extended
        )

    def action_context(
        self, actor, pid, eid, analysis_set_id=None, release_id=None, depth=2, max_nodes=50, relation_policy="valid"
    ):
        from .reading import ReadingService

        return ReadingService(self).action_context(
            actor, pid, eid, analysis_set_id, release_id, depth, max_nodes, relation_policy
        )

    def find_entity_project(self, actor, eid):
        from .reading import ReadingService

        with ReadingService(self).db() as s:
            e = s.get(Entity, eid)
            if not e:
                r = s.get(Revision, eid)
                e = s.get(Entity, r.entity_id) if r else None
            if not e:
                raise DomainError("VKS_NOT_FOUND", "未找到对象", 404)
            self.require(s, actor, e.project_id)
            return e.project_id

    def search(self, actor, pid, payload, *, metadata=None, control=None):
        from .reading import ReadingService

        return ReadingService(self).search(actor, pid, payload, metadata=metadata, control=control)

    def question(self, actor, pid, payload):
        if payload.get("use_model"):
            from .ai_gateway import AiService

            return AiService(self).run(
                actor,
                pid,
                payload["question"],
                analysis_set_id=payload.get("analysis_set_id"),
                release_id=payload.get("release_id"),
                action_id=payload.get("action_id"),
            )
        self.get_project(actor, pid)
        results = self.search(
            actor,
            pid,
            {
                "query": payload["question"],
                "release_id": payload.get("release_id"),
                "analysis_set_id": payload.get("analysis_set_id"),
                "limit": 5,
            },
        )
        refs = sorted({eid for r in results for eid in r["evidence_ids"]})
        answer = (
            "\n\n".join(f"{r['entity']['name']}：{r['excerpt']}" for r in results)
            if results
            else "当前基线没有与问题精确匹配的材料，请补充相关 Markdown、API 或明确的操作上下文。"
        )
        return {
            "answer": answer,
            "evidence_ids": refs,
            "unknowns": ["未配置平台模型，本次为已有知识检索结果；没有生成业务推断"],
            "model_id": "none:deterministic-retrieval",
        }

    def get_document(self, actor, eid, rid):
        from .documents import DocumentService

        return DocumentService(self).read_revision(actor, eid, rid)

    def save_document(self, actor, eid, payload, version):
        from .documents import DocumentService

        return DocumentService(self).save_draft(actor, eid, payload, version)

    def create_analysis(self, actor, pid, payload, key):
        with self.db() as s:
            self.require(s, actor, pid, "analysis:run")

            def create():
                name = payload["name"]
                a = Analysis(
                    id=uid(),
                    project_id=pid,
                    key="draft-" + uid(),
                    name=name,
                    state="draft",
                    sources=payload.get("sources", []),
                    ruleset_version=payload.get("ruleset_version", "explicit-binding-v1"),
                    selection_version=1,
                    created_by=actor.id,
                )
                for source in a.sources:
                    if not any(
                        source.get("source_snapshot_id") == existing.get("source_snapshot_id")
                        for prev in s.scalars(select(Analysis).where(Analysis.project_id == pid))
                        for existing in prev.sources
                    ):
                        raise DomainError("VKS_INVALID_INPUT", "来源快照不属于此项目")
                s.add(a)
                self.audit(s, actor, pid, "analysis.create", a.id)
                return self.analysis_dto(a)

            return self.idem(s, actor, pid, "analysis.create", key, payload, create)

    def create_analysis_job(self, actor, aid, payload, key):
        with self.db() as s:
            a = s.get(Analysis, aid)
            if not a:
                raise DomainError("VKS_NOT_FOUND", "未找到分析集合", 404)
            self.require(s, actor, a.project_id, "analysis:run")
            if a.state == "frozen" and payload["kind"] != "detect_drift":
                raise DomainError("VKS_STATE_CONFLICT", "已发布基线不可分析写入", 409)
            if payload["kind"] in ("index", "suggest_links"):
                self.require(s, actor, a.project_id, "source:read")
            if payload["kind"] == "generate_documents":
                from .ai_gateway import ModelPolicy

                self.require(s, actor, a.project_id, "knowledge:edit")
                policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == a.project_id))
                if not policy or not policy.settings.get("enabled"):
                    raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "平台模型未配置或未启用", 503)
            payload = dict(payload, analysis_set_id=aid)
            return self.idem(
                s,
                actor,
                a.project_id,
                "analysis.job",
                key,
                payload,
                lambda: self.job_dto(self._new_job(s, actor, a.project_id, payload["kind"], payload)),
            )

    def _diff(self, s, pid, from_release_id, to_analysis_set_id):
        from .versions import VersionService

        return VersionService(self).compare(s, pid, from_release_id, to_analysis_set_id)

    def diff(self, actor, pid, from_id, to_id):
        from .versions import VersionService

        with self.db() as s:
            self.require(s, actor, pid)
            a, _ = self._selected(s, actor, pid, to_id, None)
            result = self._diff(s, pid, from_id, a.id)
        return VersionService(self).public_report(actor, pid, result)

    def _filter_diff(self, s, actor, pid, result):
        changes = []
        for change in result.get("changes", []):
            revisions = [s.get(Revision, change[k]) for k in ("old_revision_id", "new_revision_id") if k in change]
            if revisions and all(r and self._visible_revision(s, actor, pid, r) for r in revisions):
                changes.append(change)
        relations = []
        for relation in result.get("impacted_relations", []):
            if not self._visible_relation(s, actor, pid, relation):
                continue
            endpoints = [s.get(Revision, relation[k]) for k in ("from_revision_id", "to_revision_id")]
            if not all(r and self._visible_revision(s, actor, pid, r) for r in endpoints):
                continue
            evidence_ids = [
                eid
                for eid in relation["evidence_ids"]
                if (ev := s.get(Evidence, eid)) and self._visible_evidence(s, actor, pid, ev)
            ]
            if evidence_ids:
                relations.append(dict(relation, evidence_ids=evidence_ids))
        return dict(result, changes=changes, impacted_relations=relations)

    def project_context(
        self, actor, pid, release_id=None, *, release_selector=None, prototype_page_query="", prototype_page_offset=0,
    ):
        from sqlalchemy.orm import defer

        from .knowledge_locator import saved_scope
        from .materials import COMPOSITION, ROOT, MaterialTrash, readable
        from .modules import ModuleService
        from .prototype_previews import MAX_PAGE_OFFSET, PrototypePreviews
        from .reading import UNKNOWN, ReadingService, chunks

        if (
            (release_id is None) == (release_selector is None)
            or release_id == ""
            or release_selector not in (None, "latest_saved")
        ):
            raise DomainError("VKS_INVALID_SCOPE", "保存版本 ID 与选择方式只能选择一个")
        if not 0 <= prototype_page_offset <= MAX_PAGE_OFFSET:
            raise DomainError("VKS_INVALID_INPUT", "预览目录分页超出允许范围")
        reading = ReadingService(self)

        def has_readable_knowledge(s, choices):
            # The first readable item establishes eligibility. A prototype
            # action may rely on its selected parent page outside this batch.
            for batch in chunks(choices.items()):
                visible = reading.visible_ids(s, actor, pid, dict(batch), scope=choices)
                if not visible:
                    continue
                rows = s.execute(
                    select(Revision.id, Revision.metadata_json)
                    .join(Entity, Entity.id == Revision.entity_id)
                    .where(Revision.id.in_(visible.values()), Revision.project_id == pid, Entity.project_id == pid)
                )
                for rid, metadata in rows:
                    if COMPOSITION in metadata or metadata.get("status") == "removed":
                        continue
                    if ROOT not in metadata:
                        return True
                    if metadata[ROOT].get("kind") == "prototype" and readable(self, s, actor, pid, s.get(Revision, rid)):
                        return True
            return False

        with reading.db() as s:
            project = self.require(s, actor, pid)
            if release_selector:
                trashed = select(MaterialTrash.target_id).where(
                    MaterialTrash.project_id == pid,
                    MaterialTrash.target_id == Release.id,
                    MaterialTrash.kind.in_(("version", "purged_version")),
                ).exists()
                candidates = self._release_catalog(pid).where(~trashed).options(defer(Release.manifest_json))
                for release in s.scalars(candidates):
                    index = reading.index(s, release)
                    if has_readable_knowledge(s, index.selections):
                        break
                else:
                    raise DomainError("VKS_NO_SAVED_VERSION", "项目没有可读取的保存版本", 404)
                analysis = s.get(Analysis, release.analysis_set_id)
            else:
                analysis, release = reading.baseline(s, actor, pid, release_id=release_id)
                index = reading.index(s, release)
                if not has_readable_knowledge(s, index.selections):
                    raise DomainError("VKS_NOT_FOUND", "未找到保存版本", 404)
            workbench = []
            if release.manifest_json.get("knowledge_property_schema"):
                workbench.extend(("knowledge_properties", "saved_views", "knowledge_evidence"))
            if getattr(index, "embed_by_document", None) is not None:
                workbench.append("document_embeds")
            snapshot = index.reference_snapshot
            reference_capability = (
                isinstance(snapshot, dict) and snapshot.get("version") == 1
                and snapshot.get("resolver_version") == "document-references-v1"
            )
            pages, next_offset = PrototypePreviews(self).selected_pages(
                s, actor, pid, release, index.selections, query=prototype_page_query, offset=prototype_page_offset,
            )
            release_dto = self.release_dto(release)
            return {
                "project": self.project_dto(project),
                "release": release_dto,
                "scope": saved_scope(release_dto),
                "prototype_pages": pages,
                "prototype_pages_truncated": next_offset is not None,
                **({"prototype_pages_next_offset": next_offset} if next_offset is not None else {}),
                "sources": self._visible_sources(s, actor, pid, analysis.sources) if analysis else [],
                "modules": ModuleService(self).selected_context(s, actor, pid, analysis, index.selections),
                "capabilities": list(WORKSPACE_CAPABILITIES) + workbench +
                    (["document_references", "deep_reference_search"] if reference_capability else []),
                **({"document_references_version": 1} if reference_capability else {}),
                "unknowns": list(UNKNOWN),
            }

    def create_token(self, actor, pid, payload):
        return team_identity.create_token(self, actor, pid, payload)

    def token_dto(self, c):
        return {
            "id": c.id,
            "name": c.name,
            "scopes": c.scopes,
            "project_id": c.project_id,
            "expires_at": c.expires_at,
            "revoked": c.revoked,
            "created_at": c.created_at,
        }

    def tokens(self, actor, pid):
        with self.db() as s:
            self.require(s, actor, pid, "project:manage")
            return [
                self.token_dto(c)
                for c in s.scalars(
                    select(Credential)
                    .where(Credential.project_id == pid, Credential.kind == "token")
                    .order_by(Credential.created_at.desc())
                )
            ]

    def revoke_token(self, actor, pid, tid):
        with self.db() as s:
            self.require(s, actor, pid, "project:manage")
            c = s.get(Credential, tid)
            if not c or c.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到令牌", 404)
            c.revoked = True
            self.audit(s, actor, pid, "token.revoke", tid)
            return self.token_dto(c)

    def audit_dto(self, e):
        return {
            "id": e.id,
            "actor_id": e.actor_id,
            "action": e.action,
            "resource_id": e.resource_id,
            "outcome": e.outcome,
            "created_at": e.created_at,
        }

    def audit_events(self, actor, pid, filters=None):
        from datetime import datetime, timezone

        filters = filters or {}
        with self.db() as s:
            self.require(s, actor, pid, "audit:read")
            query = select(Audit).where(Audit.project_id == pid)
            for key in ("actor_id", "action", "resource_id", "outcome"):
                if filters.get(key):
                    query = query.where(getattr(Audit, key) == filters[key])
            for key, op in (("since", "after"), ("until", "before")):
                if filters.get(key):
                    try:
                        value = datetime.fromisoformat(str(filters[key]).replace("Z", "+00:00"))
                        if value.tzinfo is None:
                            raise ValueError()
                        value = value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                    except (ValueError, TypeError):
                        raise DomainError("VKS_INVALID_INPUT", "审计时间需要带时区的ISO8601格式") from None
                    query = query.where(Audit.created_at >= value if op == "after" else Audit.created_at <= value)
            if filters.get("cursor"):
                last = s.get(Audit, filters["cursor"])
                if not last or last.project_id != pid:
                    raise DomainError("VKS_INVALID_INPUT", "审计分页游标无效")
                query = query.where(
                    (Audit.created_at < last.created_at)
                    | ((Audit.created_at == last.created_at) & (Audit.id < last.id))
                )
            limit = filters.get("limit", 100)
            if not isinstance(limit, int) or not 1 <= limit <= 500:
                raise DomainError("VKS_INVALID_INPUT", "审计单页限制为1–500")
            return [
                self.audit_dto(e)
                for e in s.scalars(query.order_by(Audit.created_at.desc(), Audit.id.desc()).limit(limit))
            ]

    def members(self, actor, pid):
        return team_identity.list_members(self, actor, pid)

    def set_member(self, actor, pid, payload, version):
        return team_identity.set_member(self, actor, pid, payload, version)

    def _check_snapshot_access(self, s, actor, pid, manifest):
        """Authorize the exact immutable payload against current source policies."""
        from .document_embeds import check_embed_snapshot_access
        from .reading import ReadingService, chunks

        check_embed_snapshot_access(self, s, actor, pid, manifest.get("embed_snapshot"))
        # Keep exact facts alive for this transaction. The weak ORM identity map
        # otherwise reloads each revision, entity and artifact for every version
        # in the materials library (and again while saving a checkpoint).
        retained = s.info.setdefault("vks_prefetched", {})
        revision_ids = {row["entity_revision_id"] for row in manifest["selections"]}
        evidence_ids = set()
        relation_ids = set()
        for row in manifest["relations"]:
            relation_ids.add(row["id"])
            revision_ids.update((row["from_revision_id"], row["to_revision_id"]))
            evidence_ids.update(row["evidence_ids"])
        reading = ReadingService(self)
        missing = revision_ids - {key[1] for key in retained if key[0] is Revision}
        retained.update({(Revision, row.id): row for row in reading.revision_rows(s, missing)})
        for model, ids in ((Relation, relation_ids), (Evidence, evidence_ids)):
            for batch in chunks(rid for rid in ids if (model, rid) not in retained):
                retained.update({(model, row.id): row for row in s.scalars(select(model).where(model.id.in_(batch)))})
        reading.preload(s, evidence=[retained[(Evidence, rid)] for rid in evidence_ids if (Evidence, rid) in retained])
        # Only read transactions may reuse authorization results: a write
        # transaction can change source policy between two validations.
        checked = s.info.setdefault("vks_snapshot_visibility", {}) if s.info.get("vks_read_only") else {}

        def revision_visible(revision):
            key = (actor, pid, revision.id)
            if key not in checked:
                checked[key] = self._visible_revision(s, actor, pid, revision)
            return checked[key]

        visible = len(self._visible_sources(s, actor, pid, manifest["sources"])) == len(manifest["sources"])
        for selected in manifest["selections"]:
            revision = s.get(Revision, selected["entity_revision_id"])
            visible = visible and bool(
                revision
                and revision.project_id == pid
                and revision.entity_id == selected["entity_id"]
                and revision.content_sha256 == selected["content_sha256"]
                and revision_visible(revision)
            )
        for item in manifest["relations"]:
            relation = s.get(Relation, item["id"])
            visible = visible and bool(
                relation
                and relation.project_id == pid
                and relation.analysis_set_id == manifest["analysis_set_id"]
                and self._visible_relation(s, actor, pid, relation)
            )
            for key in ("from_revision_id", "to_revision_id"):
                revision = s.get(Revision, item[key])
                visible = visible and bool(revision and revision.project_id == pid and revision_visible(revision))
            for eid in item["evidence_ids"]:
                evidence = s.get(Evidence, eid)
                visible = visible and bool(
                    evidence
                    and evidence.project_id == pid
                    and evidence.analysis_set_id == manifest["analysis_set_id"]
                    and self._visible_evidence(s, actor, pid, evidence)
                )
        if not visible:
            raise DomainError("VKS_FORBIDDEN", "需要读取当前版本全部材料的权限", 403)

    def _saved_snapshot(self, s, actor, release):
        if release.storage_format != "legacy_manifest":
            raise DomainError("VKS_VERSION_FORMAT_UNSUPPORTED", "请使用 5.0 阅读入口", 409)
        manifest = release.manifest_json
        if (
            not isinstance(manifest, dict)
            or sha(canonical(manifest)) != release.manifest_sha256
            or manifest.get("project_id") != release.project_id
            or manifest.get("analysis_set_id") != release.analysis_set_id
        ):
            raise DomainError("VKS_INTEGRITY_ERROR", "发布清单摘要不匹配", 409)
        self._check_snapshot_access(s, actor, release.project_id, manifest)
        for view in manifest.get("knowledge_saved_views", []):
            if view.get("visibility") == "private" and view.get("owner_id") != actor.id:
                raise DomainError("VKS_FORBIDDEN", "此清单包含账号专属视图", 403)
        return dict(self.release_dto(release), manifest=manifest)

    def save_snapshot(self, actor, pid, payload, key, *, session=None):
        """Save the current knowledge selection as an immutable version."""
        from .document_embeds import freeze_embeds
        from .document_references import freeze_snapshot
        from .knowledge_properties import freeze_property_schema
        from .knowledge_views import freeze_saved_views
        from .prototype_read import validate_snapshot_prototypes

        with nullcontext(session) if session is not None else self.db() as s:
            project = self.require(s, actor, pid, "knowledge:edit")
            s.refresh(project, with_for_update=True)
            analysis = s.scalar(select(Analysis).where(Analysis.id == payload["analysis_set_id"]).with_for_update())
            if not analysis or analysis.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到知识基线", 404)

            def save():
                existing = s.scalar(select(Release).where(Release.analysis_set_id == analysis.id))
                if existing:
                    return self._saved_snapshot(s, actor, existing)
                release_id = uid()
                reference_snapshot, reference_details = freeze_snapshot(self, s, analysis, release_id)
                rows = self._revisions(s, analysis.id)
                if not rows:
                    raise DomainError("VKS_STATE_CONFLICT", "当前基线没有知识内容", 409)
                manifest = self._manifest(s, analysis, rows)
                manifest["reference_snapshot"] = reference_snapshot
                if reference_details:
                    manifest["reference_snapshot_details"] = reference_details
                properties = freeze_property_schema(s, pid)
                manifest["knowledge_property_schema"] = properties
                if payload.get("saved_views"):
                    manifest["knowledge_saved_views"] = freeze_saved_views(
                        self, s, actor, pid, release_id, payload["saved_views"], properties,
                    )
                manifest["embed_snapshot"] = freeze_embeds(
                    self, s, analysis, release_id, reference_snapshot, actor=actor,
                )
                self._check_snapshot_access(s, actor, pid, manifest)
                validate_snapshot_prototypes(s, pid, rows)
                from .portable_embed_scope import normal_release

                sequence = len(list(s.scalars(select(Release.id).where(Release.project_id == pid, normal_release())))) + 1
                result = Release(
                    id=release_id,
                    project_id=pid,
                    analysis_set_id=analysis.id,
                    release_no="v" + str(sequence),
                    manifest_sha256=sha(canonical(manifest)),
                    manifest_json=manifest,
                    published_by=actor.id,
                    change_note=payload.get("change_note", "保存知识版本"),
                )
                analysis.state = "frozen"
                if project.current_release_id is None:
                    project.current_release_id = result.id
                s.add(result)
                s.flush()
                self.audit(s, actor, pid, "snapshot.save", result.id)
                from .integration_sync import record

                record(s, pid, "release", result.id)
                return dict(self.release_dto(result), manifest=manifest)

            return self.idem(s, actor, pid, "snapshot.save", key, payload, save)

    def export(self, actor, pid, payload, key):
        # Keep existing idempotency fingerprints when the optional field is omitted.
        payload = {field: value for field, value in payload.items()
                   if field not in {"include_linked_graphs", "expand_embeds"} or value is not False}
        with self.db() as s:
            self.require(s, actor, pid, "knowledge:export")
            r = s.get(Release, payload["release_id"])
            if not r or r.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到发布版", 404)
            if payload["format"] not in ("markdown_bundle", "pdf", "vksbundle", "readonly_html"):
                raise DomainError("VKS_INVALID_INPUT", "不支持的导出格式")
            if payload.get("expand_embeds") and payload["format"] != "markdown_bundle":
                raise DomainError("VKS_INVALID_INPUT", "展开版 Markdown 仅用于 Markdown 导出")
            if payload.get("document_mode", "project") not in {"project", "original"}:
                raise DomainError("VKS_INVALID_INPUT", "不支持的文档导出方式")
            if payload.get("include_linked_graphs") and payload["format"] != "readonly_html":
                raise DomainError("VKS_INVALID_INPUT", "关联图谱仅支持单文件 HTML 成品库")
            if payload.get("local_vectors") and payload["format"] != "readonly_html":
                raise DomainError("VKS_INVALID_INPUT", "本地向量仅支持单文件 HTML 成品库")
            if payload.get("include_source"):
                self.require(s, actor, pid, "source:read")
            return self.idem(
                s,
                actor,
                pid,
                "export",
                key,
                payload,
                lambda: self.job_dto(
                    self._new_job(
                        s,
                        actor,
                        pid,
                        "export",
                        dict(
                            payload,
                            allowed_source=payload.get("include_source", False),
                            allowed_confidential=self._can(s, actor, pid, "source:read"),
                            allowed_trace=self._can(s, actor, pid, "trace:read"),
                        ),
                    )
                ),
            )

    def _perform_export(self, s, j, prepared=None):
        if j.input_json["format"] == "readonly_html":
            from .readonly_export import finalize

            return finalize(self, s, j, prepared)
        from .exports import perform_export

        return perform_export(self, s, j)

    def _authorize_export_download(self, s, actor, pid, jid, *, check_expiry=True):
        from .exports import visible_export_sources
        from .versioning.library_exports import FIXED, validate
        from .versioning.service import VersionService

        self.require(s, actor, pid, "knowledge:export")
        j = s.get(Job, jid)
        if not j or j.project_id != pid or j.kind != "export" or j.state != "succeeded" or j.created_by != actor.id:
            raise DomainError("VKS_NOT_FOUND", "未找到导出结果", 404)
        if j.result_json.get("removed_at"):
            raise DomainError("VKS_EXPORT_REMOVED", "成品库已删除", 410)
        source = None
        if FIXED in j.input_json:
            if check_expiry and j.result_json.get("download_until", "") <= now():
                raise DomainError("VKS_EXPORT_EXPIRED", "成品库下载已过期，请重新导出", 410)
            source = validate(VersionService(self), s, actor, j)
        if j.input_json["format"] == "readonly_html" and j.input_json.get("_export_navigation_scope_version") != 1:
            if not self._can(s, actor, pid, "source:read") or not self._can(s, actor, pid, "trace:read"):
                raise DomainError("VKS_FORBIDDEN", "旧成品库缺少完整目录来源范围，请重新导出", 403)
        if j.input_json.get("allowed_source") or j.input_json.get("allowed_confidential"):
            self.require(s, actor, pid, "source:read")
        if j.input_json.get("allowed_trace"):
            self.require(s, actor, pid, "trace:read")
        snapshots = set(j.input_json.get("_export_source_snapshot_ids", []))
        if j.input_json["format"] == "vksbundle" and "_export_source_snapshot_ids" not in j.input_json:
            release = s.get(Release, j.input_json["release_id"])
            if not release or release.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到导出结果", 404)
            snapshots = {
                source["source_snapshot_id"]
                for source in release.manifest_json.get("sources", [])
                if source.get("source_snapshot_id")
            }
        if snapshots != visible_export_sources(s, pid, snapshots, j.input_json):
            raise DomainError("VKS_FORBIDDEN", "导出内容的当前来源权限已变化，请重新导出", 403)
        from .versioning.library_exports import validate_dependencies

        validate_dependencies(self, s, actor, pid, j.input_json, j.input_json, source)
        if "_export_revision_ids" not in j.input_json and (
            not self._can(s, actor, pid, "source:read") or not self._can(s, actor, pid, "trace:read")
        ):
            raise DomainError("VKS_FORBIDDEN", "旧导出缺少准确输入范围，请重新导出", 403)
        return j.result_json["object_key"], j.result_json["filename"]

    @contextmanager
    def open_export_download(self, actor, pid, jid):
        from tempfile import TemporaryFile

        from .versioning.storage import protected_read

        def authorize(s):
            nonlocal key, name
            key, name = self._authorize_export_download(s, actor, pid, jid)

        key = name = None
        with TemporaryFile(dir=self.data_dir) as file:
            with protected_read(self, kind="export_download", authorize=authorize):
                try:
                    for chunk in self.objects.iter_bytes(key):
                        file.write(chunk)
                except OSError as exc:
                    if storage_full_error(exc):
                        raise
                    raise DomainError("VKS_INTEGRITY_ERROR", "导出文件完整性校验失败", 409) from exc
            with self.db() as s:
                self._authorize_export_download(s, actor, pid, jid, check_expiry=False)
                self.audit(s, actor, pid, "export.download", jid)
            file.seek(0)
            yield file, name

    def download_export(self, actor, pid, jid):
        with self.open_export_download(actor, pid, jid) as (file, name):
            return file.read(), name

    def read_artifact(self, artifact, *, session=None, limit=None):
        from .versioning.prototype_files import RUNTIME_FIELD

        if artifact.metadata_json.get(RUNTIME_FIELD) is True:
            session = session if session is not None else self.objects.current.get()
            if session is None:
                with self.Session() as reader:
                    return self.prototype_runtime.read(self.objects, reader, artifact, limit=limit)
            return self.prototype_runtime.read(self.objects, session, artifact, limit=limit)
        return self.objects.read(artifact.object_key, session=session, limit=limit)

    def artifact_bytes(self, actor, pid, aid):
        from .reading import ReadingService, artifact_policy
        from .prototype_previews import PREVIEW_PREFIX

        with self.db() as s:
            self.require(s, actor, pid)
            a = s.get(Artifact, aid)
            if not a or a.project_id != pid or a.relative_path.startswith(PREVIEW_PREFIX):
                raise DomainError("VKS_NOT_FOUND", "未找到文件", 404)
            policy = artifact_policy(s, a)
            if policy.get("offline_archive_invalid"):
                raise DomainError("VKS_NOT_FOUND", "未找到文件", 404)
            if a.kind == "source" or a.sensitivity == "confidential" or policy.get("requires_source_read"):
                self.require(s, actor, pid, "source:read")
            if a.kind in ("trace", "capture") or policy.get("requires_trace_read"):
                self.require(s, actor, pid, "trace:read")
            can_edit = self._can(s, actor, pid, "knowledge:edit")
            if not can_edit:
                aids = {
                    s.get(Revision, x["entity_revision_id"]).artifact_id
                    for r in s.scalars(select(Release).where(Release.project_id == pid, Release.storage_format == "legacy_manifest"))
                    for x in r.manifest_json["selections"]
                }
                if aid not in aids:
                    raise DomainError("VKS_NOT_FOUND", "未找到文件", 404)
            if a.kind == "fixture":
                reading = ReadingService(self)
                if not all(reading.permissions(s, actor, pid)) and not reading.prototype_artifact_visible(
                    s, actor, a, can_edit
                ):
                    raise DomainError("VKS_NOT_FOUND", "未找到文件", 404)
            raw = self.read_artifact(a)
            if a.relative_path == "offline/original.html" and (len(raw) != a.size_bytes or sha(raw) != a.sha256):
                raise DomainError("VKS_INTEGRITY_ERROR", "离线包原始文件完整性校验失败", 409)
            self.audit(s, actor, pid, "artifact.download", aid)
            return raw, Path(a.relative_path).name

    def scenario(self, actor, pid, sid, rid):
        with self.db() as s:
            self.require(s, actor, pid)
            r = s.get(Revision, rid)
            e = s.get(Entity, sid)
            if not r or not e or r.entity_id != sid or e.project_id != pid or e.type != "scenario":
                raise DomainError("VKS_NOT_FOUND", "未找到场景修订", 404)
            if not self._can(s, actor, pid, "knowledge:edit"):
                if not any(
                    any(x["entity_revision_id"] == rid for x in rel.manifest_json["selections"])
                    for rel in s.scalars(select(Release).where(Release.project_id == pid, Release.storage_format == "legacy_manifest"))
                ):
                    raise DomainError("VKS_NOT_FOUND", "未找到场景修订", 404)
            return {
                "scenario_id": sid,
                "scenario_revision_id": r.id,
                "entity_revision_id": r.id,
                "revision_no": 1,
                "content_sha256": r.content_sha256,
                "created_at": r.created_at,
                "dsl": r.metadata_json.get("dsl", {}),
            }
