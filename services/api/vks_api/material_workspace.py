"""Bounded projections and durable preflight records for the Studio library."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from os import environ
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import JSON, ForeignKey, Index, String, and_, func, or_, select
from sqlalchemy.orm import Mapped, aliased, mapped_column

from .models import Analysis, Artifact, Base, Entity, Identified, Job, Revision, Selection, now
from .prototype_read import missing
from .reading import ReadingService

CurrentStatus = Literal["all", "active", "inactive"]
MaterialKind = Literal["prototype", "documents"]
MaterialCategory = Literal["prototype", "documents", "graph"]
STAGED = "studio_prepared"


class MaterialSummaryRevision(BaseModel):
    package_id: str
    revision_id: str
    name: str
    kind: MaterialKind
    format: str
    created_at: str
    artifact_id: str
    sha256: str
    size_bytes: int
    documents: int
    sections: int
    target_count: int
    warnings: list[str]


class MaterialOrigin(BaseModel):
    kind: Literal["upload", "local_directory", "legacy"]
    label: str


class PackageSync(BaseModel):
    source_id: str | None = None
    paired: bool = False
    paused: bool = False
    pending: int = 0
    applied: str | None = None
    applied_revision: str | None = None
    original_pending: bool = False


class CurrentMaterial(BaseModel):
    id: str
    name: str
    kind: MaterialKind
    active_revision_id: str | None
    last_effective_revision_id: str | None
    can_reactivate: bool
    source: MaterialOrigin
    sync: PackageSync | None = None
    revision: MaterialSummaryRevision


class CurrentMaterials(BaseModel):
    analysis_set_id: str
    selection_version: int
    workspace_generation: int | None
    commit_id: str | None
    primary_package_id: str | None
    editable: bool
    legacy_compatible: bool
    can_import: bool
    can_export: bool
    can_view_history: bool
    packages: list[CurrentMaterial]
    next_cursor: str | None
    pending_count: int


class MaterialPreflightChange(BaseModel):
    kind: Literal["document", "section", "file"]
    name: str
    action: Literal["added", "updated", "removed"]


class MaterialPreflightPreview(BaseModel):
    items: list[MaterialPreflightChange]
    truncated: bool


class MaterialPreparationCost(BaseModel):
    preparation_key: str
    upload_bytes: int
    prepare_bytes: int


class MaterialPreflight(MaterialSummaryRevision):
    selection_version: int
    changes: dict[str, int]
    storage_write: MaterialPreparationCost | None = None
    preview: MaterialPreflightPreview
    item_id: str
    status: Literal["ready", "stale"]
    expires_at: str
    base_selection_version: int
    base_generation: int


class PendingMaterials(BaseModel):
    items: list[MaterialPreflight]
    next_cursor: str | None


class TrashedMaterial(BaseModel):
    id: str
    name: str
    kind: Literal["package"]
    deleted_at: str


class TrashedMaterials(BaseModel):
    items: list[TrashedMaterial]
    next_cursor: str | None


class MaterialEffective(Base):
    __tablename__ = "studio_material_effective"

    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"), primary_key=True)
    package_id: Mapped[str] = mapped_column(ForeignKey("entity.id"), primary_key=True)
    revision_id: Mapped[str] = mapped_column(ForeignKey("entity_revision.id"))


class MaterialPreparation(Identified, Base):
    __tablename__ = "studio_material_preparation"
    __table_args__ = (
        Index("ix_studio_preparation_pending", "project_id", "analysis_set_id", "actor_id", "state", "id"),
        Index("ix_studio_preparation_package", "project_id", "package_id", "state", "created_at", "id"),
        Index("ix_studio_preparation_revision", "revision_id", "state"),
    )

    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"))
    package_id: Mapped[str] = mapped_column(ForeignKey("entity.id"))
    revision_id: Mapped[str] = mapped_column(ForeignKey("entity_revision.id"))
    actor_id: Mapped[str] = mapped_column(String(36))
    base_revision_id: Mapped[str | None] = mapped_column(ForeignKey("entity_revision.id"))
    base_selection_version: Mapped[int]
    base_generation: Mapped[int]
    state: Mapped[str] = mapped_column(String(16), default="pending")
    expires_at: Mapped[str] = mapped_column(String(40))
    input_hash: Mapped[str] = mapped_column(String(64))
    input_json: Mapped[dict] = mapped_column(JSON)
    receipt: Mapped[dict] = mapped_column(JSON)


# SQLite new instances also get this index through create_all.
Index("ix_revision_entity_time", Revision.entity_id, Revision.created_at, Revision.id)


def expires_at():
    try:
        configured_days = int(environ.get("VKS_MATERIAL_PREPARATION_DAYS", "7"))
    except ValueError:
        configured_days = 7
    days = min(90, max(1, configured_days))
    return (datetime.now(UTC) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


def active_preparations(pid, aid, actor_id):
    return select(MaterialPreparation).where(
        MaterialPreparation.project_id == pid,
        MaterialPreparation.analysis_set_id == aid,
        MaterialPreparation.actor_id == actor_id,
        MaterialPreparation.state == "pending",
        MaterialPreparation.expires_at > now(),
    )


@dataclass(frozen=True)
class WorkspaceContext:
    generation: int | None
    commit_id: str | None
    is_current: bool
    has_head: bool


def workspace_context(service, s, analysis):
    from .materials import StudioWorkspace
    from .versioning.models import ProjectCommit, ProjectHead

    workspace = s.get(StudioWorkspace, analysis.project_id)
    head = s.get(ProjectHead, analysis.project_id)
    is_current = bool(analysis.state != "frozen" and workspace and workspace.analysis_set_id == analysis.id)
    if not is_current:
        return WorkspaceContext(None, None, False, head is not None)
    if head is None:
        return WorkspaceContext(0 if service.catalogue_writes else None, None, True, False)
    commit = s.get(ProjectCommit, head.head_commit_id)
    if commit is None or commit.analysis_set_id != analysis.id:
        return WorkspaceContext(None, None, True, True)
    return WorkspaceContext(head.workspace_generation, head.head_commit_id, True, True)


def preparation_dto(record, analysis, generation):
    stale = record.base_selection_version != analysis.selection_version or record.base_generation != generation
    return {
        **record.receipt,
        "item_id": record.id,
        "status": "stale" if stale else "ready",
        "expires_at": record.expires_at,
        "base_selection_version": record.base_selection_version,
        "base_generation": record.base_generation,
    }


class MaterialWorkspace:
    def __init__(self, service):
        self.service = service
        self.reading = ReadingService(service)

    def _analysis(self, s, actor, pid, aid):
        self.service.require(s, actor, pid)
        analysis = s.get(Analysis, aid)
        if not analysis or analysis.project_id != pid:
            raise missing()
        return analysis

    def _complete(self, s, actor, pid):
        return self.service._can(s, actor, pid, "source:read") and self.service._can(s, actor, pid, "trace:read")

    def _package_visible(self, s, actor, pid, rid, complete):
        from .materials import readable

        rev = s.get(Revision, rid) if not complete else None
        return complete or bool(rev and readable(self.service, s, actor, pid, rev))

    def _visible_page(self, s, actor, pid, aid, rows):
        from .documents import DocumentService
        from .materials import ROOT, readable
        from .reading import chunks

        roots = {
            rev.id: rev for rev in self.reading.revision_rows(s, [row.revision_id for row in rows])
            if self.service._visible_revision(s, actor, pid, rev)
        }
        members = self.reading.revision_rows(
            s, [rid for rev in roots.values() for rid in rev.metadata_json[ROOT].get("members", [])],
        )
        mounted = {
            rid for row in rows
            if row.active_revision_id and row.revision_id in roots and row.kind == "documents"
            for rid in roots[row.revision_id].metadata_json[ROOT].get("members", [])
        }
        documents = {
            rev.id: rev.entity_id for rev in members if rev.id in mounted
            and (entity := s.get(Entity, rev.entity_id)) is not None and entity.type == "document"
        }
        selected_ids = {}
        for batch in chunks(set(documents.values())):
            selected_ids.update(s.execute(select(Selection.entity_id, Selection.entity_revision_id).where(
                Selection.analysis_set_id == aid, Selection.entity_id.in_(batch),
            )).all())
        revisions = {rev.id: rev for rev in self.reading.revision_rows(s, selected_ids.values())}
        self.reading.revision_rows(
            s, [rid for rev in revisions.values() for rid in rev.metadata_json.get("section_revision_ids", [])],
        )
        effective = {}
        for eid, rid in selected_ids.items():
            document = revisions.get(rid)
            effective[eid] = self.service._visible_revision(s, actor, pid, document) and all(
                self.service._visible_revision(s, actor, pid, chapter)
                for chapter in DocumentService(self.service)._sections(s, s.get(Entity, eid), document)
            )

        for row in rows:
            rev = roots.get(row.revision_id)
            if not rev or not readable(self.service, s, actor, pid, rev):
                continue
            props = rev.metadata_json[ROOT]
            if row.active_revision_id and props["kind"] == "documents" and any(
                not effective.get(documents.get(rid), True) for rid in props.get("members", [])
            ):
                continue
            yield row

    def _package_query(self, pid, aid):
        from .knowledge import SourceSnapshot
        from .materials import ROOT, MaterialTrash

        # One exact active/effective revision, or a stable label from the first
        # legacy registration. The latter is never used to reactivate a package.
        # Looking up the first entry avoids a scan over an unbounded revision
        # history and keeps unpublished new staged packages out of the library.
        history = aliased(Revision)
        first = (
            select(history.id).where(history.entity_id == Entity.id, history.project_id == pid)
            .order_by(history.created_at, history.id).limit(1)
            .correlate(Entity).scalar_subquery()
        )
        applied = (
            select(MaterialPreparation.revision_id).where(
                MaterialPreparation.project_id == pid, MaterialPreparation.package_id == Entity.id,
                MaterialPreparation.state == "applied",
            )
            .order_by(MaterialPreparation.created_at, MaterialPreparation.id)
            .limit(1).correlate(Entity).scalar_subquery()
        )
        hidden = aliased(MaterialTrash)
        removed = aliased(MaterialTrash)
        metadata = Revision.metadata_json[ROOT]
        selected = func.coalesce(Selection.entity_revision_id, MaterialEffective.revision_id)
        return (
            select(
                Entity.id.label("package_id"), Selection.entity_revision_id.label("active_revision_id"),
                MaterialEffective.revision_id.label("last_effective_revision_id"),
                Revision.id.label("revision_id"), Revision.name, Revision.created_at, Revision.artifact_id,
                metadata["kind"].as_string().label("kind"), metadata["format"].as_string().label("format"),
                metadata["document_count"].as_integer().label("documents"),
                metadata["section_count"].as_integer().label("sections"),
                metadata["prepared_for"].as_string().label("prepared_for"),
                SourceSnapshot.provider.label("source_provider"),
                Artifact.sha256, Artifact.size_bytes, removed.deleted_at,
            )
            .select_from(Entity)
            .outerjoin(Selection, and_(Selection.analysis_set_id == aid, Selection.entity_id == Entity.id))
            .outerjoin(MaterialEffective, and_(MaterialEffective.analysis_set_id == aid, MaterialEffective.package_id == Entity.id))
            .join(
                Revision,
                and_(Revision.id == func.coalesce(selected, applied, first), Revision.entity_id == Entity.id,
                     Revision.project_id == pid),
            )
            .join(Artifact, and_(Artifact.id == Revision.artifact_id, Artifact.project_id == pid))
            .outerjoin(SourceSnapshot, and_(SourceSnapshot.id == Artifact.snapshot_id, SourceSnapshot.project_id == pid))
            .outerjoin(hidden, and_(hidden.project_id == pid, hidden.kind == "purged_package", hidden.target_id == Entity.id))
            .outerjoin(removed, and_(removed.project_id == pid, removed.kind == "package", removed.target_id == Entity.id))
            .where(
                Entity.project_id == pid, Entity.type == "page", Entity.stable_key.startswith("material."),
                hidden.target_id.is_(None), metadata["kind"].as_string().is_not(None),
                (selected.is_not(None)) | (applied.is_not(None))
                | (func.coalesce(metadata[STAGED].as_boolean(), False).is_(False)),
            )
        )

    def _page(self, s, actor, pid, aid, query, limit, cursor):
        complete = self._complete(s, actor, pid)
        if not self.service._can(s, actor, pid, "source:read"):
            query = query.where(Artifact.kind != "source", Artifact.sensitivity != "confidential")
        if not self.service._can(s, actor, pid, "trace:read"):
            query = query.where(Artifact.kind.not_in(("trace", "capture")))
        visible = []
        step = limit + 1
        while True:
            page = s.execute(query.where(Entity.id > cursor).order_by(Entity.id).limit(step)).all()
            visible.extend(page if complete else self._visible_page(s, actor, pid, aid, page))
            if len(visible) > limit:
                return visible[:limit], visible[limit - 1].package_id
            if len(page) < step:
                break
            cursor = page[-1].package_id
            step = max(step, 100)
        return visible, None

    def current(self, actor, pid, aid, limit, cursor, status, q, kind, category=None):
        from .graph_material import GRAPH_MATERIAL, graph_package_ids
        from .materials import ROOT, MaterialService

        with self.reading.db() as s:
            analysis = self._analysis(s, actor, pid, aid)
            context = workspace_context(self.service, s, analysis)
            query = self._package_query(pid, aid).where(
                (Selection.entity_revision_id.is_not(None)) | (Revision.entity_id.not_in(
                    self._trash_ids(pid)
                )),
            )
            if status == "active":
                query = query.where(Selection.entity_revision_id.is_not(None))
            if status == "inactive":
                query = query.where(Selection.entity_revision_id.is_(None))
            if q:
                query = query.where(Revision.name.icontains(q, autoescape=True))
            if kind:
                query = query.where(Revision.metadata_json[ROOT]["kind"].as_string() == kind)
            if category:
                meta = Revision.metadata_json[ROOT]
                if category == "prototype":
                    query = query.where(meta["kind"].as_string() == "prototype")
                else:
                    graph = or_(
                        func.coalesce(meta["purpose"].as_string(), "") == GRAPH_MATERIAL,
                        Entity.id.in_(graph_package_ids(s, pid)),
                    )
                    query = query.where(meta["kind"].as_string() == "documents", graph if category == "graph" else ~graph)
            complete = self._complete(s, actor, pid)
            can_edit = context.is_current and self.service._can(s, actor, pid, "knowledge:edit")
            legacy_compatible = can_edit and context.generation is None and not context.has_head
            editable = can_edit and (context.generation is not None or legacy_compatible)
            can_import = editable and self.service._can(s, actor, pid, "source:import")
            show_sync = can_import and complete and category != "graph"
            if show_sync:
                query = self._with_sync_status(query, actor.id, pid, aid)
            rows, next_cursor = self._page(s, actor, pid, aid, query, limit, cursor)
            primary = MaterialService._primary_selection(s, pid, aid)
            if primary:
                visible = s.execute(self._package_query(pid, aid).where(
                    Entity.id == primary, Selection.entity_revision_id.is_not(None),
                )).first()
                if not visible or not self._package_visible(s, actor, pid, visible.revision_id, self._complete(s, actor, pid)):
                    primary = None
            return {
                "analysis_set_id": aid,
                "selection_version": analysis.selection_version,
                "workspace_generation": context.generation,
                "commit_id": context.commit_id if complete else None,
                "primary_package_id": primary,
                "editable": editable,
                "legacy_compatible": legacy_compatible,
                "can_import": can_import,
                "can_export": self.service._can(s, actor, pid, "knowledge:export"),
                "can_view_history": context.has_head and complete,
                "packages": [self._summary(row, can_import, self._sync_status(row) if show_sync else None) for row in rows],
                "next_cursor": next_cursor,
                "pending_count": self._pending_count(s, actor, pid, aid) if can_import else 0,
            }

    @staticmethod
    def _trash_ids(pid):
        from .materials import MaterialTrash

        return select(MaterialTrash.target_id).where(MaterialTrash.project_id == pid, MaterialTrash.kind == "package")

    @staticmethod
    def _with_sync_status(query, owner, pid, aid):
        from .material_sync import SyncSource
        from .materials import ROOT

        # Join one preferred source to the existing paginated query. Never load baselines,
        # path lists or historical revisions just to show the current transfer status.
        src = aliased(SyncSource)
        latest = select(src.id).where(
            src.owner_id == owner, src.project_id == pid, src.analysis_id == aid, src.package_id == Entity.id,
        ).order_by((src.device != "").desc(), src.created_at.desc(), src.id).limit(1).correlate(Entity).scalar_subquery()
        meta = Revision.metadata_json[ROOT]
        state = SyncSource.state
        return query.outerjoin(SyncSource, SyncSource.id == latest).add_columns(
            meta["purpose"].as_string().label("purpose"),
            meta["single_input_sha256"].as_string().label("single_input"),
            meta["attachment_artifact_ids"].label("attachments"),
            SyncSource.id.label("sync_id"),
            ((SyncSource.device != "") & state["resident"].as_boolean().is_not(True)).label("paired"),
            state["paused"].as_boolean().label("paused"), state["pending"].as_integer().label("pending"),
            state["original_pending"].as_boolean().label("original_pending"),
            state["applied"].as_string().label("applied"), state["applied_revision"].as_string().label("applied_revision"),
        )

    @staticmethod
    def _sync_status(row):
        from .material_sync import syncable

        if not row.active_revision_id or not syncable(dict(
            kind=row.kind, format=row.format, purpose=row.purpose, single_input_sha256=row.single_input,
            document_count=row.documents, attachment_artifact_ids=row.attachments,
        )):
            return None
        return dict(source_id=row.sync_id, paired=bool(row.paired), paused=bool(row.paused),
                    pending=row.pending or 0, applied=row.applied, applied_revision=row.applied_revision,
                    original_pending=bool(row.original_pending))

    @staticmethod
    def _summary(row, can_import, sync=None):
        source = {"kind": "legacy", "label": "既有资料"}
        if row.prepared_for:
            source = {"kind": "upload", "label": "文件导入"}
        elif row.source_provider == "directory":
            source = {"kind": "local_directory", "label": "本机目录"}
        return {
            "id": row.package_id,
            "name": row.name,
            "kind": row.kind,
            "active_revision_id": row.active_revision_id,
            "last_effective_revision_id": row.active_revision_id or row.last_effective_revision_id,
            "can_reactivate": bool(can_import and row.last_effective_revision_id and not row.active_revision_id),
            "source": source,
            "sync": sync,
            "revision": {
                key: getattr(row, key) for key in (
                    "package_id", "revision_id", "name", "kind", "format", "created_at",
                    "artifact_id", "sha256", "size_bytes",
                )
            } | {"warnings": [], "target_count": 0, "documents": row.documents or 0, "sections": row.sections or 0},
        }

    def trash(self, actor, pid, aid, limit, cursor):
        with self.reading.db() as s:
            self._analysis(s, actor, pid, aid)
            rows, next_cursor = self._page(
                s, actor, pid, aid,
                self._package_query(pid, aid).where(Selection.entity_revision_id.is_(None), Entity.id.in_(self._trash_ids(pid))),
                limit, cursor,
            )
            return {
                "items": [
                    {"id": row.package_id, "name": row.name, "kind": "package", "deleted_at": row.deleted_at}
                    for row in rows
                ],
                "next_cursor": next_cursor,
            }

    def preparation_visible(self, s, actor, pid, row, complete=None):
        if row.project_id != pid or row.actor_id != actor.id:
            return False
        if complete is None:
            complete = self._complete(s, actor, pid)
        return (
            self._package_visible(s, actor, pid, row.revision_id, complete)
            and (not row.base_revision_id or self._package_visible(s, actor, pid, row.base_revision_id, complete))
        )

    def _pending_count(self, s, actor, pid, aid):
        query = active_preparations(pid, aid, actor.id)
        complete = self._complete(s, actor, pid)
        if complete:
            return s.scalar(select(func.count()).select_from(query.with_only_columns(MaterialPreparation.id).subquery()))
        return sum(self.preparation_visible(s, actor, pid, row, complete) for row in s.scalars(query))

    def pending(self, actor, pid, aid, limit, cursor):
        with self.reading.db() as s:
            analysis = self._analysis(s, actor, pid, aid)
            self.service.require(s, actor, pid, "source:import")
            generation = workspace_context(self.service, s, analysis).generation
            query = active_preparations(pid, aid, actor.id)
            complete = self._complete(s, actor, pid)
            items = []
            for row in s.scalars(query.where(MaterialPreparation.id > cursor).order_by(MaterialPreparation.id)).yield_per(limit + 1):
                if self.preparation_visible(s, actor, pid, row, complete):
                    items.append(preparation_dto(row, analysis, generation))
                    if len(items) > limit:
                        return {"items": items[:limit], "next_cursor": items[limit - 1]["item_id"]}
            return {"items": items, "next_cursor": None}

    def tasks(self, actor, pid, aid):
        from .materials import MaterialService

        with self.reading.db() as s:
            self._analysis(s, actor, pid, aid)
            composition = MaterialService.composition_digest(s, pid, aid)
            jobs = []
            for job in s.scalars(select(Job).where(
                Job.project_id == pid, Job.created_by == actor.id, Job.kind == "material_migrate",
                Job.input_json["index_only"].as_boolean().is_not(True),
            ).order_by(Job.created_at.desc(), Job.id.desc()).limit(8)):
                jobs.append({
                    **self.reading.job_dto(s, actor, job),
                    "current_scope": job.input_json.get("analysis_set_id") == aid
                    and job.input_json.get("composition") == composition,
                })
            return {"jobs": jobs}
