"""REST endpoints for explicit 5.0 project scopes."""

from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..owner_snapshot import snapshot_read
from ..materials import MaterialService, SaveMaterialVersion
from ..prototype_contracts import PrototypeEnvelope
from ..schemas import DraftInput
from ..service import Actor, DomainError
from . import library_exports, schedule
from .assistant import HistoricalAssistant
from .backup import latest_backup_manifest_status, newest_records
from .comparison_jobs import ComparisonJobs
from .contracts import (
    DocumentSnippet,
    HistoryStatistics,
    ObjectHistory,
    PrototypeFiles,
    RestorePlanOutput,
    RestoreResult,
    StudioHistoryPage,
    StudioVersionComparison,
    StudioVersionHistory,
    VersionAnswer,
    VersionComparisonTask,
    VersionDomain,
    VersionIndexStatus,
    VersionInfo,
    VersionSearch,
    VersionTrash,
)
from .library_exports import (
    LibraryExportContext,
    LibraryExportHistory,
    LibraryExportInput,
    LibraryExportJob,
    LibraryExportPreview,
    LibraryExportRemoval,
)
from .material_history import DOCUMENT_PACKAGES, compare_package, package_documents, package_history
from .models import BackupRecord
from .reader import SnapshotReader
from .restore import RestoreService
from .service import VersionService, _release_dto
from .storage import StorageService, _owner
from .vectors import HistoricalVectors


class GraphAdoptionInput(BaseModel):
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class VersionName(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=160)
    commit_id: str | None = Field(default=None, min_length=1, max_length=36)


class ComparisonInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_commit: str | None = Field(default=None, min_length=1, max_length=36)
    from_release: str | None = Field(default=None, min_length=1, max_length=36)
    to_commit: str | None = Field(default=None, min_length=1, max_length=36)
    to_release: str | None = Field(default=None, min_length=1, max_length=36)
    offset: int = Field(default=0, ge=0, le=500000)
    limit: int = Field(default=100, ge=1, le=200)

    @model_validator(mode="after")
    def exact_scopes(self):
        if (self.from_commit is None) == (self.from_release is None) or (self.to_commit is None) == (
            self.to_release is None
        ):
            raise ValueError("比较两侧各需要一个准确提交或命名版本")
        return self


class StudioComparisonInput(ComparisonInput):
    domain: VersionDomain | None = None
    package_id: str | None = Field(default=None, min_length=1, max_length=36)


class RestoreInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commit_id: str = Field(min_length=1, max_length=36)
    scope_kind: Literal["project", "document", "prototype", "document_package", "graph"]
    target_id: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def valid_target(self):
        if (self.target_id is None) != (self.scope_kind == "project"):
            raise ValueError("资料局部恢复需要准确对象，项目恢复无需指定对象")
        return self


class RestoreConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class RetentionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commit_ids: list[Annotated[str, Field(min_length=1, max_length=36)]] = Field(min_length=1, max_length=500)


class BackupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=36)


class VersionTrashInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deleted: bool


class DefaultReadingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    release_id: str = Field(min_length=1, max_length=36)


class ScheduleInput(BackupInput):
    enabled: bool
    interval_hours: int = Field(default=24, ge=1, le=720)


class VersionSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    commit_id: str | None = Field(default=None, min_length=1, max_length=36)
    release_id: str | None = Field(default=None, min_length=1, max_length=36)

    @model_validator(mode="after")
    def exact_version(self):
        if (self.commit_id is None) == (self.release_id is None):
            raise ValueError("请选择一个准确提交或保存版")
        return self


class HistoricalQuestion(VersionSelection):
    question: str = Field(min_length=1, max_length=2000)
    retrieval_mode: Literal["keyword", "hybrid"] = "keyword"


def _generation(value):
    result = value.strip().removeprefix('"').removesuffix('"')
    if not result.isascii() or not result.isdecimal() or len(result) > 10:
        raise DomainError("VKS_INVALID_INPUT", "If-Match 必须是工作区代次")
    return int(result)


def install_versioning(app, service, actor, envelope):
    versions = VersionService(service)
    comparisons = ComparisonJobs(versions)
    restore = RestoreService(versions)
    reader = SnapshotReader(versions)
    assistant = HistoricalAssistant(reader)
    vectors = HistoricalVectors(reader)
    storage = StorageService(service)
    base = "/api/v5/projects/{pid}"
    ActorDep = Annotated[Actor, Depends(actor)]
    Limit = Annotated[int, Query(ge=1, le=100)]
    Expected = Annotated[str, Header(alias="If-Match")]
    Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]

    @app.get(
        base + "/versioning/context", response_model=PrototypeEnvelope[VersionInfo], response_model_exclude_unset=True
    )
    def context(
        pid: str,
        request: Request,
        a: ActorDep,
        commit_id: str | None = None,
        release_id: str | None = None,
        selector: Literal["default", "latest_saved", "recent_baseline"] | None = None,
        package_id: Annotated[str | None, Query(min_length=1, max_length=36)] = None,
    ):
        return envelope(request, versions.context(
            a, pid, commit_id=commit_id, release_id=release_id, selector=selector, package_id=package_id,
        ))

    @app.put(
        base + "/versioning/default", response_model=PrototypeEnvelope[VersionInfo], response_model_exclude_unset=True
    )
    def set_default(pid: str, body: DefaultReadingInput, request: Request, a: ActorDep, key: Key):
        return envelope(request, versions.set_default(a, pid, body.release_id, key))

    @app.get(base + "/history", response_model=PrototypeEnvelope[StudioVersionHistory], response_model_exclude_unset=True)
    @snapshot_read
    def history(
        pid: str, request: Request, a: ActorDep, after: str | None = None, limit: Limit = 50,
        domain: VersionDomain | None = None, kind: Literal["all", "release", "commit"] = "all",
        query: Annotated[str | None, Query(max_length=160)] = None,
    ):
        return envelope(request, versions.history(
            a, pid, after=after, limit=limit, domain=domain, kind=kind, query=query, statistics=True,
        ))

    @app.get(base + "/history/statistics", response_model=PrototypeEnvelope[HistoryStatistics])
    def history_statistics(
        pid: str, request: Request, a: ActorDep, kind: Literal["all", "release", "commit"] = "all",
        query: Annotated[str | None, Query(max_length=160)] = None,
    ):
        return envelope(request, versions.history(a, pid, kind=kind, query=query, statistics_only=True))

    @app.get(base + "/history/page", response_model=PrototypeEnvelope[StudioHistoryPage], response_model_exclude_unset=True)
    def history_page(
        pid: str, request: Request, a: ActorDep, after: str | None = None, limit: Limit = 50,
        domain: VersionDomain | None = None, kind: Literal["all", "release", "commit"] = "all",
        query: Annotated[str | None, Query(max_length=160)] = None,
    ):
        return envelope(request, versions.history(
            a, pid, after=after, limit=limit, domain=domain, kind=kind, query=query, summaries=True,
        ))

    @app.get(base + "/commits/{cid}", response_model=PrototypeEnvelope[VersionInfo], response_model_exclude_unset=True)
    def commit(pid: str, cid: str, request: Request, a: ActorDep):
        return envelope(request, versions.context(a, pid, commit_id=cid))

    @app.post(base + "/versions", response_model=PrototypeEnvelope[VersionInfo], response_model_exclude_unset=True)
    def name(pid: str, body: VersionName, request: Request, a: ActorDep, expected: Expected, key: Key):
        return envelope(
            request, versions.save_named(a, pid, body.model_dump(exclude_none=True), _generation(expected), key)
        )

    @app.get(base + "/versions/trash", response_model=PrototypeEnvelope[VersionTrash], response_model_exclude_unset=True)
    def version_trash(pid: str, request: Request, a: ActorDep, after: str | None = None, limit: Limit = 50):
        return envelope(request, versions.version_trash(a, pid, after=after, limit=limit))

    @app.post(base + "/versions/{release_id}/trash", response_model=PrototypeEnvelope[dict])
    def set_version_deleted(pid: str, release_id: str, body: VersionTrashInput, request: Request, a: ActorDep, key: Key):
        return envelope(request, versions.set_version_deleted(a, pid, release_id, body.deleted, key))

    @app.post(
        base + "/versions/workspace", response_model=PrototypeEnvelope[VersionInfo],
        response_model_exclude_unset=True,
    )
    def name_workspace(pid: str, body: SaveMaterialVersion, request: Request, a: ActorDep, key: Key):
        values = body.model_dump(mode="json", exclude_none=True)
        if service.catalogue_writes:
            return envelope(request, versions.save_workspace(a, pid, values, key, intermediate=False))
        saved = MaterialService(service).checkpoint(
            a, pid, values["analysis_set_id"], values["name"], key,
            expected_selection_version=values.get("expected_selection_version"),
            expected_documents={row["document_id"]: row["revision_id"] for row in values.get("expected_documents", [])},
            saved_views=values.get("saved_views"),
        )
        with versions.reading.db() as s:
            return envelope(request, _release_dto(versions._named(s, pid, saved["id"])))

    @app.post(
        base + "/comparisons",
        response_model=PrototypeEnvelope[StudioVersionComparison | VersionComparisonTask],
        response_model_exclude_unset=True,
    )
    def compare(pid: str, body: StudioComparisonInput, request: Request, a: ActorDep):
        payload = body.model_dump(exclude_none=True)
        if body.package_id:
            return envelope(request, compare_package(versions, a, pid, payload))
        return envelope(request, comparisons.compare(a, pid, payload))

    @app.get(
        base + "/comparisons/{job_id}",
        response_model=PrototypeEnvelope[StudioVersionComparison | VersionComparisonTask],
        response_model_exclude_unset=True,
    )
    def comparison_result(
        pid: str,
        job_id: str,
        request: Request,
        a: ActorDep,
        offset: Annotated[int, Query(ge=0, le=500000)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
        domain: VersionDomain | None = None,
    ):
        return envelope(request, comparisons.read(a, pid, job_id, offset, limit, domain))

    @app.get(
        base + "/objects/{stable_id}/history",
        response_model=PrototypeEnvelope[ObjectHistory],
        response_model_exclude_unset=True,
    )
    def object_history(
        pid: str, stable_id: str, request: Request, a: ActorDep,
        before: Annotated[int | None, Query(ge=1)] = None, limit: Limit = 50,
        domain: Literal["graphs", "document_packages"] | None = None,
        named: bool = False, after: str | None = None,
    ):
        if domain == DOCUMENT_PACKAGES:
            return envelope(request, package_history(
                versions, a, pid, stable_id, before, limit, named=named, after=after,
            ))
        return envelope(request, versions.object_history(a, pid, stable_id, before=before, limit=limit, domain=domain))

    @app.get(
        base + "/commits/{cid}/changes",
        response_model=PrototypeEnvelope[StudioVersionComparison],
        response_model_exclude_unset=True,
    )
    def commit_changes(
        pid: str,
        cid: str,
        request: Request,
        a: ActorDep,
        offset: Annotated[int, Query(ge=0, le=500000)] = 0,
        limit: Limit = 100,
        domain: VersionDomain | None = None,
    ):
        return envelope(request, versions.compare(
            a, pid, None, cid, offset=offset, limit=limit, parent=True, domain=domain, statistics=True,
        ))

    @app.get(
        base + "/documents/{stable_id}/excerpt",
        response_model=PrototypeEnvelope[DocumentSnippet],
        response_model_exclude_unset=True,
    )
    def excerpt(
        pid: str,
        stable_id: str,
        request: Request,
        a: ActorDep,
        commit_id: str | None = None,
        release_id: str | None = None,
        offset: Annotated[int, Query(ge=0)] = 0,
        max_chars: Annotated[int, Query(ge=100, le=30000)] = 12000,
        section_revision_id: Annotated[str | None, Query(min_length=1, max_length=96)] = None,
    ):
        document = versions.document(
            a, pid, stable_id, commit_id=commit_id, release_id=release_id,
            snippet=True, section_revision_id=section_revision_id,
        )
        markdown = document["markdown"]
        end = min(len(markdown), offset + max_chars)
        return envelope(
            request,
            {
                "document_id": stable_id,
                "document_revision_id": document["entity_revision_id"],
                **({"section_revision_id": section_revision_id} if section_revision_id else {}),
                "markdown": markdown[offset:end],
                "scope": document["scope"],
                "offset": offset,
                "next_offset": end if end < len(markdown) else None,
                "total_chars": len(markdown),
            },
        )

    @app.get(base + "/documents")
    def documents(
        pid: str, request: Request, a: ActorDep, commit_id: str | None = None, release_id: str | None = None,
        package_id: Annotated[str | None, Query(min_length=1, max_length=36)] = None,
    ):
        if package_id:
            return envelope(request, package_documents(versions, a, pid, package_id, commit_id, release_id))
        return envelope(request, versions.document_catalog(a, pid, commit_id=commit_id, release_id=release_id))

    @app.get(base + "/documents/{stable_id}")
    def document(
        pid: str,
        stable_id: str,
        request: Request,
        a: ActorDep,
        commit_id: str | None = None,
        release_id: str | None = None,
    ):
        return envelope(request, versions.document(a, pid, stable_id, commit_id=commit_id, release_id=release_id))

    @app.put(base + "/documents/{stable_id}/draft")
    def save_document(
        pid: str,
        stable_id: str,
        body: DraftInput,
        request: Request,
        a: ActorDep,
        expected: Expected,
        key: Key,
        row_version: Annotated[str, Header(alias="X-Document-Version")],
    ):
        values = body.model_dump(mode="json", exclude_unset=True)
        values.setdefault("locked_section_ids", [])
        return envelope(
            request, versions.save_document(a, pid, stable_id, values, row_version, _generation(expected), key)
        )

    @app.post(
        base + "/restore-plans", response_model=PrototypeEnvelope[RestorePlanOutput], response_model_exclude_unset=True
    )
    def prepare_restore(pid: str, body: RestoreInput, request: Request, a: ActorDep, expected: Expected):
        return envelope(
            request, restore.prepare(a, pid, body.commit_id, body.scope_kind, body.target_id, _generation(expected))
        )

    @app.post(
        base + "/restore-plans/{plan_id}/apply",
        response_model=PrototypeEnvelope[RestoreResult],
        response_model_exclude_unset=True,
    )
    def apply_restore(pid: str, plan_id: str, body: RestoreConfirmation, request: Request, a: ActorDep, key: Key):
        return envelope(request, restore.apply(a, pid, plan_id, body.fingerprint, key, allow_background=True))

    @app.get(base + "/prototypes")
    def prototypes(
        pid: str, request: Request, a: ActorDep, commit_id: str | None = None, release_id: str | None = None
    ):
        return envelope(request, reader.packages(a, pid, commit_id, release_id))

    @app.get(base + "/prototypes/{package_id}/content", response_class=Response)
    def prototype(
        pid: str,
        package_id: str,
        a: ActorDep,
        request: Request,
        commit_id: str | None = None,
        release_id: str | None = None,
    ):
        from ..interactive import _matches_package_etag

        raw, digest = reader.prototype(a, pid, commit_id, release_id, package_id)
        headers = {"ETag": f'W/"{digest}"', "Content-Security-Policy": "default-src 'none'; sandbox"}
        if _matches_package_etag(",".join(request.headers.getlist("if-none-match")), digest):
            return Response(status_code=304, headers=headers)
        return Response(raw, media_type="application/octet-stream", headers=headers)

    @app.get(
        base + "/prototypes/{package_id}/files",
        response_model=PrototypeEnvelope[PrototypeFiles],
        response_model_exclude_unset=True,
    )
    def prototype_files(
        pid: str,
        package_id: str,
        request: Request,
        a: ActorDep,
        commit_id: str | None = None,
        release_id: str | None = None,
    ):
        return envelope(request, reader.prototype_files(a, pid, commit_id, release_id, package_id))

    @app.get(base + "/prototypes/{package_id}/file", response_class=Response)
    def prototype_file(
        pid: str,
        package_id: str,
        a: ActorDep,
        path: Annotated[str, Query(min_length=1, max_length=8192)],
        commit_id: str | None = None,
        release_id: str | None = None,
    ):
        raw, digest = reader.prototype_file(a, pid, commit_id, release_id, package_id, path)
        return Response(
            raw,
            media_type="application/octet-stream",
            headers={
                "ETag": f'W/"{digest}"',
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote(PurePosixPath(path).name, safe=""),
                "X-VKS-File-Size": str(len(raw)),
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    @app.get(base + "/documents/{stable_id}/attachments", response_class=Response)
    def attachment(
        pid: str,
        stable_id: str,
        a: ActorDep,
        path: Annotated[str, Query(min_length=1, max_length=8192)],
        commit_id: str | None = None,
        release_id: str | None = None,
        document_revision_id: Annotated[str | None, Query(min_length=1, max_length=96)] = None,
    ):
        raw, media = reader.attachment(
            a, pid, commit_id, release_id, stable_id, path, document_revision_id=document_revision_id,
        )
        if media not in {"image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"}:
            media = "application/octet-stream"
        return Response(raw, media_type=media, headers={"Content-Security-Policy": "default-src 'none'; sandbox"})

    @app.get(base + "/search", response_model=PrototypeEnvelope[VersionSearch], response_model_exclude_unset=True)
    def search(
        pid: str,
        request: Request,
        a: ActorDep,
        query: Annotated[str, Query(min_length=1, max_length=2000)],
        commit_id: str | None = None,
        release_id: str | None = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        retrieval_mode: Literal["keyword", "hybrid"] = "keyword",
    ):
        return envelope(
            request, reader.search(a, pid, commit_id, release_id, query, limit, retrieval_mode=retrieval_mode)
        )

    @app.post(base + "/answer", response_model=PrototypeEnvelope[VersionAnswer], response_model_exclude_unset=True)
    def answer_version(pid: str, body: HistoricalQuestion, request: Request, a: ActorDep):
        return envelope(
            request, assistant.answer(a, pid, body.commit_id, body.release_id, body.question, body.retrieval_mode)
        )

    @app.get(
        base + "/vector-index", response_model=PrototypeEnvelope[VersionIndexStatus], response_model_exclude_unset=True
    )
    def version_index_status(
        pid: str,
        request: Request,
        a: ActorDep,
        commit_id: str | None = None,
        release_id: str | None = None,
    ):
        return envelope(request, vectors.status(a, pid, commit_id, release_id))

    @app.post(base + "/vector-index", status_code=202)
    def index_version(pid: str, body: VersionSelection, request: Request, a: ActorDep, key: Key):
        return envelope(request, vectors.start(a, pid, body.commit_id, body.release_id, key))

    @app.get(base + "/documents/{stable_id}/links")
    def document_links(
        pid: str,
        stable_id: str,
        request: Request,
        a: ActorDep,
        commit_id: str | None = None,
        release_id: str | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        offset: Annotated[int, Query(ge=0, le=500000)] = 0,
    ):
        return envelope(request, reader.document_links(a, pid, commit_id, release_id, stable_id, limit, offset))

    @app.get(base + "/graphs/adoption")
    def preview_graph_adoption(
        pid: str, request: Request, response: Response, a: ActorDep,
        verify_backup: Annotated[bool, Query(description="为实例所有者核对最近一次备份的清单摘要")] = False,
    ):
        from .graphs import adopt_graph_workspace

        preview = adopt_graph_workspace(versions, a, pid)
        if verify_backup:
            response.headers["Cache-Control"] = "no-store"
            preview["backup_verification"] = latest_backup_manifest_status(service, a)
        return envelope(request, preview)

    @app.post(base + "/graphs/adoption")
    def adopt_legacy_graphs(pid: str, body: GraphAdoptionInput, request: Request, a: ActorDep, key: Key):
        from .graphs import adopt_graph_workspace

        return envelope(request, adopt_graph_workspace(versions, a, pid, fingerprint=body.fingerprint, key=key))

    @app.get(base + "/graphs")
    def graphs(
        pid: str, request: Request, a: ActorDep, commit_id: str | None = None, release_id: str | None = None,
        graph_id: Annotated[str | None, Query(min_length=1, max_length=180)] = None,
    ):
        return envelope(request, reader.graphs(a, pid, commit_id, release_id, graph_id=graph_id))

    @app.get(base + "/exports/context", response_model=PrototypeEnvelope[LibraryExportContext],
             response_model_exclude_unset=True)
    def library_export_context(
        pid: str, request: Request, a: ActorDep, commit_id: str | None = None, release_id: str | None = None,
    ):
        return envelope(request, library_exports.context(versions, a, pid, commit_id, release_id))

    @app.post(base + "/exports/preview", response_model=PrototypeEnvelope[LibraryExportPreview])
    def preview_library_export(pid: str, body: LibraryExportInput, request: Request, a: ActorDep):
        return envelope(request, library_exports.preview(versions, a, pid, body.model_dump(exclude_none=True)))

    @app.post(base + "/exports", status_code=202, response_model=PrototypeEnvelope[LibraryExportJob])
    def queue_library_export(pid: str, body: LibraryExportInput, request: Request, a: ActorDep, key: Key):
        options = body.model_dump(exclude_none=True)
        if "modules" not in body.model_fields_set:
            options.pop("modules")
        return envelope(request, library_exports.enqueue(versions, a, pid, options, key))

    @app.get(base + "/exports", response_model=PrototypeEnvelope[LibraryExportHistory])
    def library_export_history(
        pid: str, request: Request, a: ActorDep,
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
        before: Annotated[str | None, Query(max_length=36)] = None,
    ):
        return envelope(request, library_exports.history(versions, a, pid, limit, before))

    @app.delete(base + "/exports/{jid}", response_model=PrototypeEnvelope[LibraryExportRemoval])
    def remove_library_export(pid: str, jid: str, request: Request, a: ActorDep):
        return envelope(request, library_exports.remove(versions, a, pid, jid))

    @app.get(base + "/exports/readonly", response_class=Response)
    def export_version(
        pid: str,
        a: ActorDep,
        commit_id: str | None = None,
        release_id: str | None = None,
        include_source: bool = False,
    ):
        from .export import export_readonly

        raw = export_readonly(reader, a, pid, commit_id, release_id, include_source=include_source)
        return Response(
            raw,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": 'attachment; filename="VKS-library.html"',
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    @app.get("/api/v5/storage/summary")
    @snapshot_read
    def storage_summary(request: Request, a: ActorDep):
        preference = request.headers.get("prefer")
        if preference in ("observed-storage", "refresh-storage"):
            return envelope(request, storage.observed_summary(a, refresh=preference == "refresh-storage"))
        return envelope(request, storage.summary(a))

    @app.get(base + "/storage/summary")
    @snapshot_read
    def version_storage_summary(
        pid: str,
        request: Request,
        a: ActorDep,
        commit_id: str | None = None,
        release_id: str | None = None,
    ):
        return envelope(request, storage.version_summary(a, pid, commit_id=commit_id, release_id=release_id))

    @app.post("/api/v5/storage/gc-plans")
    def create_gc_plan(request: Request, a: ActorDep):
        return envelope(request, storage.prepare_gc(a))

    @app.post("/api/v5/storage/gc-plans/{plan_id}/apply")
    def apply_gc_plan(plan_id: str, body: RestoreConfirmation, request: Request, a: ActorDep):
        return envelope(request, storage.quarantine(a, plan_id, body.fingerprint))

    @app.post("/api/v5/storage/gc/sweep")
    def sweep_gc(request: Request, a: ActorDep):
        return envelope(request, storage.sweep(a))

    @app.post(base + "/retention-plans")
    def prepare_retention(pid: str, body: RetentionInput, request: Request, a: ActorDep):
        return envelope(request, storage.prepare_retention(a, pid, body.commit_ids))

    @app.post(base + "/retention-plans/{plan_id}/apply")
    def apply_retention(pid: str, plan_id: str, body: RestoreConfirmation, request: Request, a: ActorDep):
        return envelope(request, storage.apply_retention(a, pid, plan_id, body.fingerprint))

    @app.get("/api/v5/backups")
    @snapshot_read
    def backups(request: Request, a: ActorDep):
        if request.headers.get("prefer") == "include-schedule":
            from ..reading import ReadingService

            with ReadingService(service).db() as session:
                return envelope(request, {"items": newest_records(service, a, session=session),
                                          "schedule": schedule.read(service, a, session=session)})
        return envelope(request, {"items": newest_records(service, a)})

    @app.post("/api/v5/backups", status_code=202)
    def start_backup(body: BackupInput, request: Request, a: ActorDep, key: Key):
        _owner(service, a)
        with service.db() as s:
            service.require(s, a, body.project_id, "project:manage")
            result = service.idem(
                s,
                a,
                body.project_id,
                "instance.backup",
                key,
                body.model_dump(),
                lambda: service.job_dto(service._new_job(s, a, body.project_id, "instance_backup", {})),
            )
        return envelope(request, result)

    @app.get("/api/v5/backups/schedule")
    def backup_schedule(request: Request, a: ActorDep):
        return envelope(request, schedule.read(service, a))

    @app.put("/api/v5/backups/schedule")
    def configure_backup_schedule(body: ScheduleInput, request: Request, a: ActorDep):
        return envelope(request, schedule.configure(service, a, body.project_id, body.enabled, body.interval_hours))

    @app.post("/api/v5/backups/{backup_id}/restore-plans")
    def plan_backup_restore(backup_id: str, request: Request, a: ActorDep):
        _owner(service, a)
        with service.db() as s:
            record = s.get(BackupRecord, backup_id)
            if not record or record.instance_id != service.owner_id:
                raise DomainError("VKS_NOT_FOUND", "未找到可用备份", 404)
            return envelope(
                request,
                {
                    "snapshot_id": record.snapshot_id,
                    "manifest_sha256": record.manifest_sha256,
                    "database_kind": record.database_kind,
                    "requires_empty_target": True,
                    "minimum_logical_bytes": record.raw_bytes,
                },
            )
