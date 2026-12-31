"""Project-owned installable materials using the existing immutable revision graph.

A package is a stable page entity; its immutable revision declares exact member
revisions. Selecting that root and its members mounts a version in a draft or
snapshot. No package can supply server-side executable adapters.
"""

from collections import defaultdict
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from io import BytesIO
from pathlib import PurePosixPath
from typing import Annotated, ClassVar, Literal

from fastapi import Depends, Header, Query, Request
from pydantic import Field, field_validator, model_validator
from sqlalchemy import ForeignKey, func, or_, select
from sqlalchemy.orm import Mapped, load_only, mapped_column

from .owner_snapshot import snapshot_read
from .documents import DocumentService, assert_section_locks, match_sections, parse_sections
from .knowledge import AnalysisSource, KnowledgeService, SourceSnapshot
from .material_workspace import (
    STAGED,
    CurrentMaterials,
    CurrentStatus,
    MaterialCategory,
    MaterialEffective,
    MaterialKind,
    MaterialPreparation,
    MaterialWorkspace,
    PendingMaterials,
    TrashedMaterials,
    active_preparations,
    expires_at,
    preparation_dto,
    workspace_context,
)
from .models import (
    Analysis,
    Artifact,
    Base,
    Entity,
    Evidence,
    Idempotency,
    Job,
    Relation,
    Release,
    Revision,
    Selection,
    Upload,
    now,
    uid,
)
from .prototype_contracts import PrototypeEnvelope
from .prototype_edit import Input, Ref, _evidence, _identity, _new_entity, _repoint, _select, version
from .prototype_read import missing
from .service import Actor, DomainError, canonical, sha

ROOT = "material_package"
COMPOSITION = "studio_composition"


class StudioWorkspace(Base):
    __tablename__ = "studio_workspace"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"))
    row_version: Mapped[int] = mapped_column(default=1)
    __mapper_args__: ClassVar[dict] = {"version_id_col": row_version}


class MaterialTrash(Base):
    """Project library removals are independent of immutable source history."""

    __tablename__ = "material_trash"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(primary_key=True)
    target_id: Mapped[str] = mapped_column(primary_key=True)
    deleted_by: Mapped[str]
    deleted_at: Mapped[str] = mapped_column(default=now)


class TrashMaterial(Input):
    analysis_set_id: Ref
    kind: Literal["package", "version"]
    target_id: Ref
    deleted: bool = True


class TrashTarget(Input):
    kind: Literal["package", "version"]
    target_id: Ref


class PurgeMaterials(Input):
    analysis_set_id: Ref
    targets: list[TrashTarget] = Field(min_length=1, max_length=10000)


class OpenWorkspace(Input):
    analysis_set_id: Ref | None = None


class MigrateMaterials(Input):
    analysis_set_id: Ref
    resume_job_id: Ref | None = None


class MaterialSource(Input):
    analysis_set_id: Ref
    kind: Literal["prototype", "documents"]
    name: str = Field(min_length=1, max_length=160)
    package_id: Ref | None = None
    entry: str = Field(default="", max_length=1000)


class PrepareMaterial(MaterialSource):
    artifact_ids: list[Ref] = Field(min_length=1, max_length=100)
    stage: bool = False
    workspace_generation: int | None = Field(default=None, ge=0)


class PendingMaterialAction(Input):
    analysis_set_id: Ref


class ActivateMaterials(Input):
    analysis_set_id: Ref
    revision_ids: list[Ref] = Field(default_factory=list, max_length=100)
    remove_package_ids: list[Ref] = Field(default_factory=list, max_length=10000)
    replace_all: bool = False
    primary_package_id: Ref | None = None
    auto_migrate: bool = True
    prepared: bool = False
    defer_graph_update: bool = Field(default=False, exclude_if=lambda value: not value)
    workspace_generation: int | None = Field(default=None, ge=0)
    prepared_item_ids: list[Ref] = Field(default_factory=list, max_length=100)
    reenable_package_ids: list[Ref] = Field(default_factory=list, max_length=100)
    preparation_keys: list[Annotated[str, Field(min_length=1, max_length=90)]] = Field(
        default_factory=list, max_length=100,
    )

    @model_validator(mode="after")
    def limit_remove_items(self):
        if len(self.remove_package_ids) > 100 and not (self.replace_all and self.workspace_generation is not None):
            raise ValueError("一次停用最多指定 100 个资料包")
        return self


class ExpectedDocumentRevision(Input):
    document_id: Ref
    revision_id: Ref


class SavedViewReference(Input):
    view_id: Ref
    row_version: int = Field(ge=1, strict=True)


class SaveMaterialVersion(Input):
    analysis_set_id: Ref
    name: str = Field(min_length=1, max_length=160)
    expected_selection_version: int | None = Field(default=None, ge=1)
    expected_documents: list[ExpectedDocumentRevision] = Field(default_factory=list, max_length=1000)
    saved_views: list[SavedViewReference] | None = Field(default=None, max_length=50)

    @field_validator("expected_documents")
    @classmethod
    def unique_documents(cls, values):
        if len({item.document_id for item in values}) != len(values):
            raise ValueError("文档预期修订不能重复")
        return values


class RestoreMaterialVersion(Input):
    release_id: Ref
    analysis_set_id: Ref


def roots(s, pid, choices=None, *, package_id=None):
    key = (pid, frozenset(choices.items())) if s.info.get("vks_read_only") and isinstance(choices, dict) and not package_id else None
    cache = s.info.setdefault("vks_material_roots", {})
    if key is not None and key in cache:
        return list(cache[key])
    query = (
        select(Revision)
        .join(Entity, Revision.entity_id == Entity.id)
        .where(Entity.project_id == pid, Entity.type == "page", Entity.stable_key.startswith("material."))
    )
    if package_id is not None:
        query = query.where(Entity.id == package_id)
    if choices is not None:
        # Do not scan every historical package revision on normal reads.
        query = (
            query.join(Selection, Selection.entity_revision_id == Revision.id).where(
                Selection.analysis_set_id == choices
            )
            if isinstance(choices, str)
            else query.where(Revision.id.in_(list(choices.values())))
        )
    result = [r for r in s.scalars(query) if ROOT in r.metadata_json]
    if key is not None:
        cache[key] = tuple(result)
        # Keep the small package roots alive so later descriptor/navigation
        # reads do not decode their large target/member metadata again.
        from .reading import ReadingService

        ReadingService(None).preload(s, result)
        s.info.setdefault("vks_prefetched", {}).update({(Revision, row.id): row for row in result})
    return result


def root(s, pid, rid):
    row = s.get(Revision, rid)
    if not row or row.project_id != pid or ROOT not in row.metadata_json:
        raise missing()
    return row


def readable(service, s, actor, pid, row):
    from .reading import ReadingService, chunks

    members = row.metadata_json[ROOT].get("members", [])
    complete = service._can(s, actor, pid, "source:read") and service._can(s, actor, pid, "trace:read")
    if row.project_id != pid or (not complete and not service._visible_revision(s, actor, pid, row)):
        return False
    retained = s.info.setdefault("material_readable", {})
    cache_key = (actor.id, actor.scopes, pid, row.id)
    if cache_key in retained:
        return retained[cache_key]
    if complete:
        found = set()
        from .reading import lookup_batches

        for batch in lookup_batches(s, members):
            # Fetch by exact primary keys, then reject other-project members.
            # The project predicate otherwise selects a repeated project scan
            # on SQLite for every member batch.
            found.update(
                rid
                for rid, owner in s.execute(select(Revision.id, Revision.project_id).where(Revision.id.in_(batch)))
                if owner == pid
            )
        result = found == set(members)
    elif s.info.get("vks_read_only"):
        revisions = s.info.setdefault("vks_prefetched", {})
        missing = [rid for rid in dict.fromkeys(members) if (Revision, rid) not in revisions]
        reader = ReadingService(service)
        for batch in chunks(missing):
            rows = s.scalars(
                select(Revision)
                .where(Revision.id.in_(batch))
                .options(
                    load_only(
                        Revision.id,
                        Revision.project_id,
                        Revision.entity_id,
                        Revision.artifact_id,
                        Revision.metadata_json,
                        Revision.content_sha256,
                    )
                )
            )
            # These facts also serve complete_selection and later navigation checks.
            reader.preload(s, rows)
        result = all(service._visible_revision(s, actor, pid, revisions.get((Revision, rid))) for rid in members)
    else:
        result = True
        reader = ReadingService(service)
        allowed_artifacts = set()
        for batch in chunks(set(members)):
            owners = list(s.execute(
                select(Revision.id, Revision.artifact_id, Entity.type)
                .join(Entity, Entity.id == Revision.entity_id)
                .where(Revision.id.in_(batch), Revision.project_id == pid, Entity.project_id == pid)
            ))
            if len(owners) != len(batch):
                result = False
                break
            # For project-owned documents and chapters the current artifact
            # accounts for every source/trace restriction. Scenarios and other
            # types still run their own complete revision policy.
            representatives = {
                artifact: rid for rid, artifact, kind in owners
                if kind in {"document", "section"} and artifact not in allowed_artifacts
            }
            required = list(representatives.values()) + [
                rid for rid, _, kind in owners if kind not in {"document", "section"}
            ]
            if any(not service._visible_revision(s, actor, pid, revision)
                   for revision in reader.revision_rows(s, required)):
                result = False
                break
            allowed_artifacts.update(representatives)
    retained[cache_key] = result
    return result


def primary(s, pid, choices):
    from .reading import chunks

    # Resolve the composition in the caller's exact selection, including
    # historical selections. Older imports can have a different stable key.
    eid = s.info.get("vks_catalog_composition") or s.scalar(select(Entity.id).where(
        Entity.project_id == pid, Entity.type == "page", Entity.stable_key == "studio.composition",
    ))
    if eid and (rid := choices.get(eid)):
        selected = s.info.get("vks_primary_composition")
        if selected and selected[:2] == (pid, eid):
            return selected[2].get("primary_package_id")
        composition = s.scalar(select(Revision.metadata_json[COMPOSITION]).where(
            Revision.id == rid, Revision.entity_id == eid, Revision.project_id == pid,
        ))
        if isinstance(composition, dict):
            return composition.get("primary_package_id")

    # Most choices are chapters. Inspect only the tiny composition JSON value,
    # preserving selection order without materializing every revision body.
    for batch in chunks(choices.values()):
        rows = {
            rid: value
            for rid, project, value in s.execute(
                select(Revision.id, Revision.project_id, Revision.metadata_json[COMPOSITION]).where(
                    Revision.id.in_(batch)
                )
            )
            if project == pid
        }
        for rid in batch:
            if isinstance(rows.get(rid), dict):
                return rows[rid].get("primary_package_id")
    return None


def descriptor(s, row):
    meta = row.metadata_json[ROOT]
    art = s.get(Artifact, row.artifact_id)
    return {
        "package_id": row.entity_id,
        "revision_id": row.id,
        "name": row.name,
        "kind": meta["kind"],
        "format": meta["format"],
        "created_at": row.created_at,
        "artifact_id": art.id,
        "sha256": art.sha256,
        "size_bytes": art.size_bytes,
        "documents": meta.get("document_count", 0),
        "sections": meta.get("section_count", 0),
        "target_count": len(meta.get("targets", [])),
        "warnings": meta.get("warnings", []),
    }


def material_document_path(s, pid, revision):
    if path := revision.metadata_json.get("material_path"):
        return path
    # Adopted imports predate material_path. Preserve their exact logical
    # documents, including manual drafts pointing back to their source.
    artifact = s.get(Artifact, revision.metadata_json.get("imported_artifact_id") or revision.artifact_id)
    return artifact.relative_path if artifact and artifact.project_id == pid else None


class MaterialService:
    def __init__(self, service):
        self.service = service
        self.docs = DocumentService(service)

    def _draft(self, s, actor, pid, aid):
        self.service.require(s, actor, pid, "knowledge:edit")
        # Serialize project workspace changes before locking an individual draft.
        # A recycle operation may address another draft while restore switches
        # the current pointer; both must observe the same active-package state.
        s.scalar(select(StudioWorkspace).where(StudioWorkspace.project_id == pid).with_for_update())
        analysis = s.scalar(select(Analysis).where(Analysis.id == aid, Analysis.project_id == pid).with_for_update())
        if not analysis:
            raise missing()
        if analysis.state == "frozen":
            raise DomainError("VKS_STATE_CONFLICT", "此版本已保存，请从版本记录恢复为可编辑工作区", 409)
        return analysis

    def _complete_access(self, s, actor, pid, analysis):
        if self.service._can(s, actor, pid, "source:read") and self.service._can(s, actor, pid, "trace:read"):
            return
        from .reading import ReadingService

        rows = self.service._revisions(s, analysis.id)
        ReadingService(self.service).preload(s, rows)
        if any(not self.service._visible_revision(s, actor, pid, r) for r in rows):
            raise DomainError("VKS_FORBIDDEN", "管理完整资料组合需要读取其中全部资料的权限", 403)

    def _prepare_access(self, s, actor, pid, analysis, form, *, replacing=None):
        self.service.require(s, actor, pid, "source:import")
        self._complete_access(s, actor, pid, analysis)
        if form.package_id:
            if s.get(MaterialTrash, (pid, "purged_package", form.package_id)):
                raise DomainError("VKS_STATE_CONFLICT", "该资料包已从回收站删除，请重新导入。", 409)
            if s.get(MaterialTrash, (pid, "package", form.package_id)):
                raise DomainError("VKS_STATE_CONFLICT", "请先从回收站恢复资料包，再更新。", 409)
            if getattr(form, "stage", False):
                selected = s.get(Selection, (analysis.id, form.package_id))
                previous = s.get(MaterialEffective, (analysis.id, form.package_id))
                if selected or previous:
                    rid = selected.entity_revision_id if selected else previous.revision_id
                    candidates = [root(s, pid, rid)]
                elif replacing and replacing.package_id == form.package_id:
                    candidates = [root(s, pid, replacing.revision_id)]
                else:
                    registered = self._first_registered_revision(s, pid, form.package_id)
                    candidates = [registered] if registered else []
            else:
                candidates = [row for row in roots(s, pid, package_id=form.package_id) if self._registered(s, row)]
            if not candidates or any(not readable(self.service, s, actor, pid, r) for r in candidates):
                raise missing()
            if any(r.metadata_json[ROOT]["kind"] != form.kind for r in candidates):
                raise DomainError("VKS_INVALID_INPUT", "更新资料包不能改变原型/文档类型", 422)

    @staticmethod
    def _registered(s, row):
        if not row.metadata_json[ROOT].get(STAGED):
            return True
        return s.scalar(
            select(MaterialPreparation.id).where(
                MaterialPreparation.revision_id == row.id, MaterialPreparation.state == "applied",
            ).limit(1)
        ) is not None

    @staticmethod
    def _first_package_revision(s, pid, package_id):
        row = s.scalar(select(Revision).where(Revision.project_id == pid, Revision.entity_id == package_id)
                       .order_by(Revision.created_at, Revision.id).limit(1))
        return row if row is not None and ROOT in row.metadata_json else None

    def _first_registered_revision(self, s, pid, package_id):
        applied = s.scalar(
            select(MaterialPreparation.revision_id)
            .where(
                MaterialPreparation.project_id == pid, MaterialPreparation.package_id == package_id,
                MaterialPreparation.state == "applied",
            ).order_by(MaterialPreparation.created_at, MaterialPreparation.id).limit(1)
        )
        if applied:
            return root(s, pid, applied)
        first = self._first_package_revision(s, pid, package_id)
        return first if first and not first.metadata_json[ROOT].get(STAGED) else None

    def _revision(self, s, pid, kind, key, art, name, content, meta, locator=None):
        entity = _identity(s, pid, kind, key) or _new_entity(s, pid, kind, key)
        return self.docs._revision(
            s, entity, art, name, content, locator or {"kind": "file", "relative_path": art.relative_path}, meta
        )

    def _artifact(self, s, pid, snapshot, path, raw, kind="fixture", metadata=None, media_type=None, *, prepared=None, recipe=None):
        digest = prepared.hash if prepared is not None else sha(raw)
        old = s.scalar(
            select(Artifact).where(
                Artifact.project_id == pid, Artifact.snapshot_id == snapshot, Artifact.relative_path == path
            )
        )
        if old:
            if old.sha256 != digest:
                raise DomainError("VKS_INTEGRITY_ERROR", "不可变制品路径发生冲突", 409)
            if not self.service.objects.exists(old.object_key, session=s):
                if recipe is not None:
                    if recipe != old.object_key:
                        raise DomainError("VKS_INTEGRITY_ERROR", "原型对象不匹配", 409)
                elif prepared is not None:
                    self.service.objects.install(s, prepared)
                else:
                    self.service._put_object(raw)
            return old
        art = Artifact(
            id=uid(),
            project_id=pid,
            snapshot_id=snapshot,
            relative_path=path,
            sha256=digest,
            size_bytes=len(raw),
            kind=kind,
            media_type=media_type or ("text/markdown" if kind == "markdown" else "text/html"),
            sensitivity="internal",
            object_key=(
                recipe or (self.service.objects.install(s, prepared).hash
                           if prepared is not None else self.service._put_object(raw))
            ),
            metadata_json=metadata or {},
        )
        s.add(art)
        s.flush()
        return art

    def _composition(self, s, analysis, primary_id):
        rows = roots(s, analysis.project_id, analysis.id)
        if rows:
            art = s.get(Artifact, rows[0].artifact_id)
        else:
            current = next((r for r in self.service._revisions(s, analysis.id) if COMPOSITION in r.metadata_json), None)
            if not current:
                return
            art = s.get(Artifact, current.artifact_id)
        rev = self._revision(
            s,
            analysis.project_id,
            "page",
            "studio.composition",
            art,
            "资料启用组合",
            "",
            {COMPOSITION: {"primary_package_id": primary_id}},
        )
        _select(s, analysis, rev)

    def _adopt(self, s, actor, pid, analysis):
        """Adopt a legacy workspace without changing its knowledge identities or bytes."""
        if roots(s, pid, analysis.id) or any(
            COMPOSITION in r.metadata_json for r in self.service._revisions(s, analysis.id)
        ):
            return
        from .interactive import InteractiveKnowledgeService

        shared = InteractiveKnowledgeService(self.service)
        choices = {r.entity_id: r.id for r in self.service._revisions(s, analysis.id)}
        legacy = shared._packages(s, actor, pid, choices)
        rows = self.service._revisions(s, analysis.id)
        adopted_documents = set()
        first = None
        for package in legacy:
            art = s.get(Artifact, package["id"])
            kind = "prototype" if package["kind"] == "prototype" else "documents"
            members = []
            for row in rows:
                origin = s.get(Artifact, row.artifact_id) if row.artifact_id else None
                if origin and origin.snapshot_id == art.snapshot_id:
                    members.append(row.id)
                    if s.get(Entity, row.entity_id).type == "document":
                        adopted_documents.add(row.id)
            rev = self._revision(
                s,
                pid,
                "page",
                "material." + art.id,
                art,
                package["name"],
                "",
                {
                    ROOT: {
                        "kind": kind,
                        "format": "charge-prototype" if kind == "prototype" else "charge-handbook",
                        "members": members,
                        "targets": [],
                        "legacy": True,
                        "document_count": sum(
                            s.get(Entity, s.get(Revision, r).entity_id).type == "document" for r in members
                        ),
                        "section_count": sum(
                            s.get(Entity, s.get(Revision, r).entity_id).type == "section" for r in members
                        ),
                    }
                },
            )
            _select(s, analysis, rev)
            if kind == "prototype":
                first = first or rev.entity_id
        remaining = [r for r in rows if s.get(Entity, r.entity_id).type == "document" and r.id not in adopted_documents]
        if remaining:
            art = s.get(Artifact, remaining[0].artifact_id)
            members = [r.id for r in remaining]
            for doc in remaining:
                members.extend(c.id for c in self.docs._sections(s, s.get(Entity, doc.entity_id), doc))
            rev = self._revision(
                s,
                pid,
                "page",
                "material.legacy-docs." + analysis.id,
                art,
                "既有项目文档",
                "",
                {
                    ROOT: {
                        "kind": "documents",
                        "format": "markdown",
                        "members": members,
                        "targets": [],
                        "document_count": len(remaining),
                        "section_count": len(members) - len(remaining),
                    }
                },
            )
            _select(s, analysis, rev)
        if legacy or remaining:
            self._composition(s, analysis, first)
            analysis.selection_version += 1

    def open(self, actor, pid, aid=None):
        # Already mounted, unchanged workspaces require no write lock. The
        # speculative snapshot must never drive adoption or a pointer change.
        from .reading import ReadingService

        # Project-only links resolve the mounted draft in the same query.
        # Reassigning that identical pointer dirties the ORM row and triggers
        # a full version capture even though nothing was edited.
        if self.service.engine.dialect.name == "sqlite":
            self.service._check_data_volume()
            with ReadingService(self.service).db() as s:
                current = self._open(s, actor, pid, aid, probe=True)
            if current is not None:
                self.service._check_data_volume()
                return current
        with self.service.db() as s:
            return self._open(s, actor, pid, aid)

    def _open(self, s, actor, pid, aid, *, probe=False):
        # Check all requested capabilities against the same live grant
        # set. Never retain it past this open call or pass it to a writer.
        _, scopes = self.service.require(s, actor, pid, include_scopes=True)
        # A mounted package already proves this is not a legacy workspace.
        # Use the same root predicate as roots(), without decoding every
        # member ID merely to decide whether adoption is necessary.
        from sqlalchemy import literal

        mounted = literal(False)
        if s.bind.dialect.name == "sqlite":
            mounted = select(Revision.id).join(Entity, Revision.entity_id == Entity.id).join(
                Selection, Selection.entity_revision_id == Revision.id
            ).where(
                Selection.analysis_set_id == Analysis.id, Entity.project_id == pid,
                Entity.type == "page", Entity.stable_key.startswith("material."),
                func.json_type(Revision.metadata_json, f"$.{ROOT}").is_not(None),
            ).correlate(Analysis).exists()
        current = s.execute(
            select(StudioWorkspace, Analysis, mounted).select_from(StudioWorkspace)
            .outerjoin(Analysis, Analysis.id == (aid or StudioWorkspace.analysis_set_id))
            .where(StudioWorkspace.project_id == pid)
        ).first()
        state, analysis, installed = current or (None, s.get(Analysis, aid) if aid else None, False)
        if probe and (not state or not installed or not analysis or not scopes
                      or not {"source:read", "trace:read"} <= scopes
                      or state.analysis_set_id != analysis.id):
            return None
        if aid and (not analysis or analysis.project_id != pid):
            raise missing()
        if analysis and analysis.project_id != pid:
            raise missing()
        if not analysis:
            analysis = s.scalar(
                select(Analysis)
                .where(Analysis.project_id == pid, Analysis.state != "frozen")
                .order_by(Analysis.created_at.desc())
            )
        if not analysis:
            self.service.require(s, actor, pid, "knowledge:edit")
            analysis = Analysis(
                id=uid(), project_id=pid, key="studio-" + uid(), name="项目工作区", created_by=actor.id
            )
            s.add(analysis)
            s.flush()
        editable = analysis.state != "frozen" and (
            "knowledge:edit" in scopes if scopes is not None else self.service._can(s, actor, pid, "knowledge:edit")
        )
        if editable and not probe:
            if scopes is None or not {"source:read", "trace:read"} <= scopes:
                self._complete_access(s, actor, pid, analysis)
            if not installed:
                self._adopt(s, actor, pid, analysis)
            if not state:
                state = StudioWorkspace(project_id=pid, analysis_set_id=analysis.id)
                s.add(state)
            elif not aid and state.analysis_set_id != analysis.id:
                state.analysis_set_id = analysis.id
        return {
            "analysis_set_id": analysis.id,
            "selection_version": analysis.selection_version,
            "editable": editable,
        }

    @staticmethod
    def _version_query(pid, complete):
        from .portable_embed_scope import normal_release
        from .versioning.models import GRAPH_SOURCE_RELEASE_PREFIX

        return (
            select(Release)
            .options(
                load_only(
                    Release.id,
                    Release.project_id,
                    Release.analysis_set_id,
                    Release.change_note,
                    Release.release_no,
                    Release.created_at,
                    Release.storage_format,
                )
            )
            .where(
                Release.project_id == pid,
                or_(normal_release(), Release.storage_format == "state_root") if complete else normal_release(),
                ~Release.release_no.startswith(GRAPH_SOURCE_RELEASE_PREFIX),
            )
            .order_by(Release.created_at.desc())
        )

    def latest_visible_version(self, s, actor, pid):
        """Only for full readers. Restricted history needs per-snapshot authorization."""
        self.service.require(s, actor, pid)
        if not all(self.service._can(s, actor, pid, scope) for scope in ("source:read", "trace:read")):
            return None
        hidden = select(MaterialTrash.target_id).where(
            MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
        )
        return s.scalar(self._version_query(pid, True).with_only_columns(Release.id)
                        .where(~Release.id.in_(hidden)).limit(1))

    def _versions(self, s, actor, pid, trash):
        versions, removed = [], []
        complete = self.service._can(s, actor, pid, "source:read") and self.service._can(s, actor, pid, "trace:read")
        query = self._version_query(pid, complete)
        if complete and s.bind.dialect.name == "sqlite":
            releases = s.execute(query.with_only_columns(
                Release.id, Release.change_note, Release.release_no, Release.created_at,
                Release.analysis_set_id, Release.storage_format,
            ))
        else:
            releases = s.scalars(query)
        for release in releases:
            if ("purged_version", release.id) in trash:
                continue
            # This is a metadata directory, not snapshot restoration. A caller
            # allowed every source/evidence class can see its project version
            # names without decoding and validating every full manifest. Exact
            # integrity validation remains mandatory on restore/export. Limited
            # callers still authorize each exact snapshot before its name/count.
            if not complete:
                try:
                    self.service._saved_snapshot(s, actor, release)
                except DomainError:
                    continue
            row = {
                "id": release.id,
                "name": release.change_note,
                "version": release.release_no,
                "created_at": release.created_at,
                "analysis_set_id": release.analysis_set_id,
                "storage_format": release.storage_format,
            }
            if ("version", release.id) in trash:
                removed.append({**row, "kind": "version", "deleted_at": trash[("version", release.id)].deleted_at})
            else:
                versions.append(row)
        return {"versions": versions, "trash": removed}

    def history(self, actor, pid, aid):
        from .reading import ReadingService, prime_read_scope

        with ReadingService(self.service).db() as s:
            prime_read_scope(s, actor, pid, aid)
            self.service.require(s, actor, pid)
            analysis = s.get(Analysis, aid)
            if not analysis or analysis.project_id != pid:
                raise missing()
            trash = {
                (r.kind, r.target_id): r
                for r in s.scalars(select(MaterialTrash).where(MaterialTrash.project_id == pid))
            }
            updates = []
            if self.service._can(s, actor, pid, "source:import"):
                receipts = s.scalars(select(Idempotency).where(
                    Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
                    Idempotency.operation == "material.activate",
                    Idempotency.response_json["analysis_set_id"].as_string() == aid,
                    Idempotency.response_json["storage_write"].as_string().is_not(None),
                ).order_by(Idempotency.created_at.desc()).limit(20))
                updates = [
                    {"created_at": record.created_at, **record.response_json["storage_write"]}
                    for record in receipts
                ]
            return {**self._versions(s, actor, pid, trash), "updates": updates}

    def library(self, actor, pid, aid, include_versions=True):
        from .graph_material import GRAPH_MATERIAL, graph_package_ids
        from .reading import ReadingService

        reading = ReadingService(self.service)
        with reading.db() as s:
            self.service.require(s, actor, pid)
            analysis = s.get(Analysis, aid)
            if not analysis or analysis.project_id != pid:
                raise missing()
            choices, _ = reading.selections(s, analysis, None)
            active = set(choices.values())
            trash = {
                (r.kind, r.target_id): r
                for r in s.scalars(select(MaterialTrash).where(MaterialTrash.project_id == pid))
            }
            library = {}
            legacy_graphs = graph_package_ids(s, pid)
            for rev in roots(s, pid):
                if ("purged_package", rev.entity_id) in trash or not self._registered(s, rev):
                    continue
                if not readable(self.service, s, actor, pid, rev):
                    continue
                row = descriptor(s, rev)
                group = library.setdefault(
                    rev.entity_id,
                    {
                        "id": rev.entity_id,
                        "name": rev.name,
                        "kind": row["kind"],
                        "graph_material": rev.entity_id in legacy_graphs
                        or rev.metadata_json[ROOT].get("purpose") == GRAPH_MATERIAL,
                        "active_revision_id": None,
                        "versions": [],
                    },
                )
                group["versions"].append(row)
                if rev.id in active:
                    group["active_revision_id"] = rev.id
                    group["name"] = rev.name
            for group in library.values():
                group["versions"].sort(key=lambda r: (r["created_at"], r["revision_id"]), reverse=True)
            removed = [
                {
                    "id": p["id"],
                    "name": p["name"],
                    "kind": "package",
                    "deleted_at": trash[("package", p["id"])].deleted_at,
                }
                for p in library.values()
                if ("package", p["id"]) in trash and not p["active_revision_id"]
            ]
            history = self._versions(s, actor, pid, trash) if include_versions else {"versions": [], "trash": []}
            visible_artifacts = {r["artifact_id"] for p in library.values() for r in p["versions"]}
            composition = self.composition_digest(s, pid, aid)
            jobs = [
                {
                    **reading.job_dto(s, actor, j),
                    "current_scope": j.input_json.get("analysis_set_id") == aid
                    and j.input_json.get("composition") == composition,
                }
                for j in s.scalars(
                    select(Job)
                    .where(
                        Job.project_id == pid,
                        Job.kind == "material_migrate",
                        Job.input_json["index_only"].as_boolean().is_not(True),
                    )
                    .order_by(Job.created_at.desc())
                    .limit(8)
                )
                if j.created_by == actor.id
                and all(t.get("package_id") in visible_artifacts for t in j.input_json.get("targets", []))
            ]
            primary_package = library.get(primary(s, pid, choices))
            return {
                "analysis_set_id": aid,
                "selection_version": analysis.selection_version,
                "editable": analysis.state != "frozen" and self.service._can(s, actor, pid, "knowledge:edit"),
                "packages": [
                    p for p in library.values() if ("package", p["id"]) not in trash or p["active_revision_id"]
                ],
                "versions": history["versions"],
                "trash": [*removed, *history["trash"]],
                "primary_package_id": primary_package["id"] if primary_package and primary_package["active_revision_id"] else None,
                "jobs": jobs,
            }

    def trash(self, actor, pid, form, expected, key):
        with self.service.db() as s:
            analysis = self._draft(s, actor, pid, form.analysis_set_id)
            version(analysis.selection_version, expected)
            if form.kind == "package":
                self.service.require(s, actor, pid, "source:import")
                candidates = [row for row in roots(s, pid, package_id=form.target_id) if self._registered(s, row)]
                if not candidates or any(not readable(self.service, s, actor, pid, r) for r in candidates):
                    raise missing()
                current = s.get(StudioWorkspace, pid)
                aids = {analysis.id, current.analysis_set_id} if current else {analysis.id}
                if form.deleted and s.scalar(
                    select(Selection.entity_id)
                    .where(Selection.analysis_set_id.in_(aids), Selection.entity_id == form.target_id)
                    .limit(1)
                ):
                    raise DomainError("VKS_STATE_CONFLICT", "请先停用该资料包，再删除；停用前会保存完整版本。", 409)
            else:
                from .versioning.models import GRAPH_SOURCE_RELEASE_PREFIX

                release = s.get(Release, form.target_id)
                if not release or release.project_id != pid or release.release_no.startswith(GRAPH_SOURCE_RELEASE_PREFIX):
                    raise missing()
                if release.storage_format == "state_root":
                    from .versioning.service import VersionService

                    versioning = VersionService(self.service)
                    versioning._authorize(s, actor, pid, "knowledge:edit")
                    versioning._named(s, pid, form.target_id)
                else:
                    self.service._saved_snapshot(s, actor, release)

            def apply():
                row = s.scalar(
                    select(MaterialTrash)
                    .where(
                        MaterialTrash.project_id == pid,
                        MaterialTrash.kind == form.kind,
                        MaterialTrash.target_id == form.target_id,
                    )
                    .with_for_update()
                )
                if s.get(MaterialTrash, (pid, "purged_" + form.kind, form.target_id)):
                    raise DomainError("VKS_STATE_CONFLICT", "此项已从回收站删除，无法在回收站恢复。", 409)
                if form.deleted and not row:
                    s.add(MaterialTrash(project_id=pid, kind=form.kind, target_id=form.target_id, deleted_by=actor.id))
                elif not form.deleted and row:
                    s.delete(row)
                self.service.audit(
                    s,
                    actor,
                    pid,
                    "material.delete" if form.deleted else "material.undelete",
                    form.target_id,
                    metadata={"kind": form.kind},
                )
                return {"id": form.target_id, "kind": form.kind, "deleted": form.deleted}

            return self.service.idem(
                s, actor, pid, "material.trash", key, {**form.model_dump(), "expected": expected}, apply
            )

    def purge_trash(self, actor, pid, form, expected, key):
        """Dismiss explicit recycle entries; immutable facts and snapshot references remain."""
        with self.service.db() as s:
            analysis = self._draft(s, actor, pid, form.analysis_set_id)

            def apply():
                version(analysis.selection_version, expected)
                targets = sorted({(item.kind, item.target_id) for item in form.targets})
                for kind, target_id in targets:
                    if kind == "package":
                        self.service.require(s, actor, pid, "source:import")
                        candidates = [r for r in roots(s, pid) if r.entity_id == target_id]
                        if not candidates or any(not readable(self.service, s, actor, pid, r) for r in candidates):
                            raise missing()
                        current = s.get(StudioWorkspace, pid)
                        aids = {analysis.id, current.analysis_set_id} if current else {analysis.id}
                        if s.scalar(
                            select(Selection.entity_id)
                            .where(
                                Selection.analysis_set_id.in_(aids),
                                Selection.entity_id == target_id,
                            )
                            .limit(1)
                        ):
                            raise DomainError("VKS_STATE_CONFLICT", "正在使用的资料不能从回收站删除。", 409)
                    else:
                        release = s.get(Release, target_id)
                        if not release or release.project_id != pid:
                            raise missing()
                        self.service._saved_snapshot(s, actor, release)
                    row = s.scalar(
                        select(MaterialTrash)
                        .where(
                            MaterialTrash.project_id == pid,
                            MaterialTrash.kind == kind,
                            MaterialTrash.target_id == target_id,
                        )
                        .with_for_update()
                    )
                    if not row:
                        raise DomainError("VKS_STATE_CONFLICT", "回收站内容已变化，请刷新后重试。", 409)
                    marker = (pid, "purged_" + kind, target_id)
                    if not s.get(MaterialTrash, marker):
                        s.add(MaterialTrash(project_id=pid, kind=marker[1], target_id=target_id, deleted_by=actor.id))
                self.service.audit(s, actor, pid, "material.trash.purge", key, metadata={"count": len(targets)})
                return {"purged": len(targets)}

            return self.service.idem(
                s, actor, pid, "material.trash.purge", key, {**form.model_dump(), "expected": expected}, apply
            )

    def _inventory_base(self, s, pid, analysis, form):
        from .versioning.models import ProjectHead
        from .versioning.prototype_files import MANIFEST_FIELD, manifest_from_record
        from .versioning.state_tree import StateTree

        versioned = form.kind == "prototype" and (
            self.service.catalogue_writes or s.get(ProjectHead, pid) is not None
        )
        previous_inventory = None
        if versioned and form.package_id:
            selected = s.get(Selection, (analysis.id, form.package_id))
            current = s.get(Revision, selected.entity_revision_id) if selected else None
            artifact = s.get(Artifact, current.artifact_id) if current and current.artifact_id else None
            if artifact and (manifest := artifact.metadata_json.get(MANIFEST_FIELD)):
                previous_inventory = manifest_from_record(StateTree(self.service.objects, s), manifest)
        return versioned, previous_inventory

    def _stage_inputs(self, staging, form, files, versioned, previous_inventory):
        from .material_parser import parse
        from .versioning.prototype_files import RENDERERS, prepare_files

        parsed = parse(form.kind, files, form.entry, include_prototype_files=versioned)
        if parsed["format"] == "charge-prototype":
            from .prototype_portal import prepare_portal

            prepare_portal(parsed["original"])
        prepared_files = (
            staging.enter_context(prepare_files(self.service.objects, parsed, previous_inventory))
            if versioned else None
        )
        runtime = self._runtime_bytes(parsed, prepared_files)
        prepared_runtime = (
            staging.enter_context(self.service.objects.prepare(BytesIO(runtime), limit=len(runtime)))
            if versioned and prepared_files[0].get("renderer") not in RENDERERS else None
        )
        return parsed, dict(prepared_files=prepared_files, runtime=runtime, prepared_runtime=prepared_runtime)

    def prepare(self, actor, pid, form, expected, key, *, replace_item_id=None):
        payload = form.model_dump(exclude={"stage", "workspace_generation"})
        if form.stage:
            payload.update(
                stage=True, workspace_generation=form.workspace_generation, recheck_item_id=replace_item_id,
                expected=str(expected).strip('"'),
            )
        operation = "material.prepare"
        with self.service.db() as s:
            self.service.require(s, actor, pid, "source:import")
            analysis = self._draft(s, actor, pid, form.analysis_set_id)
            if form.stage:
                self._complete_access(s, actor, pid, analysis)
                self.service._idempotency_lock(s, actor, pid, operation, key)
                if receipt := self._preparation_receipt(s, actor, pid, operation, key, payload):
                    return receipt
                generation = self._preparation_base(s, analysis, form.workspace_generation)
            else:
                generation = None
            version(analysis.selection_version, expected)
            replacing = self._pending_item(s, actor, pid, analysis.id, replace_item_id) if replace_item_id else None
            self._prepare_access(s, actor, pid, analysis, form, replacing=replacing)
            files = []
            for artifact_id in form.artifact_ids:
                raw, upload = self.service._upload_data(s, actor, pid, artifact_id)
                files.append((upload.filename, raw))
            input_keys = self._source_input_keys(form, files)
            input_hash = sha(canonical({"inputs": self._input_fingerprint(form, files), "name": form.name}))
            cached = self._repeat_preparation(s, actor, pid, analysis, form, generation, input_hash, input_keys) if (
                form.stage and not replace_item_id
            ) else None
            duplicate = cached or self._duplicate_input(s, actor, pid, analysis, form, files)
            if duplicate:
                def reuse():
                    if replacing:
                        replacing.state = "superseded"
                    return duplicate

                return self.service.idem(s, actor, pid, operation, key, payload, reuse)
            if form.stage and not replacing:
                self._check_preparation_capacity(s, actor, pid, analysis)
            base = self._inventory_base(s, pid, analysis, form)
        with ExitStack() as staging:
            parsed, staged = self._stage_inputs(staging, form, files, *base)
            s = staging.enter_context(self.service.db())
            analysis = self._draft(s, actor, pid, form.analysis_set_id)
            version(analysis.selection_version, expected)
            # Parsing is intentionally outside the transaction. Recheck every
            # grant and source closure before committing derived revisions.
            replacing = self._pending_item(s, actor, pid, analysis.id, replace_item_id) if replace_item_id else None
            self._prepare_access(s, actor, pid, analysis, form, replacing=replacing)
            if form.stage:
                self.service._idempotency_lock(s, actor, pid, operation, key)
                if receipt := self._preparation_receipt(s, actor, pid, operation, key, payload):
                    return receipt
                self._preparation_base(s, analysis, generation)

            def prepare_package():
                from .versioning.storage import write_fence

                write_fence(s)
                if form.stage and not replacing:
                    cached = self._repeat_preparation(s, actor, pid, analysis, form, generation, input_hash, input_keys)
                    if cached:
                        return cached
                before = s.info.get("vks_catalogue_added_bytes", 0)
                row = self._prepare(s, actor, pid, analysis, form, parsed, files, **staged)
                if self.service.catalogue_writes and not row.get("unchanged"):
                    row["storage_write"] = {
                        "preparation_key": key,
                        "upload_bytes": self._claim_upload_bytes(s, actor, pid, form.artifact_ids, key),
                        "prepare_bytes": s.info.get("vks_catalogue_added_bytes", 0) - before,
                    }
                if replacing:
                    replacing.state = "superseded"
                if form.stage and not row.get("unchanged"):
                    row = self._record_preparation(s, actor, pid, analysis, generation, form, input_hash, row)
                return row

            return self.service.idem(s, actor, pid, operation, key, payload, prepare_package)

    def _preparation_receipt(self, s, actor, pid, operation, key, payload):
        previous = self._operation_receipt(s, actor, pid, operation, key)
        if previous is None:
            return None
        if previous.payload_hash != sha(canonical(payload)):
            raise DomainError("VKS_IDEMPOTENCY_CONFLICT", "相同幂等键对应不同内容", 409)
        result = previous.response_json
        if item_id := result.get("item_id"):
            item = s.get(MaterialPreparation, item_id)
            if not item or not MaterialWorkspace(self.service).preparation_visible(s, actor, pid, item):
                raise missing()
            if item.state in {"cancelled", "superseded", "reclaimed"} or (
                item.state == "pending" and item.expires_at <= now()
            ):
                raise DomainError("VKS_MATERIAL_PREPARATION_EXPIRED", "此预检已经处理或过期，请重新准备", 409)
        elif not readable(self.service, s, actor, pid, root(s, pid, result["revision_id"])):
            raise missing()
        return result

    @staticmethod
    def _operation_receipt(s, actor, pid, operation, key):
        return s.scalar(select(Idempotency).where(
            Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
            Idempotency.operation == operation, Idempotency.key == key,
        ))

    def _preparation_base(self, s, analysis, expected_generation=None):
        generation = workspace_context(self.service, s, analysis).generation
        if generation is None:
            raise DomainError("VKS_INVALID_SCOPE", "此工作区尚不能使用待应用，请打开当前工作区或使用兼容入口", 409)
        if expected_generation is not None:
            self.service._version(generation, expected_generation)
        return generation

    @staticmethod
    def _pending_item(s, actor, pid, aid, item_id):
        record = s.get(MaterialPreparation, item_id)
        if not record or (record.project_id, record.analysis_set_id, record.actor_id) != (pid, aid, actor.id):
            raise missing()
        if record.state != "pending" or record.expires_at <= now():
            raise DomainError("VKS_MATERIAL_PREPARATION_EXPIRED", "此预检已经处理或过期，请重新准备", 409)
        return record

    def _repeat_preparation(self, s, actor, pid, analysis, form, generation, input_hash, input_keys):
        rows = active_preparations(pid, analysis.id, actor.id)
        if form.package_id:
            rows = rows.where(MaterialPreparation.input_hash == input_hash)
        rows = rows.order_by(MaterialPreparation.created_at.desc(), MaterialPreparation.id.desc())
        workspace = MaterialWorkspace(self.service)
        for record in s.scalars(rows):
            if record.input_json.get("package_id") != form.package_id:
                continue
            if record.input_hash == input_hash:
                if not workspace.preparation_visible(s, actor, pid, record):
                    raise missing()
                return preparation_dto(record, analysis, generation)
            candidate = root(s, pid, record.revision_id)
            if input_keys & self._package_input_keys(s, candidate):
                if not workspace.preparation_visible(s, actor, pid, record):
                    raise missing()
                raise DomainError(
                    "VKS_DUPLICATE_MATERIAL", "同一份资料已在待应用列表，请确认已有预检。", 409,
                )
        return None

    @staticmethod
    def _check_preparation_capacity(s, actor, pid, analysis):
        active = active_preparations(pid, analysis.id, actor.id)
        if s.scalar(select(func.count()).select_from(active.subquery())) >= 100:
            raise DomainError("VKS_STATE_CONFLICT", "待应用资料已达 100 项，请应用或取消部分资料后重试", 409)

    def _record_preparation(self, s, actor, pid, analysis, generation, form, input_hash, response):
        self._check_preparation_capacity(s, actor, pid, analysis)
        candidate = root(s, pid, response["revision_id"])
        base = candidate.metadata_json[ROOT].get("base_revision_id")
        current = s.get(Revision, base) if base else None
        if current is None:
            previous = s.get(MaterialEffective, (analysis.id, candidate.entity_id))
            current = s.get(Revision, previous.revision_id) if previous else None
        record = MaterialPreparation(
            id=uid(), project_id=pid, analysis_set_id=analysis.id, actor_id=actor.id,
            package_id=candidate.entity_id, revision_id=candidate.id, base_revision_id=current.id if current else None,
            base_selection_version=analysis.selection_version, base_generation=generation,
            expires_at=expires_at(), input_hash=input_hash, input_json=form.model_dump(),
            receipt={**response, "preview": self._material_preview(s, analysis, current, candidate)},
        )
        s.add(record)
        s.flush()
        return preparation_dto(record, analysis, generation)

    def _material_preview(self, s, analysis, current, candidate):
        from .reading import chunks

        def members(root):
            if root is None:
                return {}
            props = root.metadata_json[ROOT]
            if props["kind"] == "prototype":
                from .versioning.prototype_files import MANIFEST_FIELD, manifest_from_record
                from .versioning.state_tree import StateTree

                artifact = s.get(Artifact, root.artifact_id)
                manifest = artifact.metadata_json.get(MANIFEST_FIELD)
                if not manifest:
                    entry = props.get("entry") or root.name
                    return {entry: ("file", entry, artifact.sha256)}
                files = manifest_from_record(StateTree(self.service.objects, s), manifest)["files"]
                return {file["path"]: ("file", file["path"], file["sha256"]) for file in files}
            documents = {}
            for batch in chunks(props.get("members", [])):
                for eid, rid, kind in s.execute(
                    select(Revision.entity_id, Revision.id, Entity.type)
                    .join(Entity, Entity.id == Revision.entity_id)
                    .where(Revision.id.in_(batch), Entity.type == "document")
                ):
                    choice = s.get(Selection, (analysis.id, eid)) if root is current else None
                    doc = s.get(Revision, choice.entity_revision_id if choice else rid)
                    documents[eid] = ("document", doc.name, doc.id)
                    for chapter in self.docs._sections(s, s.get(Entity, eid), doc):
                        documents[chapter.entity_id] = ("section", f"{doc.name} / {chapter.name}", chapter.id)
            return documents

        before, after = members(current), members(candidate)
        items = []
        for stable_id in sorted(before.keys() | after.keys()):
            left, right = before.get(stable_id), after.get(stable_id)
            if left != right:
                kind, name, _ = right or left
                items.append({
                    "kind": kind, "name": name,
                    "action": "added" if not left else "removed" if not right else "updated",
                })
        if candidate.metadata_json[ROOT]["kind"] == "prototype" and not items:
            artifact = s.get(Artifact, candidate.artifact_id)
            old_artifact = s.get(Artifact, current.artifact_id) if current else None
            if not old_artifact or old_artifact.sha256 != artifact.sha256:
                items.append({"kind": "file", "name": candidate.name, "action": "updated" if current else "added"})
        items.sort(key=lambda item: (item["kind"], item["name"], item["action"]))
        return {"items": items[:100], "truncated": len(items) > 100}

    def cancel_preparation(self, actor, pid, form, item_id):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "source:import")
            analysis = self._draft(s, actor, pid, form.analysis_set_id)
            row = s.get(MaterialPreparation, item_id)
            if not row or (row.project_id, row.analysis_set_id, row.actor_id) != (pid, analysis.id, actor.id):
                raise missing()
            if row.state == "cancelled":
                return {"item_id": item_id, "status": "cancelled"}
            self._pending_item(s, actor, pid, analysis.id, item_id)
            row.state = "cancelled"
            return {"item_id": item_id, "status": "cancelled"}

    def recheck_preparation(self, actor, pid, form, item_id, expected, key):
        from .reading import ReadingService

        with ReadingService(self.service).db() as s:
            self.service.require(s, actor, pid, "source:import")
            item = s.get(MaterialPreparation, item_id)
            if not item or (item.project_id, item.analysis_set_id, item.actor_id) != (pid, form.analysis_set_id, actor.id):
                raise missing()
            if not MaterialWorkspace(self.service).preparation_visible(s, actor, pid, item):
                raise missing()
            payload = PrepareMaterial.model_validate({
                **item.input_json, "package_id": item.package_id, "workspace_generation": None,
            })
        return self.prepare(actor, pid, payload, expected, key, replace_item_id=item_id)

    def _claim_upload_bytes(self, s, actor, pid, artifact_ids, preparation_key):
        receipts = s.execute(
            select(Upload.id, Idempotency.response_json).join(Idempotency, Idempotency.key == Upload.id)
            .where(
                Upload.project_id == pid, Upload.created_by == actor.id, Upload.artifact_id.in_(artifact_ids),
                Idempotency.project_id == pid, Idempotency.actor_id == actor.id, Idempotency.operation == "upload.complete",
            ).order_by(Upload.id)
        )
        total = 0
        for upload_id, receipt in receipts:
            claim = self.service.idem(
                s, actor, pid, "material.upload.cost", upload_id, {}, lambda: {"preparation_key": preparation_key},
            )
            if claim["preparation_key"] == preparation_key:
                total += receipt.get("new_stored_bytes", 0)
        return total

    @staticmethod
    def _runtime_bytes(parsed, prepared_files):
        if not (parsed["format"] == "static-site" or parsed["format"] == "html-document" and len(parsed["files"]) > 1):
            return parsed["original"]
        from .material_site import site_html

        resources = parsed["files"]
        if prepared_files is None:
            return site_html(parsed["entry"], resources)
        media_types = {row["path"]: row["media_type"] for row in prepared_files[0]["files"]}
        return site_html(parsed["entry"], sorted(resources), media_types=media_types)

    @staticmethod
    def _input_fingerprint(form, files):
        return sha(
            canonical({"kind": form.kind, "entry": form.entry, "files": [(name, sha(raw)) for name, raw in files]})
        )

    @staticmethod
    def _input_keys(kind, entry, fingerprint, single_sha):
        keys = set()
        if fingerprint:
            keys.add((kind, "files", fingerprint))
        if single_sha:
            keys.add((kind, "single", entry or "", single_sha))
        return keys

    def _package_input_keys(self, s, revision):
        from .graph_material import GRAPH_MATERIAL

        meta = revision.metadata_json[ROOT]
        single = meta.get("single_input_sha256")
        if not single and meta.get("legacy") and not meta.get("import_entry"):
            artifact = s.get(Artifact, revision.artifact_id)
            if artifact and artifact.media_type == "text/html":
                single = artifact.sha256
        kind = GRAPH_MATERIAL if meta.get("purpose") == GRAPH_MATERIAL else meta["kind"]
        return self._input_keys(kind, meta.get("import_entry"), meta.get("upload_fingerprint"), single)

    def _source_input_keys(self, form, files, purpose=None):
        single_sha = (
            sha(files[0][1])
            if len(files) == 1 and files[0][0].lower().endswith((".html", ".htm", ".md", ".markdown", ".txt"))
            else None
        )
        return self._input_keys(purpose or form.kind, form.entry, self._input_fingerprint(form, files), single_sha)

    def _duplicate_input(self, s, actor, pid, analysis, form, files, purpose=None):
        keys = self._source_input_keys(form, files, purpose)
        legacy_html_sha = (
            sha(files[0][1]) if len(files) == 1 and not form.entry
            and files[0][0].lower().endswith((".html", ".htm")) else None
        )
        for candidate in roots(s, pid, package_id=form.package_id):
            if s.get(MaterialTrash, (pid, "purged_package", candidate.entity_id)) or not self._registered(s, candidate):
                continue
            meta = candidate.metadata_json[ROOT]
            if meta["kind"] != form.kind or form.package_id and candidate.entity_id != form.package_id:
                continue
            same = bool(keys & self._package_input_keys(s, candidate))
            if not same and legacy_html_sha and (artifact := s.get(Artifact, candidate.artifact_id)):
                same = artifact.sha256 == legacy_html_sha
            if not same or not readable(self.service, s, actor, pid, candidate):
                continue
            choice = s.get(Selection, (analysis.id, candidate.entity_id))
            if not form.package_id:
                if getattr(form, "stage", False) and choice and choice.entity_revision_id == candidate.id:
                    return {**descriptor(s, candidate), "unchanged": True, "selection_version": analysis.selection_version}
                raise DomainError(
                    "VKS_DUPLICATE_MATERIAL",
                    f"相同资料已存在于“{candidate.name}”，请使用已有包或在回收站恢复；更新内容请选择“更新已有资料包”。",
                    409,
                )
            if choice and choice.entity_revision_id == candidate.id and candidate.name == form.name:
                return {**descriptor(s, candidate), "unchanged": True, "selection_version": analysis.selection_version}
        return None

    def _prepare(
        self, s, actor, pid, analysis, form, parsed, files, *, prepared_files=None, runtime=None, prepared_runtime=None,
        purpose=None, original_files=(), sync_paths=None,
    ):
        from .graph_material import GRAPH_MATERIAL_KEY

        # Sync has already compared the actual draft. The original upload can
        # match even when the selected document has since been edited.
        if not sync_paths:
            duplicate = self._duplicate_input(s, actor, pid, analysis, form, files, purpose)
            if duplicate:
                return duplicate
        if form.kind == "documents" and not form.package_id and not purpose:
            self._check_document_overlap(s, actor, pid, analysis.id, parsed)
        package = (
            s.get(Entity, form.package_id) if form.package_id else _new_entity(
                s, pid, "page", GRAPH_MATERIAL_KEY if purpose else "material." + uid(),
            )
        )
        selected = s.get(Selection, (analysis.id, package.id))
        previous = s.get(Revision, selected.entity_revision_id) if selected else None
        active_base = previous.id if previous else None
        if not previous:
            effective = s.get(MaterialEffective, (analysis.id, package.id))
            previous = s.get(Revision, effective.revision_id) if effective else None
        if not previous:
            previous = self._first_registered_revision(s, pid, package.id) or self._first_package_revision(
                s, pid, package.id,
            )
        previous_meta = previous.metadata_json[ROOT] if previous else {}
        if previous_meta.get("purpose") and previous_meta["purpose"] != purpose:
            raise DomainError("VKS_INVALID_INPUT", "请通过图谱补充资料入口更新此资料", 422)
        file_hashes = [(n, sha(b)) for n, b in files]
        snapshot_input = {"files": file_hashes, "entry": parsed["entry"], "format": parsed["format"]}
        # Distinct incremental submissions can yield the same merged Markdown.
        # The immutable snapshot owns both the merged files and the original uploads.
        if original_files:
            snapshot_input["submitted"] = [(n, sha(b)) for n, b in original_files]
        fingerprint = sha(canonical(snapshot_input))
        snapshot = s.scalar(
            select(SourceSnapshot).where(
                SourceSnapshot.project_id == pid,
                SourceSnapshot.source_key == "material." + package.id,
                SourceSnapshot.provider_revision == fingerprint,
            )
        )
        if not snapshot:
            snapshot = SourceSnapshot(
                id=uid(),
                project_id=pid,
                source_key="material." + package.id,
                provider="local",
                provider_revision=fingerprint,
                content_sha256=fingerprint,
                role="prototype" if form.kind == "prototype" else "documentation",
            )
            s.add(snapshot)
            s.flush()
        inputs = [
            self._artifact(s, pid, snapshot.id, "inputs/" + str(i) + "/" + PurePosixPath(n).name, b)
            for i, (n, b) in enumerate(files)
        ]
        current_bytes = {digest for _, digest in file_hashes}
        inputs.extend(
            self._artifact(s, pid, snapshot.id, "submitted/" + str(i) + "/" + PurePosixPath(name).name, raw)
            for i, (name, raw) in enumerate(original_files) if sha(raw) not in current_bytes
        )
        runtime_meta = {"prototype_input_artifact_ids": [a.id for a in inputs]}
        attachments = []
        if form.kind == "documents":
            for path, raw in parsed.get("files", []):
                if PurePosixPath(path).suffix.lower() in {".md", ".markdown", ".txt", ".html", ".htm"}:
                    continue
                attachments.append(
                    self._artifact(
                        s,
                        pid,
                        snapshot.id,
                        "documents/" + path,
                        raw,
                        metadata=dict(runtime_meta),
                        media_type="application/octet-stream",
                    )
                )
            # A whole-package reader (including warning/file names) inherits
            # current restrictions on every retained attachment. The individual
            # attachment still carries the original input provenance above.
            runtime_meta = {"prototype_input_artifact_ids": [a.id for a in [*inputs, *attachments]]}
        recipe = None
        if prepared_files is not None:
            from .versioning.prototype_files import MANIFEST_FIELD, RENDERERS, RUNTIME_FIELD, install_manifest

            runtime_meta[MANIFEST_FIELD] = install_manifest(self.service.objects, s, prepared_files)
            if prepared_files[0].get("renderer") in RENDERERS:
                recipe = runtime_meta[MANIFEST_FIELD]
                runtime_meta[RUNTIME_FIELD] = True
        original = runtime if runtime is not None else self._runtime_bytes(parsed, prepared_files)
        runtime_digest = prepared_runtime.hash if prepared_runtime is not None else sha(original)
        runtime = self._artifact(
            s, pid, snapshot.id, "runtime/" + runtime_digest + ".html", original,
            metadata=runtime_meta, prepared=prepared_runtime, recipe=recipe,
        )
        members, counts = [], {"added": 0, "updated": 0, "reused": 0, "removed": 0}
        from .reading import ReadingService

        previous_rows = ReadingService(self.service).revision_rows(s, previous_meta.get("members", []))
        s.info.setdefault("vks_prefetched", {}).update({(Revision, row.id): row for row in previous_rows})

        old_docs = {}
        for previous_row in previous_rows:
            if s.get(Entity, previous_row.entity_id).type != "document":
                continue
            path = material_document_path(s, pid, previous_row)
            if path in old_docs and old_docs[path].entity_id != previous_row.entity_id:
                raise DomainError("VKS_INTEGRITY_ERROR", "旧资料包存在重复文档路径，无法唯一更新。", 409)
            old_docs[path] = previous_row
        consumed = set()
        prior_reference_documents = {}
        for path, markdown in parsed["documents"]:
            source_body_sha256 = sha(markdown)
            preserved_manual = False
            prior = old_docs.get(parsed.get("sync_moves", {}).get(path, path))
            if not prior and sync_paths is None:
                matches = [
                    r
                    for r in old_docs.values()
                    if (r.content == markdown or r.metadata_json.get("source_body_sha256") == source_body_sha256)
                    and r.entity_id not in consumed
                ]
                prior = matches[0] if len(matches) == 1 else None
            native_source = parsed.get("reference_native_metadata", {}).get(path)
            native_changed = bool(
                prior and native_source
                and prior.metadata_json.get("reference_native_source", {}).get("original_source_sha256")
                != native_source["original_source_sha256"]
            )
            if prior:
                consumed.add(prior.entity_id)
                current_choice = s.get(Selection, (analysis.id, prior.entity_id))
                current = s.get(Revision, current_choice.entity_revision_id) if current_choice else prior
                source_unchanged = not native_changed and (
                    prior.content == markdown or prior.metadata_json.get("source_body_sha256") == source_body_sha256
                )
                # A sync delta explicitly selected this path, including a source
                # version that matches the import before an in-Studio edit.
                if (current and source_unchanged and (sync_paths is None or path not in sync_paths)
                        and (current.id != prior.id or current.content != markdown)):
                    if material_document_path(s, pid, current) == path:
                        members.extend(
                            [
                                current.id,
                                *[c.id for c in self.docs._sections(s, s.get(Entity, current.entity_id), current)],
                            ]
                        )
                        counts["reused"] += 1
                        continue
                    markdown = current.content
                    preserved_manual = True
                prior = current or prior
            if sync_paths is not None and path not in sync_paths and prior:
                members.extend([prior.id, *[c.id for c in self.docs._sections(s, s.get(Entity, prior.entity_id), prior)]])
                counts["reused"] += 1
                continue
            if (
                prior
                and not native_changed
                and prior.content == markdown
                and material_document_path(s, pid, prior) == path
                and (not parsed.get("document_names", {}).get(path) or parsed["document_names"][path] == prior.name)
            ):
                members.extend(
                    [prior.id, *[c.id for c in self.docs._sections(s, s.get(Entity, prior.entity_id), prior)]]
                )
                counts["reused"] += 1
                continue
            art = self._artifact(
                s,
                pid,
                snapshot.id,
                "documents/" + path,
                markdown.encode(),
                "markdown",
                metadata={
                    "prototype_input_artifact_ids": [a.id for a in inputs]
                    + ([prior.artifact_id] if preserved_manual else [])
                },
            )
            doc_entity = (
                s.get(Entity, prior.entity_id)
                if prior
                else _new_entity(s, pid, "document", "material." + package.id + ".document." + uid())
            )
            if prior:
                prior_reference_documents[doc_entity.id] = prior
            sections = parse_sections(markdown, PurePosixPath(path).stem)
            previous_sections = self.docs._sections(s, s.get(Entity, prior.entity_id), prior) if prior else []
            matched, _, _ = match_sections(previous_sections, sections)
            if purpose and previous_sections:
                from .business_graph_supplements import match_gap_sections

                matched = match_gap_sections(previous_sections, sections, matched)
            if prior:
                assert_section_locks(
                    previous_sections, sections, matched, set(prior.metadata_json.get("locked_section_ids", []))
                )
            chapters = []
            for i, section in enumerate(sections):
                old = matched.get(i)
                entity = (
                    s.get(Entity, old.entity_id)
                    if old
                    else _new_entity(s, pid, "section", "material." + package.id + ".section." + uid())
                )
                metadata = {
                    "document_key": doc_entity.stable_key,
                    "heading_path": section["heading_path"],
                    "body_fingerprint": section["body_fingerprint"],
                    "material_package_id": package.id,
                    "manual_lock": bool(prior and entity.id in prior.metadata_json.get("locked_section_ids", [])),
                    **({"material_purpose": purpose} if purpose else {}),
                }
                chapter = self.docs._revision(
                    s,
                    entity,
                    art,
                    section["title"],
                    section["content"],
                    {
                        "kind": "line",
                        "relative_path": art.relative_path,
                        "startLine": section["startLine"],
                        "endLine": section["endLine"],
                    },
                    metadata,
                )
                chapters.append(chapter)
            title = next(
                (section["title"] for section in sections if section["headingEndLine"] > 0),
                sections[0]["title"] if sections else PurePosixPath(path).stem,
            )
            title = parsed.get("document_names", {}).get(path) or title
            native = parsed.get("reference_native_metadata", {}).get(path) if not preserved_manual else None
            native_metadata = {}
            if native:
                heading_keys = [
                    s.get(Entity, chapter.entity_id).stable_key
                    for chapter, section in zip(chapters, sections) if section["headingEndLine"] > 0
                ]
                # Preserve a pre-heading anchor only when its section is known.
                preface = s.get(Entity, chapters[0].entity_id).stable_key if not sections[0]["headingEndLine"] else None
                anchors = {
                    anchor: [
                        key for ordinal in positions
                        if (key := (preface if ordinal is None else heading_keys[ordinal]))
                    ]
                    for anchor, positions in native["anchors"].items()
                } if len(heading_keys) == native["heading_count"] else {key: [] for key in native["anchors"]}
                native_metadata = {"reference_native_source": native, "reference_native_anchors": anchors}
            document = self.docs._revision(
                s,
                doc_entity,
                art,
                title,
                markdown,
                {"kind": "file", "relative_path": art.relative_path},
                {
                    "section_revision_ids": [c.id for c in chapters],
                    "section_count": len(chapters),
                    "material_package_id": package.id,
                    "material_path": path,
                    "source_body_sha256": source_body_sha256,
                    "logical_source_key": "material." + package.id,
                    "locked_section_ids": list(prior.metadata_json.get("locked_section_ids", [])) if prior else [],
                    **({"material_purpose": purpose} if purpose else {}),
                    **native_metadata,
                },
            )
            members.extend([document.id, *[c.id for c in chapters]])
            counts["updated" if prior else "added"] += 1
        counts["removed"] = len([r for r in old_docs.values() if r.entity_id not in consumed])
        if members:
            from .document_references import initialize_imported_documents

            draft_members = [row for rid in members if (row := s.get(Revision, rid)) is not None]
            references = initialize_imported_documents(
                self.service, s, analysis, draft_members, prior_reference_documents, selected=False,
            )
            members = [references.get(rid, rid) for rid in members]
        meta = {
            "kind": form.kind,
            **({"purpose": purpose} if purpose else {}),
            "format": parsed["format"],
            "entry": parsed["entry"],
            "members": members,
            "targets": parsed["targets"],
            "inventory": parsed.get("inventory", {}),
            "warnings": parsed["warnings"],
            "input_fingerprint": fingerprint,
            "upload_fingerprint": self._input_fingerprint(form, files),
            "import_entry": form.entry,
            "single_input_sha256": sha(files[0][1])
            if len(files) == 1 and files[0][0].lower().endswith((".html", ".htm", ".md", ".markdown", ".txt"))
            else None,
            "document_count": len(parsed["documents"]),
            "section_count": len(members) - len(parsed["documents"]),
            "attachment_artifact_ids": [a.id for a in attachments],
            "document_navigation": parsed.get("navigation", {"order": [], "categories": []}),
            **({"document_template": parsed["template"]} if parsed.get("template") else {}),
            "base_revision_id": active_base,
            "changes": counts,
            "prepared_for": analysis.id,
            **({STAGED: True} if getattr(form, "stage", False) else {}),
        }
        rev = self.docs._revision(
            s, package, runtime, form.name, "", {"kind": "file", "relative_path": runtime.relative_path}, {ROOT: meta}
        )
        self.service.audit(s, actor, pid, "material.prepare", rev.id)
        return {**descriptor(s, rev), "changes": counts, "selection_version": analysis.selection_version}

    def _check_document_overlap(self, s, actor, pid, aid, parsed):
        from .reading import chunks

        incoming = {path for path, _ in parsed["documents"]}
        for package in roots(s, pid, aid):
            if package.metadata_json[ROOT]["kind"] != "documents" or not readable(self.service, s, actor, pid, package):
                continue
            paths = set()
            for batch in chunks(package.metadata_json[ROOT]["members"]):
                paths.update(
                    metadata.get("material_path") or path
                    for metadata, path in s.execute(
                        select(Revision.metadata_json, Artifact.relative_path)
                        .join(Entity, Entity.id == Revision.entity_id)
                        .join(Artifact, Artifact.id == Revision.artifact_id)
                        .where(Revision.id.in_(batch), Revision.project_id == pid, Entity.type == "document")
                    )
                )
            overlap = len(paths & incoming)
            if overlap >= 5 and overlap >= 0.7 * min(len(paths), len(incoming)):
                raise DomainError(
                    "VKS_MATERIAL_UPDATE_REQUIRED",
                    f"这份资料与“{package.name}”有 {overlap} 篇相同路径的文档，请更新已有资料包，避免生成两份文档。",
                    409,
                    {"package_id": package.entity_id, "name": package.name},
                )

    def stage_inline_documents(self, s, actor, pid, analysis, name, files, *, package_id=None, original_files=()):
        """Store validated request Markdown using the normal immutable material records."""
        from .graph_material import GRAPH_MATERIAL
        from .material_parser import parse

        form = MaterialSource(analysis_set_id=analysis.id, kind="documents", name=name, package_id=package_id)
        self._prepare_access(s, actor, pid, analysis, form)
        return self._prepare(
            s, actor, pid, analysis, form, parse(form.kind, files), files,
            purpose=GRAPH_MATERIAL, original_files=original_files,
        )

    def checkpoint(
        self, actor, pid, aid, name, key, *, expected_selection_version=None, expected_documents=None, saved_views=None, session=None,
    ):
        # Copy first, so saving a version never freezes the live editable workspace.
        guarded = expected_selection_version is not None or bool(expected_documents) or bool(saved_views)
        with self.service.db() if guarded and session is None else nullcontext(session) as s:
            if s is not None:
                project = self.service.require(s, actor, pid, "knowledge:edit")
                s.refresh(project, with_for_update=True)
            cloned = KnowledgeService(self.service).clone(
                actor, pid, aid, name, "material-copy." + key,
                expected_selection_version=expected_selection_version,
                expected_documents=expected_documents,
                session=s,
            )
            return self.service.save_snapshot(
                actor, pid, {"analysis_set_id": cloned["id"], "change_note": name,
                             **({"saved_views": saved_views} if saved_views else {})}, "material-snapshot." + key,
                session=s,
            )

    def save_workspace_version(self, actor, pid, form, key, *, session=None):
        from .versioning.checkpoint import workspace_session

        values = form.model_dump(mode="json", exclude_none=True)
        aid = values["analysis_set_id"]
        with workspace_session(self.service, actor, pid, values, key, session=session) as s:
            if self.service.catalogue_writes:
                from .versioning.service import VersionService

                self.service.require(s, actor, pid, "knowledge:edit")
                workspace = s.get(StudioWorkspace, pid)
                # A request first completed before upgrade must still replay the same release.
                receipts = set(s.scalars(select(Idempotency.operation).where(
                    Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
                    or_(
                        (Idempotency.operation == "snapshot.save") & (Idempotency.key == "material-snapshot." + key),
                        (Idempotency.operation == "version.workspace.name") & (Idempotency.key == key),
                    ),
                )))
                if "version.workspace.name" in receipts or (
                    workspace and workspace.analysis_set_id == aid and "snapshot.save" not in receipts
                ):
                    saved = VersionService(self.service).save_workspace(actor, pid, values, key, session=s, intermediate=False)
                    # The legacy receipt uses this field as the exact graph scope digest.
                    return {**saved, "id": saved["release_id"], "manifest_sha256": saved["root_hash"]}
            return self.checkpoint(
                actor, pid, aid, values["name"], key,
                expected_selection_version=form.expected_selection_version,
                expected_documents={row.document_id: row.revision_id for row in form.expected_documents},
                saved_views=values.get("saved_views"), session=s,
            )

    def activate(self, actor, pid, form, expected, key):
        if form.workspace_generation is not None or form.prepared_item_ids or form.reenable_package_ids:
            return self._activate_current(actor, pid, form, expected, key)
        # The checkpoint is independently idempotent; a stale apply leaves the old workspace intact.
        from .versioning.models import ProjectHead

        with self.service.db() as s:
            self.service.require(s, actor, pid, "source:import")
            analysis = self._draft(s, actor, pid, form.analysis_set_id)
            self._complete_access(s, actor, pid, analysis)
            existing_result = s.scalar(
                select(Idempotency).where(
                    Idempotency.project_id == pid,
                    Idempotency.actor_id == actor.id,
                    Idempotency.operation == "material.activate",
                    Idempotency.key == key,
                )
            )
            if not existing_result:
                version(analysis.selection_version, expected)
            has_content = (
                not self.service.catalogue_writes and s.get(ProjectHead, pid) is None
                and s.scalar(select(Selection.entity_id).where(Selection.analysis_set_id == analysis.id).limit(1))
                is not None
            )
        checkpoint = None
        if has_content and not existing_result:
            checkpoint = self.checkpoint(actor, pid, form.analysis_set_id, "替换前自动保存", "before." + key)["id"]
        with self.service.db() as s:
            analysis = self._draft(s, actor, pid, form.analysis_set_id)

            def apply():
                if s.get(ProjectHead, pid) is not None:
                    workspace = s.get(StudioWorkspace, pid)
                    if workspace is None or workspace.analysis_set_id != analysis.id:
                        raise DomainError("VKS_INVALID_SCOPE", "请先打开当前工作区再切换资料", 409)
                result = self._activate(s, actor, pid, analysis, form, expected, checkpoint)
                if self.service.catalogue_writes or s.get(ProjectHead, pid) is not None:
                    from .versioning.service import capture_workspace

                    commit = capture_workspace(self.service, s, actor.id, pid, kind="material.activate")
                    result["storage_write"] = {
                        **self._claim_preparation_bytes(s, actor, pid, form, key),
                        "activation_bytes": commit["new_stored_bytes"],
                        "commit_id": commit["commit_id"],
                    }
                return result

            return self.service.idem(
                s,
                actor,
                pid,
                "material.activate",
                key,
                {**form.model_dump(exclude={
                    "preparation_keys", "workspace_generation", "prepared_item_ids", "reenable_package_ids",
                }),
                 **({"preparation_keys": form.preparation_keys} if form.preparation_keys else {}), "expected": expected},
                apply,
            )

    def _activate_current(self, actor, pid, form, expected, key):
        from .versioning.service import capture_workspace

        with self.service.db() as s:
            self.service.require(s, actor, pid, "source:import")
            analysis = self._draft(s, actor, pid, form.analysis_set_id)
            self._complete_access(s, actor, pid, analysis)
            active_read_scopes = {
                scope for scope in ("source:read", "trace:read") if self.service._can(s, actor, pid, scope)
            }
            if form.workspace_generation is None:
                raise DomainError("VKS_INVALID_INPUT", "需要工作区代次才能应用待处理资料", 422)

            def apply():
                self.service._version(analysis.selection_version, expected)
                generation = self._preparation_base(s, analysis, form.workspace_generation)
                if len(set(form.prepared_item_ids)) != len(form.prepared_item_ids):
                    raise DomainError("VKS_INVALID_INPUT", "同一预检不能在同一次应用中重复选择", 422)
                records = [self._pending_item(s, actor, pid, analysis.id, item_id) for item_id in form.prepared_item_ids]
                revisions = list(form.revision_ids)
                keys = list(form.preparation_keys)
                workspace = MaterialWorkspace(self.service)
                for record in records:
                    if not workspace.preparation_visible(s, actor, pid, record):
                        raise missing()
                    if record.base_selection_version != analysis.selection_version or record.base_generation != generation:
                        raise DomainError("VKS_VERSION_CONFLICT", "预检后工作区已变化，请重新核对待应用资料", 412)
                    if record.revision_id not in revisions:
                        revisions.append(record.revision_id)
                    if write := record.receipt.get("storage_write"):
                        keys.append(write["preparation_key"])
                for package_id in form.reenable_package_ids:
                    if s.get(Selection, (analysis.id, package_id)):
                        raise DomainError("VKS_STATE_CONFLICT", "资料包已启用，请刷新当前资料", 409)
                    previous = s.get(MaterialEffective, (analysis.id, package_id))
                    if not previous:
                        raise DomainError("VKS_MATERIAL_EFFECTIVE_UNKNOWN", "缺少上次有效资料记录，请在历史中选择", 409)
                    revisions.append(previous.revision_id)
                if len(revisions) > 100:
                    raise DomainError("VKS_INVALID_INPUT", "单次最多应用 100 项资料", 422)
                request = form.model_copy(update={"revision_ids": revisions, "preparation_keys": sorted(set(keys))})
                result = self._activate(
                    s, actor, pid, analysis, request, expected, None, staged={row.revision_id for row in records},
                )
                for record in records:
                    record.state = "applied"
                if result["no_change"]:
                    commit_id = workspace_context(self.service, s, analysis).commit_id
                    return {
                        **result, "commit_id": commit_id, "workspace_generation": generation,
                        "_required_read_scopes": sorted(active_read_scopes),
                    }
                commit = capture_workspace(
                    self.service, s, actor.id, pid, kind="material.activate", expected=generation,
                )
                return {
                    **result,
                    "_required_read_scopes": sorted(active_read_scopes),
                    "commit_id": commit["commit_id"],
                    "workspace_generation": commit["workspace_generation"],
                    "storage_write": {
                        **self._claim_preparation_bytes(s, actor, pid, request, key),
                        "activation_bytes": commit["new_stored_bytes"],
                        "commit_id": commit["commit_id"],
                    },
                }

            receipt = self.service.idem(
                s, actor, pid, "material.activate.current", key,
                {**form.model_dump(), "expected": str(expected).strip('"')}, apply,
            )
            if not set(receipt.get("_required_read_scopes", ())).issubset(active_read_scopes):
                raise DomainError("VKS_FORBIDDEN", "当前身份无法读取原资料变更回执", 403)
            return {name: value for name, value in receipt.items() if name != "_required_read_scopes"}

    @staticmethod
    def _remember_effective(s, aid, revision):
        row = s.get(MaterialEffective, (aid, revision.entity_id))
        if row:
            row.revision_id = revision.id
        else:
            s.add(MaterialEffective(analysis_set_id=aid, package_id=revision.entity_id, revision_id=revision.id))

    def _claim_preparation_bytes(self, s, actor, pid, form, activation_key):
        if not form.preparation_keys:
            return {}
        records = s.scalars(select(Idempotency).where(
            Idempotency.project_id == pid, Idempotency.actor_id == actor.id, Idempotency.operation == "material.prepare",
            Idempotency.key.in_(form.preparation_keys),
        ).order_by(Idempotency.key))
        totals = {"upload_bytes": 0, "prepare_bytes": 0}
        for record in records:
            data = record.response_json
            if data["revision_id"] not in form.revision_ids or "storage_write" not in data:
                continue
            claim = self.service.idem(
                s, actor, pid, "material.prepare.cost", record.key, {}, lambda: {"activation_key": activation_key},
            )
            if claim["activation_key"] == activation_key:
                for phase in totals:
                    totals[phase] += data["storage_write"][phase]
        return totals

    def _activate(self, s, actor, pid, analysis, form, expected, checkpoint, *, staged=frozenset(),
                  unchanged_pages=frozenset(), maintenance_origin=None):
        version(analysis.selection_version, expected)
        old = {r.entity_id: r for r in roots(s, pid, analysis.id)}
        incoming = [root(s, pid, rid) for rid in form.revision_ids]
        if any(
            s.get(MaterialTrash, (pid, state, r.entity_id)) for r in incoming for state in ("package", "purged_package")
        ):
            raise DomainError("VKS_STATE_CONFLICT", "请先从回收站恢复资料包，再启用。", 409)
        if any(r.id not in staged and not self._registered(s, r) for r in incoming):
            raise missing()
        if len({r.entity_id for r in incoming}) != len(incoming):
            raise DomainError("VKS_INVALID_INPUT", "同一资料包不能同时启用两个版本", 422)
        if form.prepared:
            for rev in incoming:
                meta = rev.metadata_json[ROOT]
                current = old.get(rev.entity_id)
                if meta.get("base_revision_id") != (current.id if current else None):
                    raise DomainError("VKS_VERSION_CONFLICT", "预览之后资料包已变化，请重新解析更新资料", 409)
        for rev in [*incoming, *[old[k] for k in form.remove_package_ids if k in old]]:
            if not readable(self.service, s, actor, pid, rev):
                raise missing()
        if form.replace_all and form.workspace_generation is not None:
            acknowledged = set(form.remove_package_ids)
            planned = old.keys() - {revision.entity_id for revision in incoming}
            if len(acknowledged) != len(form.remove_package_ids) or acknowledged != planned:
                raise DomainError("VKS_VERSION_CONFLICT", "整组替换范围已变化，请重新核对将停用的资料", 412)
        if any(k not in old for k in form.remove_package_ids):
            raise missing()
        desired = {} if form.replace_all else {k: r for k, r in old.items() if k not in form.remove_package_ids}
        desired.update({r.entity_id: r for r in incoming})
        sources = defaultdict(list)
        for eid, revision in desired.items():
            for identity in self._package_input_keys(s, revision):
                sources[identity].append(eid)
        changed_packages = {eid for eid, revision in desired.items() if old.get(eid) != revision}
        if any(len(ids) > 1 and changed_packages.intersection(ids) for ids in sources.values()):
            raise DomainError(
                "VKS_DUPLICATE_MATERIAL", "本次应用会重复启用同一份资料，请保留一个资料包。", 409,
            )
        current_primary = self._primary_selection(s, pid, analysis.id)
        prototypes = sorted(r.entity_id for r in desired.values() if r.metadata_json[ROOT]["kind"] == "prototype")
        chosen = form.primary_package_id or current_primary
        if form.primary_package_id and chosen not in prototypes:
            raise DomainError("VKS_INVALID_INPUT", "当前原型必须属于已启用的原型包", 422)
        chosen = chosen if chosen in prototypes else next(iter(prototypes), None)
        if form.workspace_generation is not None and desired == old and chosen == current_primary:
            return {"analysis_set_id": analysis.id, "selection_version": analysis.selection_version, "no_change": True}

        selected_before = {r.entity_id: r for r in self.service._revisions(s, analysis.id)}
        from .reading import ReadingService

        ReadingService(self.service).preload(s, selected_before.values())
        old_members = {eid: self._members(s, r, selected_before) for eid, r in old.items()}
        desired_members = {
            eid: self._members(s, r, selected_before if eid in old and old[eid].id == r.id else {})
            for eid, r in desired.items()
        }
        owned = {eid for rows in old_members.values() for eid in rows}
        wanted = {eid for rows in desired_members.values() for eid in rows}
        for eid, previous in old.items():
            if eid not in desired:
                effective = previous
                actual = [r.id for r in old_members[eid].values()]
                if set(actual) != set(previous.metadata_json[ROOT]["members"]):
                    meta = deepcopy(previous.metadata_json)
                    meta[ROOT].update(members=actual, captured_edits=True, base_revision_id=previous.id)
                    meta[ROOT].pop(STAGED, None)
                    effective = self.docs._revision(
                        s,
                        s.get(Entity, eid),
                        s.get(Artifact, previous.artifact_id),
                        previous.name,
                        "",
                        previous.locator,
                        meta,
                    )
                self._remember_effective(s, analysis.id, effective)
        for package in incoming:
            self._remember_effective(s, analysis.id, package)
        choices = {c.entity_id: c for c in s.scalars(select(Selection).where(Selection.analysis_set_id == analysis.id))}
        for choice in list(choices.values()):
            if choice.entity_id in old.keys() - desired.keys() or choice.entity_id in owned - wanted:
                s.delete(choice)
                del choices[choice.entity_id]
        updates = {r.entity_id: r for r in desired.values()}
        updates.update({eid: r for members in desired_members.values() for eid, r in members.items()})
        for eid, revision in updates.items():
            if choice := choices.get(eid):
                choice.entity_revision_id = revision.id
            else:
                s.add(Selection(analysis_set_id=analysis.id, entity_id=eid, entity_revision_id=revision.id))
        s.flush()
        active_artifacts = {r.artifact_id for r in desired.values() if r.metadata_json[ROOT]["kind"] == "prototype"}
        for edge in s.scalars(
            select(Relation).where(
                Relation.analysis_set_id == analysis.id, Relation.relation_type == "has_business_point"
            )
        ):
            action = s.get(Revision, edge.from_revision_id)
            if action.metadata_json.get("interactive_anchor", {}).get("package_id") in active_artifacts and not s.get(
                Selection, (analysis.id, action.entity_id)
            ):
                _select(s, analysis, action)
        self._composition(s, analysis, chosen)
        from .document_presentation import DocumentPresentation, PresentationSettings

        if not s.get(DocumentPresentation, analysis.id) and any(
            r.metadata_json[ROOT].get("document_template", {}).get("template_id") == "handbook"
            for r in desired.values()
        ):
            s.add(
                DocumentPresentation(
                    analysis_set_id=analysis.id, settings=PresentationSettings(mode="handbook").model_dump()
                )
            )
        report, targets, issues = self._migrate_graph(
            s, actor, pid, analysis, old, desired, selected_before, unchanged_pages=unchanged_pages,
        )
        sources = list(analysis.sources)
        recorded_sources = {row.get("source_snapshot_id") for row in sources}
        for package in desired.values():
            origin = s.get(Artifact, package.artifact_id)
            snapshot = s.get(SourceSnapshot, origin.snapshot_id)
            if snapshot and snapshot.id not in recorded_sources:
                sources.append(
                    {
                        "source_snapshot_id": snapshot.id,
                        "source_id": snapshot.source_key,
                        "provider": snapshot.provider,
                        "provider_revision": snapshot.provider_revision,
                        "content_sha256": snapshot.content_sha256,
                        "role": snapshot.role,
                        "service_key": snapshot.service_key,
                    }
                )
                recorded_sources.add(snapshot.id)
            if snapshot and not s.get(AnalysisSource, (analysis.id, snapshot.id)):
                s.add(AnalysisSource(analysis_set_id=analysis.id, source_snapshot_id=snapshot.id, role=snapshot.role))
        analysis.sources = sources
        analysis.selection_version += 1
        from .document_references import refresh_index

        refresh_index(self.service, s, analysis)
        from .knowledge_maintenance_events import record_document_change

        changed_documents = [
            row.id for eid, row in updates.items()
            if (previous := selected_before.get(eid)) is None or previous.id != row.id
            if (item := s.get(Entity, eid)) is not None and item.type == "document"
        ]
        package_changes = [
            [key, old[key].id if key in old else None, desired[key].id if key in desired else None]
            for key in sorted(old.keys() | desired.keys()) if old.get(key) != desired.get(key)
        ]
        record_document_change(self.service, s, actor, analysis, revision_ids=changed_documents, kind="source_imported",
                               package_changes=package_changes,
                               origin=maintenance_origin, defer_graph_update=form.defer_graph_update)
        state = s.get(StudioWorkspace, pid)
        if state:
            state.analysis_set_id = analysis.id
            state.row_version += 1
        else:
            s.add(StudioWorkspace(project_id=pid, analysis_set_id=analysis.id))
        job = None
        if form.auto_migrate and (targets or issues or report["reattached"]):
            job = self.service._new_job(
                s,
                actor,
                pid,
                "material_migrate",
                {
                    "analysis_set_id": analysis.id,
                    "targets": targets,
                    "issues": issues,
                    "composition": self.composition_digest(s, pid, analysis.id),
                    "local_plan_complete": True,
                    "reattached": report["reattached"],
                },
            )
        s.flush()
        self.service.audit(
            s, actor, pid, "material.activate", analysis.id, metadata={"checkpoint": checkpoint, **report}
        )
        return {
            "analysis_set_id": analysis.id,
            "selection_version": analysis.selection_version,
            "checkpoint_id": checkpoint,
            "no_change": False,
            "migration": report,
            "job_id": job.id if job else None,
        }

    @staticmethod
    def _primary_selection(s, pid, aid):
        return s.scalar(
            select(Revision.metadata_json[COMPOSITION]["primary_package_id"].as_string())
            .select_from(Entity).join(Selection, Selection.entity_id == Entity.id)
            .join(Revision, Revision.id == Selection.entity_revision_id)
            .where(
                Entity.project_id == pid, Entity.type == "page", Entity.stable_key == "studio.composition",
                Selection.analysis_set_id == aid, Revision.project_id == pid,
            )
        )

    @staticmethod
    def composition_digest(s, pid, aid):
        return sha(canonical(sorted(r.id for r in roots(s, pid, aid))))

    def _members(self, s, package, selected):
        from .reading import ReadingService

        retained = s.info.setdefault("vks_prefetched", {})
        ids = package.metadata_json[ROOT]["members"]
        missing_ids = [rid for rid in ids if (Revision, rid) not in retained]
        retained.update({(Revision, r.id): r for r in ReadingService(self.service).revision_rows(s, missing_ids)})
        result = {}
        doc_keys = {}
        for rid in ids:
            base = s.get(Revision, rid)
            if not base or base.project_id != package.project_id:
                raise DomainError("VKS_INTEGRITY_ERROR", "资料包成员不完整", 409)
            current = selected.get(base.entity_id, base)
            result[current.entity_id] = current
            if s.get(Entity, current.entity_id).type == "document":
                document = s.get(Entity, current.entity_id)
                chapters = self.docs._sections(s, document, current)
                doc_keys[document.stable_key] = {chapter.id for chapter in chapters}
                for chapter in chapters:
                    result[chapter.entity_id] = chapter
        # A manual edit can remove or add sections beyond the imported member list.
        return {
            eid: r
            for eid, r in result.items()
            if not (
                s.get(Entity, eid).type == "section"
                and r.metadata_json.get("document_key") in doc_keys
                and r.id not in doc_keys[r.metadata_json["document_key"]]
            )
        }

    def _migrate_graph(self, s, actor, pid, analysis, before, after, selected_before, *, unchanged_pages=frozenset()):
        selected = {r.entity_id: r for r in self.service._revisions(s, analysis.id)}
        edges = list(s.scalars(select(Relation).where(
            Relation.analysis_set_id == analysis.id, Relation.relation_type != "references",
        )))
        reattachment = CitationReattachment(self, s, actor, analysis, selected, edges)
        report = {"relocated": 0, "reused": 0, "reattached": 0, "reassociate": 0, "unresolved": 0, "removed": 0}
        targets, issues = [], []
        old_by_art = {
            r.artifact_id: (eid, r) for eid, r in before.items() if r.metadata_json[ROOT]["kind"] == "prototype"
        }
        for action in selected_before.values():
            anchor = action.metadata_json.get("interactive_anchor")
            if not anchor:
                continue
            pair = old_by_art.get(anchor["package_id"])
            if not pair:
                continue
            package_id, old_package = pair
            updated = after.get(package_id)
            bindings = [e for e in reattachment.outgoing[action.id] if e.relation_type == "has_business_point"]
            if not updated:
                choice = s.get(Selection, (analysis.id, action.entity_id))
                if choice:
                    s.delete(choice)
                report["removed"] += len(bindings)
                continue
            target = deepcopy(anchor["target"])
            # A byte-equivalent portal page can retain dynamic controls that are
            # absent from the static inventory. Changed pages still require matching.
            same_page = (package_id, None) in unchanged_pages or (
                target.get("frame_path") == ["actualPage"] and (package_id, target["route"]) in unchanged_pages
            )
            if updated.id != old_package.id:
                candidates = updated.metadata_json[ROOT].get("targets", [])
                matching = target if same_page else match_target(target, candidates)
                if not matching:
                    # Keep the historical action but do not expose it under the new package.
                    for binding in bindings:
                        binding.validity_status = "broken"
                    report["unresolved"] += len([b for b in bindings if not b.excluded])
                    issues.extend(
                        {
                            "label": action.name,
                            "message": "新原型中目标缺失或存在多个候选；操作新控件时会重新自动关联",
                            "binding_id": b.id,
                        }
                        for b in bindings
                        if not b.excluded
                    )
                    continue
                target = matching
                art = s.get(Artifact, updated.artifact_id)
                replacement = self.docs._revision(
                    s,
                    s.get(Entity, action.entity_id),
                    art,
                    target["label"],
                    "",
                    action.locator,
                    {
                        **action.metadata_json,
                        "interactive_anchor": {**anchor, "package_id": art.id, "sha256": art.sha256, "target": target},
                    },
                )
                _select(s, analysis, replacement)
                _repoint(
                    [e for e in edges if e.from_revision_id == action.id or e.to_revision_id == action.id],
                    action,
                    replacement,
                    stale=False,
                )
                report["relocated"] += len(bindings)
            for binding in bindings:
                point = s.get(Revision, binding.to_revision_id)
                _select(s, analysis, point)
                if binding.excluded:
                    continue
                if updated.id == old_package.id and reattachment.apply(binding):
                    report["reattached"] += 1
                    continue
                citations = reattachment.citations(point.id)
                affected = binding.validity_status != "valid" or (updated.id != old_package.id and not same_page)
                for citation in citations:
                    prior = s.get(Revision, citation.to_revision_id)
                    current = selected.get(prior.entity_id)
                    if not current or current.id != prior.id:
                        citation.validity_status = "stale" if current else "broken"
                        affected = True
                if affected:
                    binding.validity_status = "stale"
                    report["reassociate"] += 1
                    targets.append(
                        {
                            "package_id": updated.artifact_id,
                            "target": target,
                            "context": {
                                "scope": "module" if target["selector"] == "body" else "control",
                                "page_title": target["label"],
                                "section_title": "",
                                "nearby_labels": [],
                            },
                        }
                    )
                else:
                    report["reused"] += 1
        return report, list({canonical(t): t for t in targets}.values()), issues

    def _saved_restore_release(self, s, actor, pid, release_id):
        from .portable_embed_scope import RELEASE_PREFIX

        release = s.get(Release, release_id)
        if not release or release.project_id != pid or release.release_no.startswith(RELEASE_PREFIX) or any(
            s.get(MaterialTrash, (pid, kind, release_id)) for kind in ("version", "purged_version")
        ):
            raise missing()
        self.service._saved_snapshot(s, actor, release)
        return release

    @staticmethod
    def _require_restorable_packages(s, pid, aid):
        if s.scalar(select(MaterialTrash.target_id).join(
            Selection, Selection.entity_id == MaterialTrash.target_id,
        ).where(
            MaterialTrash.project_id == pid, MaterialTrash.kind == "purged_package", Selection.analysis_set_id == aid,
        ).limit(1)):
            raise DomainError("VKS_DEPENDENCY_CONFLICT", "此版本包含已永久清理的资料包，无法恢复。", 409)

    def restore(self, actor, pid, form, expected, key):
        request = {**form.model_dump(), "expected": expected}
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            recorded = s.scalar(
                select(Idempotency).where(
                    Idempotency.project_id == pid,
                    Idempotency.actor_id == actor.id,
                    Idempotency.operation == "material.restore",
                    Idempotency.key == key,
                )
            )
            if recorded:
                return self.service.idem(s, actor, pid, "material.restore", key, request, lambda: None)
            analysis = self._draft(s, actor, pid, form.analysis_set_id)
            version(analysis.selection_version, expected)
            release = self._saved_restore_release(s, actor, pid, form.release_id)
            aid = release.analysis_set_id
            self._require_restorable_packages(s, pid, aid)
            has_content = s.scalar(
                select(Selection.entity_id).where(Selection.analysis_set_id == analysis.id).limit(1)
            ) is not None
            def restore_pointer():
                if has_content:
                    self.checkpoint(actor, pid, form.analysis_set_id, "回退前自动保存", "restore-before." + key, session=s)
                clone = KnowledgeService(self.service).clone(
                    actor, pid, aid, "从版本恢复的工作区", "material-restore." + key, session=s,
                )
                self._require_restorable_packages(s, pid, clone["id"])
                for package in roots(s, pid, clone["id"]):
                    if removed := s.get(MaterialTrash, (pid, "package", package.entity_id)):
                        s.delete(removed)
                state = s.get(StudioWorkspace, pid)
                if state and state.analysis_set_id != form.analysis_set_id:
                    raise DomainError("VKS_VERSION_CONFLICT", "项目工作区已切换，请刷新后再回退", 409)
                if state:
                    state.analysis_set_id = clone["id"]
                    state.row_version += 1
                else:
                    s.add(StudioWorkspace(project_id=pid, analysis_set_id=clone["id"]))
                self.service.audit(s, actor, pid, "material.restore", form.release_id)
                return {"analysis_set_id": clone["id"], "selection_version": clone["selection_version"]}

            return self.service.idem(s, actor, pid, "material.restore", key, request, restore_pointer)

    def retry_migration(self, actor, pid, aid, expected, key, *, resume_job_id=None):
        with self.service.db() as s:
            analysis = self._draft(s, actor, pid, aid)
            self._complete_access(s, actor, pid, analysis)
            workspace = s.get(StudioWorkspace, pid)
            if workspace and workspace.analysis_set_id != aid:
                raise DomainError("VKS_VERSION_CONFLICT", "项目工作区已切换，请刷新后再检查引用", 409)
            composition = self.composition_digest(s, pid, aid)
            request = {"analysis_set_id": aid, "expected": expected}
            if resume_job_id:
                request["resume_job_id"] = resume_job_id
                previous = s.get(Job, resume_job_id)
                if (
                    not previous or previous.project_id != pid or previous.created_by != actor.id
                    or previous.kind != "material_migrate" or previous.input_json.get("index_only")
                ):
                    raise missing()
                if (
                    previous.input_json.get("analysis_set_id") != aid
                    or previous.input_json.get("composition") != composition
                ):
                    raise DomainError("VKS_VERSION_CONFLICT", "该任务的资料版本已变化，请重新检查当前引用", 409)
                if previous.state not in ("failed", "cancelled"):
                    raise DomainError("VKS_STATE_CONFLICT", "只有已停止或未完成的迁移可以继续", 409)
            active = [
                job
                for job in s.scalars(
                    select(Job).where(
                        Job.project_id == pid,
                        Job.kind == "material_migrate",
                        Job.created_by == actor.id,
                        Job.state.in_(("queued", "running", "retry_wait")),
                        Job.cancel_requested == False,
                    )
                )
                if job.input_json.get("analysis_set_id") == aid and job.input_json.get("composition") == composition
                and not job.input_json.get("index_only")
            ]
            if active:
                job = max(active, key=lambda j: (j.progress, j.state == "running", j.created_at))
                return self.service.idem(
                    s,
                    actor,
                    pid,
                    "material.migrate",
                    key,
                    request,
                    lambda: self.service.job_dto(job),
                )

            def enqueue():
                version(analysis.selection_version, expected)
                if resume_job_id:
                    source = previous.input_json
                    job = self.service._new_job(
                        s, actor, pid, "material_migrate",
                        {
                            "analysis_set_id": aid, "composition": composition,
                            "targets": source["targets"], "issues": source.get("issues", []),
                            "local_plan_complete": source.get("local_plan_complete", False),
                            "reattached": source.get("reattached", 0),
                            "resumed_from_job_id": previous.id,
                        },
                    )
                    job.result_json = deepcopy(previous.result_json)
                    job.result_json["processed"] = len(job.result_json.get("completed", {}))
                    job.progress = previous.progress
                else:
                    job = self.service._new_job(
                        s, actor, pid, "material_migrate",
                        {"analysis_set_id": aid, "composition": composition, "targets": self._stale_targets(s, pid, aid)},
                    )
                return self.service.job_dto(job)

            return self.service.idem(s, actor, pid, "material.migrate", key, request, enqueue)

    @staticmethod
    def _stale_targets(s, pid, aid):
        selected = {
            r.id: r
            for r in s.scalars(
                select(Revision)
                .join(Selection, Selection.entity_revision_id == Revision.id)
                .join(Entity, Entity.id == Revision.entity_id)
                .where(Selection.analysis_set_id == aid, Entity.type == "action")
            )
        }
        package_artifacts = {r.artifact_id for r in roots(s, pid, aid)}
        targets = []
        for edge in s.scalars(
            select(Relation).where(
                Relation.analysis_set_id == aid,
                Relation.relation_type == "has_business_point",
                Relation.excluded == False,
                Relation.validity_status != "valid",
            )
        ):
            action = selected.get(edge.from_revision_id)
            anchor = action.metadata_json.get("interactive_anchor") if action else None
            if anchor and anchor["package_id"] in package_artifacts:
                targets.append(
                    {
                        "package_id": anchor["package_id"],
                        "target": anchor["target"],
                        "context": {
                            "scope": "module" if anchor["target"]["selector"] == "body" else "control",
                            "page_title": action.name,
                            "section_title": "",
                            "nearby_labels": [],
                        },
                    }
                )
        return list({canonical(target): target for target in targets}.values())


class CitationReattachment:
    """Refresh exact citation locations within one workspace transaction."""

    def __init__(self, manager, session, actor, analysis, selected, edges):
        self.manager, self.s, self.actor, self.analysis = manager, session, actor, analysis
        self.selected = selected
        self.selection = {eid: row.id for eid, row in selected.items()}
        self.active_ids = frozenset(self.selection.values())
        self.outgoing, self.incoming = defaultdict(list), defaultdict(list)
        for edge in edges:
            self.outgoing[edge.from_revision_id].append(edge)
            self.incoming[edge.to_revision_id].append(edge)
        self.documents = {
            entity.stable_key: (entity, selected[entity.id])
            for entity in session.scalars(
                select(Entity).where(Entity.project_id == analysis.project_id, Entity.type == "document")
            )
            if entity.id in selected
        }
        self.outlines: dict[tuple[str, str], dict[str, Revision | None]] = {}
        self.equivalent = {}

    def citations(self, point_id):
        return [
            e for e in self.outgoing[point_id]
            if e.relation_type == "supported_by_section" and not e.excluded
        ]

    def _outline(self, document, artifact_id):
        """Bind parent links to a document's exact ordered members, never just a heading name."""
        entity, current = document
        key = (current.id, artifact_id)
        if key in self.outlines:
            return self.outlines[key]
        self.outlines[key] = {}
        pid = self.analysis.project_id
        versions = list(self.s.scalars(select(Revision).where(
            Revision.project_id == pid, Revision.entity_id == entity.id, Revision.artifact_id == artifact_id,
        )))
        fields = ("material_package_id", "material_path", "logical_source_key")
        if not versions or any(
            not self.manager.service._visible_revision(self.s, self.actor, pid, version)
            or any(version.metadata_json.get(field) != current.metadata_json.get(field) for field in fields)
            or version.metadata_json.get("section_revision_ids") != versions[0].metadata_json.get("section_revision_ids")
            for version in versions
        ):
            return {}
        try:
            rows = self.manager.docs._sections(self.s, entity, versions[0])
        except DomainError as error:
            if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                raise
            return {}
        parents, stack = {}, []
        for row in rows:
            path = row.metadata_json.get("heading_path")
            if not isinstance(path, list) or not path or path[-1] != row.name or len(path) > 6:
                return {}
            del stack[len(path) - 1:]
            if [r.name for r in stack] != path[:-1]:
                return {}
            parents[row.id] = stack[-1] if stack else None
            stack.append(row)
        self.outlines[key] = parents
        return parents

    def _same_parents(self, document, old, current):
        previous = self._outline(document, old.artifact_id)
        selected = self._outline(document, current.artifact_id)
        if old.id not in previous or current.id not in selected:
            return False
        before, after = previous[old.id], selected[current.id]
        if not before or not after:
            return before is None and after is None
        # Each parent must itself pass the chapter's full permission, identity,
        # body and enclosing-scope checks. Depth is bounded by Markdown h1-h6.
        replacement = self.replacement(before)
        return replacement is not None and replacement.id == after.id

    def replacement(self, old):
        from .reading import artifact_policy, revision_policy

        if old.id in self.equivalent:
            return self.equivalent[old.id]
        s, pid = self.s, self.analysis.project_id
        current = self.selected.get(old.entity_id)
        meta = old.metadata_json
        document = self.documents.get(meta.get("document_key"))
        result = None
        if (
            current and document
            and old.project_id == current.project_id == pid
            and old.name == current.name and old.content == current.content
            and old.semantic_content_sha256 == current.semantic_content_sha256
            and meta.get("heading_path") == current.metadata_json.get("heading_path")
            and meta.get("document_key") == current.metadata_json.get("document_key")
            and meta.get("material_package_id") == current.metadata_json.get("material_package_id")
            # Relative resources can change independently of the displayed body.
            and (old.id == current.id or not any(mark in old.content for mark in ("](", "][", "<img", "<a ", "]:")))
        ):
            a, b = (s.get(Artifact, row.artifact_id) for row in (old, current))
            identity = lambda source: (source.source_key, source.provider, source.role, source.service_key)
            if a and b and a.project_id == b.project_id == pid and (a.kind, a.sensitivity) == (b.kind, b.sensitivity):
                before, after = artifact_policy(s, a), artifact_policy(s, b)
                source, target = (s.get(SourceSnapshot, art.snapshot_id) for art in (a, b))
                service = self.manager.service
                if (
                    source and target and source.project_id == target.project_id == pid
                    and identity(source) == identity(target)
                    and all(before.get(k) == after.get(k) for k in ("allow_external", "allow_platform_llm"))
                    and revision_policy(s, old) == revision_policy(s, current)
                    and all(service._visible_revision(s, self.actor, pid, row) for row in (old, current, document[1]))
                    and self._same_parents(document, old, current)
                ):
                    result = current
        self.equivalent[old.id] = result
        return result

    def apply(self, binding, *, resume=False):
        s, analysis = self.s, self.analysis
        from .association_roles import resolve_roles

        point = s.get(Revision, binding.to_revision_id)
        if not point or all(rid in self.active_ids for rid in (point.metadata_json.get("citation_revision_ids") or ())):
            return False
        edges = self.outgoing[point.id]
        art = s.get(Artifact, point.artifact_id)
        action = s.get(Revision, binding.from_revision_id)
        if (
            binding.excluded or binding.validity_status != ("stale" if resume else "valid")
            or not art or not action or art.metadata_json.get("original_artifact_id") != action.artifact_id
            or self.incoming[point.id] != [binding]
            or any(edge.relation_type != "supported_by_section" for edge in edges)
        ):
            return False
        try:
            roles = resolve_roles(
                self.manager.service, s, self.actor, analysis.project_id, binding, point, action, self.selection,
                edges=edges, migrating=True,
            )
        except DomainError as error:
            if error.code != "VKS_EVIDENCE_STALE":
                raise
            return False
        citations = roles.body_edges
        if any(edge.to_revision_id != rid for edge, rid in zip(citations, roles.direct, strict=True)):
            return False
        # Only rebind ordinary chapter evidence. Keep independent evidence and
        # causal decisions attached to their existing revisions.
        planned = []
        for edge in citations:
            old = s.get(Revision, edge.to_revision_id)
            current = (old if old.metadata_json.get("origin") == "prototype_inspection"
                       else self.replacement(old))
            if not current or edge.validity_status != ("stale" if resume and current.id != old.id else "valid"):
                return False
            planned.append((edge, current))
        if all(edge.to_revision_id == row.id for edge, row in planned):
            return False
        # resolve_roles checked both the citation evidence and the binding's
        # sole proof, including their content, origin, digest and permissions.
        proof = s.get(Evidence, binding.evidence_ids[0])
        # Non-cited inputs may also have shaped the saved model explanation.
        generation = art.metadata_json.get("interactive_generation", {})
        inputs = generation.get("input_revision_ids")
        if not isinstance(inputs, list) or not inputs or not all(isinstance(rid, str) and rid for rid in inputs):
            return False
        mapped_inputs = {}
        for rid in inputs:
            if rid in roles.supplements:
                continue
            old = s.get(Revision, rid)
            if not old:
                return False
            current = (old if rid in roles.direct and old.metadata_json.get("origin") == "prototype_inspection"
                       else self.replacement(old))
            if not current:
                return False
            mapped_inputs[rid] = current.id
        service = self.manager.service
        pid = analysis.project_id
        if (
            not all(service._visible_revision(s, self.actor, pid, row) for row in (point, action))
            or not all(service._visible_relation(s, self.actor, pid, edge) for edge in [binding, *citations])
        ):
            return False
        ordered = [row.id for _, row in planned]
        metadata = {**point.metadata_json, "citation_revision_ids": ordered}
        origins = point.metadata_json.get("citation_ancestor_ids", list(roles.direct))
        provenance = art.metadata_json.get("input_revision_provenance")
        # A pre-lineage artifact can still use the old exact migration path.
        # Never invent original IDs from whichever input happens to match now.
        if "citation_ancestor_ids" in metadata or (
            generation.get("origin") == "model" and provenance and set(roles.direct) <= mapped_inputs.keys()
        ):
            from .association_recovery import _origin_citations

            if (generation.get("origin") != "model" or not isinstance(provenance, list)
                    or not all(isinstance(row, dict) and isinstance(row.get("revision_id"), str) for row in provenance)
                    or not _origin_citations(self.manager, s, self.actor, pid, point, art, generation, roles.direct)):
                return False
            proofs = {row["revision_id"]: row for row in provenance}
            if len(proofs) != len(provenance):
                return False
            for rid, target in zip(origins, ordered, strict=True):
                row = s.get(Revision, rid)
                if (not row or mapped_inputs.get(rid) != target or proofs[rid].get("entity_id") != row.entity_id
                        or proofs[rid].get("artifact_id") != row.artifact_id
                        or proofs[rid].get("sha256") != row.content_sha256
                        or type(proofs[rid].get("requires_source_read")) is not bool
                        or type(proofs[rid].get("requires_trace_read")) is not bool):
                    return False
            metadata["citation_ancestor_ids"] = list(origins)
        if "citation_groups" in point.metadata_json:
            from .association_recovery import citation_groups

            groups = citation_groups(point, roles.direct)
            if not groups or len(set(ordered)) != len(ordered):
                return False
            # Each old edge above was matched to its unique current chapter.
            # Numbering lives on the point, not in the new document order.
            replacements = dict(zip(roles.direct, ordered, strict=True))
            metadata["citation_groups"] = [[replacements[rid] for rid in group] for group in groups]
        replacement = self.manager.docs._revision(
            s, s.get(Entity, point.entity_id), art, point.name, point.content, point.locator, metadata,
        )
        _select(s, analysis, replacement)
        _repoint([binding, *edges], point, replacement, stale=False)
        binding.evidence_ids = [_evidence(s, analysis, replacement, art)]
        new_proof = s.get(Evidence, binding.evidence_ids[0])
        new_proof.evidence_kind, new_proof.claim = proof.evidence_kind, proof.claim
        binding.validity_status = "valid"
        for edge, row in planned:
            if edge.to_revision_id != row.id:
                edge.to_revision_id = row.id
                edge.evidence_ids = [_evidence(s, analysis, row, s.get(Artifact, row.artifact_id))]
                edge.validity_status = "valid"
        return True


def match_target(old, targets):
    """Conservative unique static match; runtime rechecks actual visibility on navigation."""
    import re

    def identity(selector):
        if selector.startswith("#"):
            return "id", selector[1:]
        found = re.fullmatch(r"\[(id|data-vks-id|data-testid|data-key)=[\"\'](.*)[\"\']\]", selector)
        return found.groups() if found else None

    same_page = [t for t in targets if t["route"] == old["route"] and t["frame_path"] == old["frame_path"]]
    if old["selector"] == "body":
        rows = [t for t in same_page if t["selector"] == "body"]
    elif identity(old["selector"]):
        rows = [t for t in same_page if identity(t["selector"]) == identity(old["selector"])]
    else:
        rows = [t for t in same_page if t["label"] == old["label"] and t["state"] == old["state"]]
    if len(rows) != 1:
        return None
    matched = deepcopy(rows[0])
    if identity(old["selector"]):
        matched["selector"] = old["selector"]
    return {**matched, "open_steps": old.get("open_steps", [])}


def migrate_job(service, jid):
    from .interactive_ai import AssistanceInput, InteractiveAssistant
    from .jobs import current_actor
    from .reading import ReadingService

    assistant, manager = InteractiveAssistant(service), MaterialService(service)
    with service.db() as s:
        job = s.get(Job, jid)
        payload, pid = dict(job.input_json), job.project_id
        attempt = job.attempt
        completed = dict(job.result_json.get("completed", {}))
    targets = payload["targets"]
    aid = payload["analysis_set_id"]

    def fence(s, *, write=False, index=False):
        active = s.get(Job, jid, populate_existing=True)
        if not active:
            raise missing()
        if write:
            # Match activation's workspace → draft lock order before taking
            # the job lock. Scope cannot switch while citation writes commit.
            actor = current_actor(service, active.created_by, pid, s, job=active)
            analysis = manager._draft(s, actor, pid, aid)
            s.refresh(active, with_for_update=True)
        if (
            active.attempt != attempt or active.state != "running"
            or active.cancel_requested or not active.lease_until or active.lease_until <= now()
        ):
            raise DomainError("VKS_CANCELLED", "迁移任务已停止或执行资格已失效", 409)
        if not write:
            actor = current_actor(service, active.created_by, pid, s, job=active)
            service.require(s, actor, pid, "knowledge:edit")
            analysis = s.get(Analysis, aid)
        workspace = s.get(StudioWorkspace, pid)
        if (
            not analysis or analysis.state == "frozen"
            or (workspace and workspace.analysis_set_id != aid)
            or (index and payload.get("index_selection_version") not in (None, analysis.selection_version))
            or manager.composition_digest(s, pid, aid) != payload["composition"]
        ):
            raise DomainError("VKS_VERSION_CONFLICT", "资料组合已变化，停止旧版本迁移", 409)
        return active, actor, analysis

    def validate_index_scope():
        with ReadingService(service).db() as s:
            fence(s, index=True)

    if payload.get("index_only") and assistant.rag.store.settings(
        pid
    ).enabled:
        validate_index_scope()
        with service.db() as s:
            job = s.get(Job, jid)
            actor = current_actor(service, job.created_by, pid, s, job=job)
            job.stage = "DOCUMENT_INDEX"
        form = (
            AssistanceInput(
                analysis_set_id=payload["analysis_set_id"],
                package_id=payload["index_package_id"],
                target={
                    "route": "/",
                    "frame_path": [],
                    "selector": "body",
                    "label": "项目资料",
                    "state": "",
                    "open_steps": [],
                },
                context={"scope": "module"},
            )
            if payload.get("index_package_id")
            else None
        )
        assistant.rag.build_documents(
            actor,
            pid,
            analysis_set_id=payload["analysis_set_id"],
            form=form,
            validate_scope=validate_index_scope,
            job_id=jid,
            job_attempt=attempt,
        )
    with service.db() as s:
        job, actor, analysis = fence(s, write=True)
        pending = {sha(canonical(target)): target for target in targets}
        pending = {key: target for key, target in pending.items() if key not in completed}
        new_reattachments = 0
        if pending and not payload.get("local_plan_complete"):
            selected = {row.entity_id: row for row in service._revisions(s, aid)}
            edges = list(s.scalars(select(Relation).where(Relation.analysis_set_id == aid)))
            reuse = CitationReattachment(manager, s, actor, analysis, selected, edges)
            actions = {
                canonical([anchor["package_id"], anchor["target"]]): row.id
                for row in selected.values()
                if (anchor := row.metadata_json.get("interactive_anchor"))
            }
            for key, target in list(pending.items()):
                action_id = actions.get(canonical([target["package_id"], target["target"]]))
                point_edges = [
                    edge for edge in reuse.outgoing.get(action_id, [])
                    if edge.relation_type == "has_business_point"
                ]
                if len(point_edges) == 1 and reuse.apply(point_edges[0], resume=True):
                    completed[key] = {
                        "label": target["target"]["label"], "saved": True,
                        "message": "已更新相同正文的引用位置", "reattached": True,
                    }
                    del pending[key]
                    new_reattachments += 1
            if new_reattachments:
                analysis.selection_version += 1

        for key, target in pending.items():
            completed[key] = {
                "label": target["target"]["label"], "saved": False,
                "message": "原文已变化，待手动重新关联",
            }
        result = {
            "completed": completed,
            "total": len(targets) + len(payload.get("issues", [])),
            "issues": payload.get("issues", []),
            "saved": sum(bool(r.get("saved")) for r in completed.values()),
            "processed": len(completed) + len(payload.get("issues", [])),
            "preserved": sum(bool(r.get("saved") and not r.get("reattached")) for r in completed.values()),
            "reattached": payload.get("reattached", 0) + sum(bool(r.get("reattached")) for r in completed.values()),
            "pending": sum(not r.get("saved") for r in completed.values()) + len(payload.get("issues", [])),
            "result_refs": [{"kind": "analysis_set", "id": aid}],
        }
        job.result_json = result
    return result


def install_materials(app, service, actor, envelope):
    shared = MaterialService(service)
    workspace = MaterialWorkspace(service)
    ActorDep = Annotated[Actor, Depends(actor)]
    prefix = "/api/v3/projects/{pid}/materials"

    @app.post(prefix + "/open", response_model=PrototypeEnvelope[dict])
    def open_workspace(pid: str, payload: OpenWorkspace, a: ActorDep, request: Request):
        result = shared.open(a, pid, payload.analysis_set_id)
        service.projections.watch(a, pid, result["analysis_set_id"])
        return envelope(request, result)

    @app.get(prefix, response_model=PrototypeEnvelope[dict])
    def library(pid: str, analysis_set_id: str, a: ActorDep, request: Request, include_versions: bool = True):
        return envelope(request, shared.library(a, pid, analysis_set_id, include_versions))

    @app.get(prefix + "/current", response_model=PrototypeEnvelope[CurrentMaterials])
    def current(
        pid: str, analysis_set_id: str, a: ActorDep, request: Request,
        limit: int = Query(50, ge=1, le=100), cursor: str = Query("", max_length=96),
        status: CurrentStatus = "all", q: str = Query("", max_length=160), kind: MaterialKind | None = None,
        category: MaterialCategory | None = None,
    ):
        return envelope(request, workspace.current(a, pid, analysis_set_id, limit, cursor, status, q.strip(), kind, category))

    @app.get(prefix + "/pending", response_model=PrototypeEnvelope[PendingMaterials])
    def pending(
        pid: str, analysis_set_id: str, a: ActorDep, request: Request,
        limit: int = Query(50, ge=1, le=100), cursor: str = Query("", max_length=96),
    ):
        return envelope(request, workspace.pending(a, pid, analysis_set_id, limit, cursor))

    @app.post(prefix + "/pending/{item_id}/cancel", response_model=PrototypeEnvelope[dict])
    def cancel_pending(pid: str, item_id: str, payload: PendingMaterialAction, a: ActorDep, request: Request):
        return envelope(request, shared.cancel_preparation(a, pid, payload, item_id))

    @app.post(prefix + "/pending/{item_id}/recheck", response_model=PrototypeEnvelope[dict])
    def recheck_pending(
        pid: str, item_id: str, payload: PendingMaterialAction, a: ActorDep, request: Request,
        if_match: str = Header(...), idempotency_key: str = Header(..., max_length=100),
    ):
        return envelope(request, shared.recheck_preparation(a, pid, payload, item_id, if_match, idempotency_key))

    @app.get(prefix + "/trash", response_model=PrototypeEnvelope[TrashedMaterials])
    def package_trash(
        pid: str, analysis_set_id: str, a: ActorDep, request: Request,
        limit: int = Query(50, ge=1, le=100), cursor: str = Query("", max_length=96),
    ):
        return envelope(request, workspace.trash(a, pid, analysis_set_id, limit, cursor))

    @app.get(prefix + "/tasks", response_model=PrototypeEnvelope[dict])
    def material_tasks(pid: str, analysis_set_id: str, a: ActorDep, request: Request):
        return envelope(request, workspace.tasks(a, pid, analysis_set_id))

    @app.get(prefix + "/versions", response_model=PrototypeEnvelope[dict])
    @snapshot_read
    def history(pid: str, analysis_set_id: str, a: ActorDep, request: Request):
        return envelope(request, shared.history(a, pid, analysis_set_id))

    @app.post(prefix + "/trash", response_model=PrototypeEnvelope[dict])
    def trash(
        pid: str,
        payload: TrashMaterial,
        a: ActorDep,
        request: Request,
        if_match: str = Header(...),
        idempotency_key: str = Header(..., max_length=100),
    ):
        return envelope(request, shared.trash(a, pid, payload, if_match, idempotency_key))

    @app.post(prefix + "/trash/purge", response_model=PrototypeEnvelope[dict])
    def purge_trash(
        pid: str,
        payload: PurgeMaterials,
        a: ActorDep,
        request: Request,
        if_match: str = Header(...),
        idempotency_key: str = Header(..., max_length=100),
    ):
        return envelope(request, shared.purge_trash(a, pid, payload, if_match, idempotency_key))

    @app.post(prefix + "/prepare", response_model=PrototypeEnvelope[dict])
    def prepare(
        pid: str,
        payload: PrepareMaterial,
        a: ActorDep,
        request: Request,
        if_match: str = Header(...),
        idempotency_key: str = Header(..., max_length=100),
    ):
        return envelope(request, shared.prepare(a, pid, payload, if_match, idempotency_key))

    @app.post(prefix + "/activate", response_model=PrototypeEnvelope[dict])
    def activate(
        pid: str,
        payload: ActivateMaterials,
        a: ActorDep,
        request: Request,
        if_match: str = Header(...),
        idempotency_key: str = Header(..., max_length=90),
    ):
        return envelope(request, shared.activate(a, pid, payload, if_match, idempotency_key))

    @app.post(prefix + "/versions", response_model=PrototypeEnvelope[dict])
    def save_version(
        pid: str,
        payload: SaveMaterialVersion,
        a: ActorDep,
        request: Request,
        idempotency_key: str = Header(..., max_length=80),
    ):
        return envelope(request, shared.save_workspace_version(a, pid, payload, idempotency_key))

    @app.post(prefix + "/restore", response_model=PrototypeEnvelope[dict])
    def restore(
        pid: str,
        payload: RestoreMaterialVersion,
        a: ActorDep,
        request: Request,
        if_match: str = Header(...),
        idempotency_key: str = Header(..., max_length=80),
    ):
        return envelope(request, shared.restore(a, pid, payload, if_match, idempotency_key))

    @app.post(prefix + "/migrate", response_model=PrototypeEnvelope[dict])
    def migrate(
        pid: str,
        payload: MigrateMaterials,
        a: ActorDep,
        request: Request,
        if_match: str = Header(...),
        idempotency_key: str = Header(...),
    ):
        return envelope(request, shared.retry_migration(
            a, pid, payload.analysis_set_id, if_match, idempotency_key, resume_job_id=payload.resume_job_id
        ))
