"""Queue offline libraries from one existing, permission-checked version."""

from datetime import timedelta
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, tuple_
from sqlalchemy.orm import defer

from ..models import Job, Project, Release, now
from ..service import DomainError
from .models import LegacyReleaseRoot, ProjectHead, RetentionRoot
from .service import _active_release, _release_dto
from .storage import write_fence

EXPORTER = "vks.readonly-html.v2"
DOWNLOAD_SECONDS = int(timedelta(days=7).total_seconds())
ACTIVE = ("queued", "running", "retry_wait", "cancelling")
FIXED = "_fixed_library"
ExportModule = Literal["prototype", "documents", "graphs"]
MODULES: tuple[ExportModule, ...] = ("prototype", "documents", "graphs")


class LibraryExportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commit_id: str | None = Field(default=None, min_length=1, max_length=36)
    release_id: str | None = Field(default=None, min_length=1, max_length=36)
    document_mode: Literal["project", "standard", "handbook", "original"] = "project"
    include_source: bool = False
    local_vectors: bool = True
    modules: list[ExportModule] = Field(default_factory=lambda: list(MODULES), min_length=1, max_length=3)

    @model_validator(mode="after")
    def exact_source(self):
        if (self.commit_id is None) == (self.release_id is None):
            raise ValueError("导出需要一个准确提交或命名版本")
        if len(set(self.modules)) != len(self.modules):
            raise ValueError("导出模块不能重复")
        if "modules" in self.model_fields_set:
            self.modules = [module for module in MODULES if module in self.modules]
        if "documents" not in self.modules:
            self.local_vectors = False
        if self.modules == ["graphs"]:
            self.include_source = False
        return self


class PinnedLibrarySource(BaseModel):
    commit_id: str | None = None
    release_id: str | None = None
    root_hash: str | None = None
    manifest_sha256: str | None = None
    storage_format: str
    name: str
    created_at: str
    warnings: list[str] = Field(default_factory=list)


class LibraryExportContext(PinnedLibrarySource):
    current: bool
    can_include_source: bool
    document_mode: Literal["auto", "standard", "handbook", "original"]


class LibraryExportJob(BaseModel):
    id: str
    state: str
    stage: str
    progress: int
    source: PinnedLibrarySource


class LibraryDocumentPreview(BaseModel):
    mode: Literal["standard", "handbook", "original"]
    original_documents: int
    fallback_documents: int
    fallback_titles: list[str]


class LibraryExportPreview(BaseModel):
    graphs: int | None
    historical_sections: int
    warnings: list[str]
    documents: LibraryDocumentPreview | None = None


class LibraryExportReceipt(BaseModel):
    id: str
    created_at: str
    modules: list[ExportModule] | None = None
    download_url: str | None = None
    download_until: str | None = None


class LibraryExportHistory(BaseModel):
    items: list[LibraryExportReceipt]
    next_before: str | None = None


class LibraryExportRemoval(BaseModel):
    id: str
    removed_at: str


def _history_scope(actor, pid):
    return (
        Job.project_id == pid, Job.created_by == actor.id, Job.kind == "export", Job.state == "succeeded",
        Job.input_json["format"].as_string() == "readonly_html",
    )


def history(versions, actor, pid, limit, before):
    # Receipts contain the actor's option choices, with no source or result metadata.
    # Every download still goes through the normal exact-source authorization.
    with versions.reading.db() as s:
        versions.service.require(s, actor, pid, "knowledge:export")
        scope = _history_scope(actor, pid)
        statement = select(
            Job.id, Job.created_at, Job.input_json["modules"], Job.result_json["download_until"].as_string(),
        ).where(*scope, Job.result_json["object_key"].as_string().is_not(None))
        if before is not None:
            cursor = s.execute(select(Job.created_at, Job.id).where(*scope, Job.id == before)).first()
            if cursor is None:
                raise DomainError("VKS_NOT_FOUND", "未找到导出记录", 404)
            statement = statement.where(tuple_(Job.created_at, Job.id) < tuple(cursor))
        jobs = s.execute(statement.order_by(Job.created_at.desc(), Job.id.desc()).limit(limit + 1)).all()
        stamp = now()
        items = []
        for jid, created_at, modules, expires in jobs[:limit]:
            items.append({
                "id": jid, "created_at": created_at,
                "modules": modules,
                "download_until": expires,
                "download_url": f"/api/v1/projects/{pid}/exports/{jid}/download"
                if expires is None or expires > stamp else None,
            })
        return {"items": items, "next_before": items[-1]["id"] if len(jobs) > limit else None}


def remove(versions, actor, pid, jid):
    service = versions.service
    with service.db() as s:
        service.require(s, actor, pid, "knowledge:export")
        job = s.scalar(select(Job).where(*_history_scope(actor, pid), Job.id == jid).with_for_update())
        if job is None:
            raise DomainError("VKS_NOT_FOUND", "未找到导出记录", 404)
        if removed := job.result_json.get("removed_at"):
            return {"id": jid, "removed_at": removed}
        # Remove this receipt's retention reference. The normal sweep handles shared
        # hashes, active download leases and the quarantine grace period.
        write_fence(s)
        stamp = now()
        job.result_json = {
            key: value for key, value in job.result_json.items() if key not in {"object_key", "download_url"}
        } | {"removed_at": stamp, "download_until": stamp}
        service.audit(s, actor, pid, "export.remove", jid)
        return {"id": jid, "removed_at": stamp}


def _source(versions, s, actor, pid, commit_id, release_id):
    if (commit_id is None) == (release_id is None):
        raise DomainError("VKS_INVALID_SCOPE", "导出需要一个准确提交或命名版本")
    versions.authorize_read_scope(s, actor, pid, release_id)
    if not release_id:
        commit = versions._commit(s, pid, commit_id)
        return {
            "commit_id": commit.id,
            "root_hash": commit.root_hash,
            "storage_format": "state_root",
            "name": f"记录 #{commit.sequence}",
            "created_at": commit.created_at,
            "warnings": [],
        }
    release = versions._named(s, pid, release_id)
    scope = _release_dto(release)
    # The source selector remains the release ID even when it has an underlying commit.
    scope["name"] = scope["name"] or scope["release_no"]
    scope["warnings"] = []
    if release.storage_format == "legacy_manifest":
        legacy = s.get(LegacyReleaseRoot, release_id)
        retained = s.get(RetentionRoot, ("legacy", release_id)) if legacy else None
        if legacy and retained and retained.root_hash == legacy.root_hash and legacy.manifest_sha256 == release.manifest_sha256:
            scope["root_hash"] = legacy.root_hash
        if not legacy or not scope.get("root_hash") or legacy.graph_coverage != "recorded-release-sidecars":
            scope["warnings"].append("该旧保存版没有可校验的固定图谱记录，成品库将保留可读取的文档、原型和关联。")
    return scope


def context(versions, actor, pid, commit_id=None, release_id=None):
    from ..document_presentation import presentation_at_root, presentation_for_release
    from .state_tree import StateTree

    service = versions.service
    with versions.reading.db() as s:
        service.require(s, actor, pid, "knowledge:export")
        current = False
        if commit_id is None and release_id is None:
            head = s.get(ProjectHead, pid)
            if head and service.catalogue_writes and all(
                service._can(s, actor, pid, scope) for scope in ("source:read", "trace:read")
            ):
                commit_id = head.head_commit_id
                current = True
            else:
                release_id = s.scalar(
                    select(Release.id).where(Release.project_id == pid, _active_release())
                    .order_by(Release.created_at.desc(), Release.id.desc()).limit(1)
                )
                if not release_id:
                    raise DomainError(
                        "VKS_EXPORT_SOURCE_REQUIRED", "当前没有可导出的固定版本。请先在版本管理保存一个可读取的版本。", 409,
                    )
        result = _source(versions, s, actor, pid, commit_id, release_id)
        presentation = (
            presentation_at_root(StateTree(service.objects, s), pid, result["root_hash"])
            if result["storage_format"] == "state_root"
            else presentation_for_release(s, s.get(Release, release_id))
        )
        return {
            **result,
            "current": current,
            "can_include_source": service._can(s, actor, pid, "source:read"),
            "document_mode": presentation["mode"],
        }


def enqueue(versions, actor, pid, payload, key):
    service = versions.service
    with service.db() as s:
        service.require(s, actor, pid, "knowledge:export")
        if payload["include_source"]:
            service.require(s, actor, pid, "source:read")
        # Project/foreign-key locks precede the storage fence, as with other publications.
        s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
        write_fence(s)
        scope = _source(versions, s, actor, pid, payload.get("commit_id"), payload.get("release_id"))

        def start():
            pinned = scope | {"exporter": EXPORTER}
            head = s.get(ProjectHead, pid)
            if (
                head and payload.get("commit_id") == head.head_commit_id
                and "graphs" in payload.get("modules", MODULES)
            ):
                from .graphs import graph_workspace, pin_workspace_export_graphs
                from .state_tree import StateTree

                if not graph_workspace(StateTree(service.objects, s), pid, pinned["root_hash"]) and (
                    graph_root := pin_workspace_export_graphs(service, s, pid)
                ):
                    pinned["linked_graphs_root"] = graph_root
            job = service._new_job(
                s, actor, pid, "export", {**payload, "format": "readonly_html", FIXED: pinned},
            )
            return {**service.job_dto(job), "source": scope}

        return service.idem(s, actor, pid, "export.fixed_library", key, payload, start)


def preview(versions, actor, pid, options):
    from ..business_graphs import BusinessGraphService
    from ..readonly_export import capabilities, project_job
    from .graphs import graph_workspace
    from .state_tree import StateTree

    service = versions.service
    with versions.reading.db() as s:
        service.require(s, actor, pid, "knowledge:export")
        if options["include_source"]:
            service.require(s, actor, pid, "source:read")
        scope = _source(versions, s, actor, pid, options.get("commit_id"), options.get("release_id"))
        modules = options.get("modules", MODULES)
        head = s.get(ProjectHead, pid) if options.get("commit_id") else None
        legacy_graphs = (
            "graphs" in modules and head and head.head_commit_id == options["commit_id"]
            and not graph_workspace(StateTree(service.objects, s), pid, scope["root_hash"])
            and BusinessGraphService(service)._registry(pid)
        )
        if legacy_graphs:
            options = {**options, "modules": [module for module in modules if module != "graphs"]}
        job = SimpleNamespace(project_id=pid, input_json={**options, FIXED: scope})
        result = project_job(service, s, actor, job, capabilities(service, s, actor, job), coverage_only=True)[0]
        if legacy_graphs:
            result["graphs"] = None
            result["warnings"].append("此工作区使用旧版图谱关联，导出任务将固定并核对可带走的图谱。")
        return result


def validate(versions, s, actor, job):
    request = job.input_json
    source = _source(versions, s, actor, job.project_id, request.get("commit_id"), request.get("release_id"))
    pinned = request[FIXED]
    if any(source.get(key) != pinned.get(key) for key in ("root_hash", "manifest_sha256", "storage_format", "commit_id")):
        raise DomainError("VKS_VERSION_CONFLICT", "固定导出来源已变化，请从版本管理重新选择", 409)
    if request["include_source"]:
        versions.service.require(s, actor, job.project_id, "source:read")
    return pinned


def validate_dependencies(service, s, actor, pid, request, deps, source):
    """Recheck only the permission closure used to build this product."""
    from ..exports import allow_artifact
    from ..materials import MaterialTrash
    from ..models import Artifact, Relation, Revision
    from ..reading import ReadingService, chunks
    from .export import dependency_scope, export_evidence, export_relation, release_projection

    artifact_ids = set(deps.get("_export_artifact_ids", ()))
    artifacts = {
        art.id: art for batch in chunks(artifact_ids) for art in s.scalars(
            select(Artifact).where(Artifact.project_id == pid, Artifact.id.in_(batch))
        )
    }
    if artifacts.keys() != artifact_ids or any(not allow_artifact(art, request, s) for art in artifacts.values()):
        raise DomainError("VKS_FORBIDDEN", "导出原型或出处的当前权限已变化，请重新导出", 403)
    revision_ids = set(deps.get("_export_revision_ids", ()))
    origin_ids = set(deps.get("_export_graph_origin_ids", ()))
    for batch in chunks(origin_ids):
        origins = set(s.scalars(select(Release.id).where(
            Release.project_id == pid, Release.id.in_(batch),
            Release.id.not_in(select(MaterialTrash.target_id).where(
                MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
            )),
        )))
        if origins != set(batch):
            raise DomainError("VKS_FORBIDDEN", "导出图谱的来源版本已变化，请重新导出", 403)
    revisions = {
        row.id: row for batch in chunks(revision_ids) for row in s.scalars(
            select(Revision).where(
                Revision.project_id == pid, Revision.id.in_(batch)
            ).options(defer(Revision.inline_content))
        )
    }
    relation_ids = deps.get("_export_relation_ids", ())
    evidence_ids = deps.get("_export_evidence_ids", ())
    fixed = None
    if relation_ids or evidence_ids:
        if source and source["storage_format"] == "state_root":
            fixed = dependency_scope(service, s, pid, source["root_hash"], relation_ids, evidence_ids)
        else:
            saved = s.get(Release, request["release_id"])
            if saved and saved.project_id == pid and saved.storage_format == "state_root":
                fixed = release_projection(service, s, actor, pid, saved, include_graphs=False)[0]
    evidence = [export_evidence(s, fixed, eid) for eid in evidence_ids]
    ReadingService(service).preload(s, revisions.values(), (row for row in evidence if row is not None))

    def relation_denied(rid):
        row = export_relation(fixed, {"id": rid}) if fixed else s.get(Relation, rid)
        return not row or row.project_id != pid or not service._visible_relation(s, actor, pid, row)

    if (
        revisions.keys() != revision_ids or any(
            not service._visible_revision(s, actor, pid, row) for row in revisions.values()
        )
        or any(relation_denied(rid) for rid in relation_ids)
        or any(not service._visible_evidence(s, actor, pid, row) for row in evidence)
    ):
        raise DomainError("VKS_FORBIDDEN", "导出内容的当前来源权限已变化，请重新导出", 403)


def protected_export_roots(s, project_id=None):
    fixed = Job.input_json[FIXED]
    downloads = Job.result_json["download_until"].as_string()
    statement = select(fixed["root_hash"].as_string(), fixed["linked_graphs_root"].as_string()).where(
        Job.kind == "export",
        fixed["exporter"].as_string().is_not(None),
        Job.result_json["removed_at"].as_string().is_(None),
        (Job.state.in_(ACTIVE)) | ((Job.state == "succeeded") & (downloads >= now())),
    )
    if project_id is not None:
        statement = statement.where(Job.project_id == project_id)
    return {root for row in s.execute(statement) for root in row if root}
