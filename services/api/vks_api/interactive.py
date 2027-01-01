"""Original HTML runtime projections and transactional, versioned knowledge links.

Only bytes leave this service: execution belongs to the user-opened browser runtime.
P0 stores the immutable DOM locator in an Action revision, using the same knowledge
and citation records as the raster editor. No private material is served statically.
"""

import json
import re
from contextlib import ExitStack, nullcontext
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import Depends, Header, Query, Request
from fastapi.responses import Response
from pydantic import Field
from sqlalchemy import or_, select
from sqlalchemy.orm import load_only

from .association_recovery import public_mapping
from .diagram_statistics import document_diagram_total, remember_document_counts
from .document_presentation import PresentationSettings, presentation_for_analysis, presentation_for_release
from .documents import DocumentService
from .knowledge import SourceSnapshot
from .models import Artifact, Entity, Evidence, Relation, Revision, Selection
from .owner_snapshot import snapshot_read
from .prototype_contracts import PrototypeEnvelope
from .prototype_edit import (
    Input,
    PointText,
    PrototypeEditor,
    Ref,
    _edges,
    _evidence,
    _identity,
    _new_entity,
    _repoint,
    _require_edges,
    _select,
    _write_relation,
    draft,
    ordered_citation_edges,
    version,
)
from .prototype_portal import ENTRY_SHELL, compressed_entry, resource_packet, split_portal
from .prototype_read import PrototypeReader, missing, selected_id
from .reading import artifact_policy, chunks
from .service import Actor, DomainError, canonical, sha

_ETAG_MEMBER = re.compile(r'[ \t]*(?:(?:W/)?"([!\x23-\x7e\x80-\xff]*)"[ \t]*)?(?:,|\Z)')


def _accepts_gzip(request: Request) -> bool:
    # Opt in only for an explicit gzip token. A wildcard need not trigger
    # compression and gateways can still request their own wire format.
    for header in request.headers.getlist("accept-encoding"):
        for part in header.lower().split(","):
            name, separator, weight = part.strip().partition(";")
            if name.strip() == "gzip":
                if not separator:
                    return True
                quality = re.fullmatch(r"q=(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)", weight.strip())
                return bool(quality and float(quality[1]) > 0)
    return False


def _matches_package_etag(value: str, digest: str) -> bool:
    if value.strip(" \t") == "*":
        return True
    position = 0
    matched = False
    while position < len(value):
        member = _ETAG_MEMBER.match(value, position)
        if member is None:
            return False
        # If-None-Match uses weak comparison; the opaque tag may contain a comma.
        matched = matched or member.group(1) == digest
        position = member.end()
    return matched


class DOMTarget(Input):
    route: str = Field(min_length=1, max_length=1000, pattern=r"^/")
    frame_path: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(max_length=8)
    selector: str = Field(min_length=1, max_length=2000)
    label: str = Field(min_length=1, max_length=160)
    state: str = Field(default="", max_length=500)
    open_steps: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(default_factory=list, max_length=8)


class InteractiveBinding(Input):
    analysis_set_id: Ref
    package_id: Ref
    target: DOMTarget
    point: PointText
    section_revision_ids: list[Ref] = Field(min_length=1, max_length=20)
    binding_id: Ref | None = None
    binding_version: int | None = Field(default=None, ge=1)
    point_revision_id: Ref | None = None


class Exclusion(Input):
    analysis_set_id: Ref
    binding_version: int = Field(ge=1)
    excluded: bool


class RuntimePackage(Input):
    id: str
    kind: str
    sha256: str
    size_bytes: int
    name: str
    adapter_version: str
    package_key: str = ""
    revision_id: str = ""
    format: str = ""
    native_index_modified: bool = False


class InteractiveDocumentInfo(Input):
    id: str
    revision_id: str
    name: str
    path: str
    namespace: str = ""
    package_id: str | None = None
    native_package_id: str | None = None
    native_index_modified: bool = False


class PrototypeEntryPage(Input):
    page_ref: str
    label: str
    format: str
    route: str
    frame_path: list[str]
    package_artifact_id: str
    menu_group: str | None = None


class InteractiveCatalog(Input):
    analysis_set_id: str
    release_id: str | None
    storage_format: Literal["legacy_manifest", "state_root"] | None = None
    selection_version: int
    source_fingerprint: str = ""
    editable: bool
    packages: list[RuntimePackage]
    documents: list[InteractiveDocumentInfo]
    diagram_count: int | None = Field(default=None, ge=0)
    graph_documents: list[InteractiveDocumentInfo] = Field(default_factory=list)
    primary_package_id: str | None = None
    navigation: dict = Field(default_factory=lambda: {"packages": []})
    presentation: PresentationSettings = Field(default_factory=PresentationSettings)
    prototype_only: bool = False
    entry_page: PrototypeEntryPage | None = None
    entry_binding_id: str | None = None
    entry_binding: "InteractiveBindingOutput | None" = None


class InteractiveChapter(Input):
    id: str
    revision_id: str
    name: str
    content: str
    start_line: int = 1
    end_line: int = 1
    heading_level: int = 0
    reference_href: str | None = None


class NativeDocumentSection(Input):
    revision_id: str
    anchor: str
    selector: str
    heading: str
    heading_level: int
    heading_ordinal: int


class NativeDocument(Input):
    package_id: str
    package_key: str = ""
    revision_id: str = ""
    sha256: str
    format: str
    path: str
    document_anchor: str = ""
    sections: list[NativeDocumentSection]
    matches_index: bool
    source_document_revision_id: str | None = None


class InteractiveDocument(Input):
    id: str
    revision_id: str
    name: str
    content: str = ""
    partial: bool = False
    reference_href: str | None = None
    row_version: int | None = None
    sections: list[InteractiveChapter]
    native: NativeDocument | None = None


class DraftDocumentLocation(Input):
    document_revision_id: str
    section_revision_id: str | None
    section_missing: bool


class InteractiveCitation(Input):
    revision_id: str
    name: str
    content: str
    document_revision_id: str
    document_name: str


class InteractiveBindingOutput(Input):
    citation_groups: list[list[str]] | None = Field(default=None, exclude_if=lambda v: v is None)
    recovery: bool = Field(default=False, exclude_if=lambda v: not v)
    id: str
    binding_version: int
    excluded: bool
    validity_status: str
    point_revision_id: str
    title: str
    summary: str
    package_id: str
    target: DOMTarget
    sections: list[InteractiveCitation]
    scope: str = "control"
    origin: str = "manual"
    model_id: str = ""


class InteractiveSaved(Input):
    binding_id: str
    selection_version: int


class InteractiveSelection(Input):
    selection_version: int


class InteractiveKnowledgeService:
    def __init__(self, service):
        self.service = service
        self.reader = PrototypeReader(service)
        self.documents = DocumentService(service)
        self.editor = PrototypeEditor(service)

    @staticmethod
    def _read_key(s, actor, pid, choices):
        # Only reuse within an immutable read snapshot. Write-side validation
        # must see changes made earlier in its own transaction.
        if not s.info.get("vks_read_only"):
            return None
        if root := getattr(choices, "state_root_hash", None):
            # Only the immutable full mapping has this key. Interning it as
            # a dict would expand the full project for a single citation.
            return actor, pid, root
        # Many graph modules have different filters over one identical selection.
        # Intern by exact mapping equality, never by mutable object identity.
        snapshots = s.info.setdefault("vks_selection_keys", [])
        for mapping, token in snapshots:
            if mapping == choices:
                return actor, pid, token
        token = object()
        if len(snapshots) < 16:
            snapshots.append((dict(choices), token))
        return actor, pid, token

    def _rows(self, s, actor, pid, choices, *, types=None, revision_ids=None, metadata_only=False):
        wanted = frozenset(types) if types is not None else None
        requested = frozenset(revision_ids) if revision_ids is not None else None
        base = self._read_key(s, actor, pid, choices)
        key = (base, wanted, requested) if base is not None else None
        cache = s.info.setdefault("vks_interactive_rows", {})
        if key is not None and key in cache:
            return list(cache[key])
        if requested is not None and hasattr(choices, "for_revisions"):
            candidates = choices.for_revisions(requested)
        else:
            candidates = choices.items()
            if requested is not None:
                candidates = [(eid, rid) for eid, rid in candidates if rid in requested]
        if wanted == {"document"} and "vks_catalog_documents" in s.info:
            documents = s.info["vks_catalog_documents"]
            candidates = [(eid, rid) for eid, rid in candidates if eid in documents]
        elif wanted is not None:
            from .reading import chunks

            kinds = {}
            facts = s.info.get("vks_graph_read_facts")
            if facts and facts.releases and s.info.get("vks_read_only"):
                from sqlalchemy import text

                for batch in chunks([eid for eid, _ in candidates], 20000):
                    missing = []
                    for eid in batch:
                        entity = s.identity_map.get((Entity, (eid,), None))
                        if entity is None:
                            missing.append(eid)
                        else:
                            kinds[eid] = entity.type
                    if missing:
                        kinds.update(s.execute(text(
                            "SELECT id, type FROM entity WHERE id IN (SELECT value FROM json_each(:ids))"
                        ), {"ids": json.dumps(missing)}).all())
            else:
                from .reading import lookup_batches

                for batch in lookup_batches(s, [eid for eid, _ in candidates], limit=20000):
                    kinds.update(s.execute(select(Entity.id, Entity.type).where(Entity.id.in_(batch))).all())
            candidates = [(eid, rid) for eid, rid in candidates if kinds.get(eid) in wanted]
        result = self._visible_rows(s, actor, pid, candidates, metadata_only=metadata_only)
        if key is not None:
            cache[key] = tuple(result)
        return result

    def _visible_rows(self, s, actor, pid, candidates, *, metadata_only=False, types=None):
        allowed_types = types if types is not None else {"page", "action", "document", "section", "business_point", "prototype_proof"}
        candidates = list(candidates)
        # Batch and retain immutable identities for this transaction. A fully
        # authorized reader need not recompute the same source/trace policy for
        # every chapter; project and entity/artifact ownership still apply.
        retained = s.info.setdefault("vks_prefetched", {})
        missing = [rid for _, rid in candidates if (Revision, rid) not in retained]
        revisions = self.reader.reading.revision_rows(
            s, missing, metadata_only=metadata_only,
            joined=metadata_only and bool(s.info.get("vks_read_only")) and len(missing) <= 500,
        )
        retained.update({(Revision, r.id): r for r in revisions})
        if s.info.get("vks_graph_read_facts") and s.info.get("vks_read_only"):
            # Alignment may have loaded just the old revision metadata. Batch
            # its owner and source too, before the per-row visibility checks.
            owners = [
                row for eid, rid in candidates
                if (row := retained.get((Revision, rid))) is not None and row.entity_id == eid
                and ((Entity, eid) not in retained or row.artifact_id and (Artifact, row.artifact_id) not in retained)
            ]
            if owners:
                self.reader.reading.preload(s, owners)
        complete = self.service._can(s, actor, pid, "source:read") and self.service._can(s, actor, pid, "trace:read")
        result = []
        for eid, rid in candidates:
            row = retained.get((Revision, rid))
            entity = s.get(Entity, eid)
            if (
                not row
                or not entity
                or entity.type not in allowed_types
                or row.entity_id != eid
                or row.project_id != pid
                or entity.project_id != pid
            ):
                continue
            art = s.get(Artifact, row.artifact_id) if row.artifact_id else None
            if row.artifact_id and (not art or art.project_id != pid):
                continue
            if complete or self.service._visible_revision(s, actor, pid, row):
                result.append((entity, row))
        return result

    def _packages(self, s, actor, pid, choices, *, kind=None, package_id=None):
        base = self._read_key(s, actor, pid, choices)
        key = (base, kind, package_id) if base is not None else None
        if s.info.get("vks_completion_batch") and s.bind.dialect.name == "sqlite":
            # Derived-point batches never alter source packages or grants, and
            # BEGIN IMMEDIATE excludes other writers until this batch commits.
            key = ("derived-point-batch", actor, pid, kind, package_id)
        cache = s.info.setdefault("vks_interactive_packages", {})
        if key is None:
            return self._build_packages(s, actor, pid, choices, kind=kind, package_id=package_id)
        if key not in cache:
            cache[key] = tuple(self._build_packages(s, actor, pid, choices, kind=kind, package_id=package_id))
        return [dict(package) for package in cache[key]]

    def _build_packages(self, s, actor, pid, choices, *, kind=None, package_id=None):
        from .interactive_targets import selected_roots
        from .materials import COMPOSITION, ROOT, readable
        from .native_documents import complete_selection, package_documents, prepare_packages

        installed = selected_roots(self.service, s, pid, choices, prototype_only=kind == "prototype")
        if s.info.get("vks_catalog_inputs") and kind is None and package_id is None:
            # Both navigation and native source hints use these same selected roots.
            s.info.setdefault("vks_material_roots", {})[pid, frozenset(choices.items())] = tuple(installed)
        legacy_packages = select(Artifact).where(
            Artifact.project_id == pid, Artifact.relative_path == "offline/original.html"
        )
        if package_id is not None:
            legacy_packages = legacy_packages.where(Artifact.id == package_id)
        if not installed and not s.scalar(select(legacy_packages.exists())):
            return []
        projection = None if installed else self._package_scope(s, actor, pid, choices)
        fallback = None
        if not installed and projection is None:
            fallback = self._rows(s, actor, pid, choices)
        has_composition = (
            projection[0] if projection is not None else any(COMPOSITION in r.metadata_json for _, r in fallback or [])
        )
        if installed or has_composition:
            result = []
            verified = prepare_packages(self.service, s, actor, pid, choices, installed) if (
                not package_id and kind != "prototype"
            ) else set()
            for row in installed:
                if package_id is not None and row.artifact_id != package_id:
                    continue
                package_kind = "prototype" if row.metadata_json[ROOT]["kind"] == "prototype" else "handbook"
                if kind is not None and kind != package_kind:
                    continue
                if not readable(self.service, s, actor, pid, row):
                    continue
                art = s.get(Artifact, row.artifact_id)
                meta = row.metadata_json[ROOT]
                if not art or art.project_id != pid:
                    continue
                if meta["kind"] == "documents" and row.id not in verified and not complete_selection(
                    self.service, s, actor, pid, choices, package_documents(s, pid, row)
                ):
                    continue
                result.append(
                    {
                        "id": art.id,
                        "kind": "prototype" if meta["kind"] == "prototype" else "handbook",
                        "sha256": art.sha256,
                        "size_bytes": art.size_bytes,
                        "name": row.name,
                        "adapter_version": "material-dom-1",
                        "package_key": row.entity_id,
                        "revision_id": row.id,
                        "format": meta["format"],
                    }
                )
            return result
        snapshots = (
            projection[1]
            if projection is not None
            else {s.get(Artifact, r.artifact_id).snapshot_id for _, r in fallback or [] if r.artifact_id}
        )
        rows = []
        for art in s.scalars(legacy_packages):
            if art.snapshot_id not in snapshots:
                continue
            snapshot = s.get(SourceSnapshot, art.snapshot_id)
            package_kind = {"charge-offline-prototype": "prototype", "charge-offline-handbook": "handbook"}.get(
                snapshot.source_key if snapshot else ""
            )
            if not package_kind or (kind is not None and kind != package_kind):
                continue
            policy = artifact_policy(s, art)
            if policy.get("offline_archive_invalid") or any(
                policy.get(key) and not self.service._can(s, actor, pid, cap)
                for key, cap in (("requires_source_read", "source:read"), ("requires_trace_read", "trace:read"))
            ):
                continue
            if package_kind == "handbook":
                document_ids = list(
                    s.scalars(
                        select(Revision.entity_id)
                        .join(Entity, Revision.entity_id == Entity.id)
                        .join(Artifact, Revision.artifact_id == Artifact.id)
                        .where(
                            Revision.project_id == pid,
                            Entity.project_id == pid,
                            Entity.type == "document",
                            Artifact.snapshot_id == art.snapshot_id,
                            Artifact.project_id == pid,
                        )
                    )
                )
                if not complete_selection(self.service, s, actor, pid, choices, document_ids):
                    continue
            rows.append(
                {
                    "id": art.id,
                    "kind": package_kind,
                    "sha256": art.sha256,
                    "size_bytes": art.size_bytes,
                    "name": "云收费原型" if package_kind == "prototype" else "云收费知识手册",
                    "adapter_version": "charge-dom-1",
                    "format": "charge-prototype" if package_kind == "prototype" else "charge-handbook",
                }
            )
        return rows

    def _package_scope(self, s, actor, pid, choices):
        """Whole-source readers need ownership/selection facts, not every body."""
        if not s.info.get("vks_read_only") or not (
            self.service._can(s, actor, pid, "source:read") and self.service._can(s, actor, pid, "trace:read")
        ):
            return None
        from .materials import COMPOSITION
        from .reading import chunks

        snapshots, composition = set(), False
        for batch in chunks(choices.values()):
            query = (
                select(
                    Revision.id,
                    Revision.entity_id,
                    Revision.project_id,
                    Revision.artifact_id,
                    Revision.metadata_json,
                    Entity.project_id,
                    Entity.type,
                    Artifact.project_id,
                    Artifact.snapshot_id,
                )
                .join(Entity, Entity.id == Revision.entity_id)
                .outerjoin(Artifact, Artifact.id == Revision.artifact_id)
                .where(Revision.id.in_(batch))
            )
            for rid, eid, rpid, artifact_id, metadata, epid, kind, apid, snapshot in s.execute(query):
                if (
                    choices.get(eid) != rid
                    or rpid != pid
                    or epid != pid
                    or kind not in {"page", "action", "document", "section", "business_point"}
                    or (artifact_id and apid != pid)
                ):
                    continue
                composition = composition or COMPOSITION in metadata
                if artifact_id:
                    snapshots.add(snapshot)
        return composition, snapshots

    def _source_chapters(self, s, actor, pid, choices, documents):
        """Collect visible, selected chapter facts without reading chapter bodies."""

        mapped = {}
        legacy = set()
        for entity, revision in documents:
            ids = revision.metadata_json.get("section_revision_ids")
            if isinstance(ids, list):
                for rid in ids:
                    if isinstance(rid, str):
                        mapped.setdefault(rid, set()).add((revision.artifact_id, entity.stable_key))
            else:
                legacy.add((revision.artifact_id, entity.stable_key))
        chapters = {}
        source, trace = self.reader.reading.permissions(s, actor, pid)
        full_access = source and trace
        readable_artifacts = {None: True}
        candidates = choices.values() if legacy else mapped.keys()
        if full_access and not legacy:
            checked = s.info.get(("vks_mapped_chapters", pid), {})
            for rid in mapped.keys() & checked.keys():
                eid, artifact, digest, document_key = checked[rid]
                if choices.get(eid) == rid and isinstance(document_key, str) and (artifact, document_key) in mapped[rid]:
                    chapters[rid] = (digest, artifact, document_key)
            candidates = mapped.keys() - checked.keys()
        for batch in chunks(candidates):
            query = (
                select(Revision.id, Revision.entity_id, Revision.artifact_id, Revision.content_sha256,
                       Revision.metadata_json["document_key"].as_string())
                .join(Entity, Entity.id == Revision.entity_id)
                .where(Revision.id.in_(batch), Revision.project_id == pid,
                       Entity.project_id == pid, Entity.type == "section")
            )
            if full_access:
                # Even full grants must exclude missing or foreign artifacts.
                # Their project identity is sufficient to prove visibility.
                scoped = query.outerjoin(Artifact, Artifact.id == Revision.artifact_id).where(
                    or_(Revision.artifact_id.is_(None), Artifact.project_id == pid)
                )
                rows = s.execute(scoped)
            else:
                rows = list(s.execute(query))
                pending = {artifact for _, _, artifact, _, _ in rows if artifact not in readable_artifacts}
                if pending:
                    readable_artifacts.update(dict.fromkeys(pending, False))
                    for art in s.scalars(select(Artifact).where(Artifact.project_id == pid, Artifact.id.in_(pending))):
                        readable_artifacts[art.id] = self.reader.reading.policy_visible(
                            art.kind, art.sensitivity, artifact_policy(s, art), source, trace, "section"
                        )
            for rid, eid, artifact, digest, document_key in rows:
                membership = (artifact, document_key)
                if (
                    choices.get(eid) == rid
                    and isinstance(document_key, str)
                    and (membership in legacy or membership in mapped.get(rid, ()))
                    and (full_access or readable_artifacts[artifact])
                ):
                    chapters[rid] = (digest, artifact, document_key)
        return chapters

    def _source_fingerprint(self, s, actor, pid, choices, documents, packages, *, chapters=None):
        if chapters is None:
            chapters = self._source_chapters(s, actor, pid, choices, documents)
        return sha(
            canonical(
                {
                    "documents": sorted(
                        (entity.id, revision.id, revision.content_sha256) for entity, revision in documents
                    ),
                    "chapters": sorted((rid, facts[0]) for rid, facts in chapters.items()),
                    "packages": sorted((p["id"], p["kind"], p.get("revision_id", ""), p["sha256"]) for p in packages),
                }
            )
        )

    @staticmethod
    def document_entries(s, selected, native_locations, modified):
        return sorted([
            {
                "id": e.id,
                "revision_id": r.id,
                "name": r.name,
                "path": r.metadata_json.get("material_path") or s.get(Artifact, r.artifact_id).relative_path,
                "namespace": r.metadata_json.get("material_package_id") or r.metadata_json.get("logical_source_key")
                or s.get(Artifact, r.artifact_id).snapshot_id,
                "package_id": r.metadata_json.get("material_package_id"),
                "native_package_id": native_locations.get(e.id),
                "native_index_modified": modified.get(e.id, False),
            }
            for e, r in selected if e.type == "document"
        ], key=lambda item: item["name"])

    def catalog(self, actor, pid, aid=None, release_id=None, *, prototype_entry=None, page_ref=None, entry_binding=None):
        with ExitStack() as builds, self.reader.reading.db() as s:
            s.info["vks_read_batch"] = True
            analysis, release = self.reader.baseline(s, actor, pid, aid, release_id, snapshot=True)
            from .read_projections import generation, owner

            key = None
            if (aid and not release and prototype_entry is None and owner(self.service, actor)
                    and all(self.reader.reading.permissions(s, actor, pid)) and (stamp := generation(s, pid, material=True))):
                s.info["vks_skip_provenance_prefetch"] = True
                self.service.projections.watch(actor, pid, aid)
                key = [pid, aid, actor.id, sorted(actor.scopes), analysis.selection_version, stamp,
                       self.service._can(s, actor, pid, "knowledge:edit")]
                builds.enter_context(self.service.projections.building("catalog", key))
                if cached := self.service.projections.get("catalog", key):
                    return cached
            from .document_navigation import build_navigation
            from .graph_material import graph_evidence
            from .inference_pipeline import READ_SESSION
            from .materials import primary
            from .native_documents import catalog_locations, index_modified

            if key and READ_SESSION.get() is None:
                s.info["vks_catalog_inputs"] = True
            choices, _ = self.reader.full_selection(s, analysis, release, snapshot=True)
            packages = self._packages(s, actor, pid, choices, kind="prototype" if prototype_entry is not None else None)
            primary_id = primary(s, pid, choices)
            if not any((package.get("package_key") or package["id"]) == primary_id for package in packages):
                primary_id = None
            if prototype_entry is not None:
                from .prototype_previews import PrototypePreviews

                chosen = prototype_entry or primary_id or (
                    (packages[0].get("package_key") or packages[0]["id"]) if packages else None
                )
                previews = PrototypePreviews(self.service)
                page = previews.entry_page(s, actor, pid, choices, chosen, page_ref) if chosen and not entry_binding else None
                bindings = self._scoped_bindings(s, actor, pid, analysis, None, choices, entry_binding, None) if entry_binding else []
                return {
                    "analysis_set_id": analysis.id, "release_id": None,
                    "selection_version": analysis.selection_version, "primary_package_id": primary_id,
                    "editable": analysis.state != "frozen" and self.service._can(s, actor, pid, "knowledge:edit"),
                    "packages": packages, "documents": [], "graph_documents": [],
                    "prototype_only": True, "entry_page": page, "entry_binding_id": entry_binding,
                    "entry_binding": bindings[0] if len(bindings) == 1 else None,
                }
            # This session ends with catalog(). Never install a reduced ORM
            # projection into a shared request or a writer.
            if s.info.get("vks_catalog_inputs"):
                s.info["vks_catalog_only"] = True
            rows = self._rows(s, actor, pid, choices, types={"document"}, metadata_only=True)
            normal = [(entity, revision) for entity, revision in rows if not graph_evidence(revision)]
            evidence = [(entity, revision) for entity, revision in rows if graph_evidence(revision)]
            native_locations = catalog_locations(s, pid, choices, normal, packages)
            native_rows = [(entity, row) for entity, row in rows if entity.id in native_locations]
            self.reader.reading.preload_document_bodies(s, [row for _, row in native_rows])
            if s.info.get("vks_catalog_only"):
                from .reading import prefetch_artifact_inputs

                prefetch_artifact_inputs(
                    s, pid, (s.identity_map.get((Artifact, (r.artifact_id,), None)) for _, r in native_rows),
                    (r.metadata_json.get("original_artifact_id") for _, r in native_rows),
                )
            modified = {e.id: index_modified(s, pid, r) for e, r in native_rows}
            for package in packages:
                package["native_index_modified"] = any(
                    modified.get(entity_id, False)
                    for entity_id, package_id in native_locations.items()
                    if package_id == package["id"]
                )

            storage_format = (
                "state_root" if getattr(release, "state_root_hash", None) else getattr(release, "storage_format", None)
            )
            chapters = self._source_chapters(s, actor, pid, choices, rows)
            diagram_count, backfill = document_diagram_total(s, normal, chapters)
            result = {
                "analysis_set_id": analysis.id,
                "presentation": presentation_for_release(s, release)
                if release
                else presentation_for_analysis(s, analysis),
                "primary_package_id": primary_id,
                "release_id": release.id if release else None,
                "storage_format": storage_format,
                "selection_version": (
                    release.sequence
                    if getattr(release, "graph_read", False) else analysis.selection_version
                ),
                "source_fingerprint": self._source_fingerprint(
                    s, actor, pid, choices, rows, packages, chapters=chapters
                ),
                "editable": not release
                and analysis.state != "frozen"
                and self.service._can(s, actor, pid, "knowledge:edit"),
                "packages": packages,
                "navigation": build_navigation(
                    self.service, s, actor, pid, choices, [r.id for e, r in normal if e.type == "document"]
                ),
                "documents": self.document_entries(s, normal, native_locations, modified),
                "diagram_count": diagram_count,
                "graph_documents": self.document_entries(s, evidence, native_locations, modified),
            }
            # Do not let a cached response hide a deferred backfill when
            # another writer holds the lock. Retry on the next catalog read.
            if key and diagram_count is not None and not backfill:
                builds.callback(self.service.projections.put, "catalog", key, result)
        remember_document_counts(self.service, backfill)
        return result

    def content(self, actor, pid, package_id, aid=None, release_id=None):
        raw, _ = self.verified_content(actor, pid, package_id, aid, release_id)
        return raw

    def verified_content(self, actor, pid, package_id, aid=None, release_id=None):
        with self.service.db() as s:
            _, release, choices, _ = self.reader.scope(
                s, actor, pid, aid, release_id, snapshot=True, prototype_only=True,
            )
            packages = self._packages(s, actor, pid, choices, package_id=package_id, kind="prototype")
            if not packages:
                # Handbook authorization needs its complete chapter selection.
                if getattr(release, "graph_read", False):
                    choices = release.selections
                packages = self._packages(s, actor, pid, choices, package_id=package_id)
            if not any(row["id"] == package_id for row in packages):
                raise missing()
            artifact = s.get(Artifact, package_id)
            try:
                raw = self.service.read_artifact(artifact)
            except OSError as exc:
                raise DomainError("VKS_INTEGRITY_ERROR", "原始资料完整性校验失败", 409) from exc
            if len(raw) != artifact.size_bytes or sha(raw) != artifact.sha256:
                raise DomainError("VKS_INTEGRITY_ERROR", "原始资料完整性校验失败", 409)
            self.service.audit(s, actor, pid, "interactive.package.read", artifact.id)
            return raw, artifact.sha256

    def document(self, actor, pid, rid, aid=None, release_id=None, *, native=True):
        with self.reader.reading.db() as s:
            from packages.analyzers.document_references import STABLE_PREFIX

            _, release, choices, _ = self.reader.scope(s, actor, pid, aid, release_id, snapshot=True)
            revision = s.get(Revision, rid)
            owner = s.get(Entity, revision.entity_id) if revision else None
            kind = "prototype_proof" if owner and owner.type == "prototype_proof" else "document"
            entity, row = selected_id(s, self.service, actor, pid, choices, rid, kind)
            chapters = self.documents._sections(s, entity, row)
            from .document_projection import readable_document
            from .native_documents import describe

            visible = {
                c.id
                for c in chapters
                if choices.get(c.entity_id) == c.id and self.service._visible_revision(s, actor, pid, c)
            }
            self.reader.reading.preload_document_bodies(s, [row, *(chapter for chapter in chapters if chapter.id in visible)])
            projection = readable_document(row, chapters, visible)
            href = STABLE_PREFIX + quote(entity.stable_key, safe="")
            section_keys = {
                eid: key
                for batch in chunks(item["id"] for item in projection["sections"])
                for eid, key in s.execute(select(Entity.id, Entity.stable_key).where(Entity.id.in_(batch)))
            }
            for item in projection["sections"]:
                key = section_keys.get(item["id"])
                if key:
                    item["reference_href"] = href + "#" + quote(key, safe="")
            return {
                "id": entity.id,
                "revision_id": row.id,
                "name": row.name,
                "reference_href": href,
                "row_version": row.metadata_json.get("row_version", 1)
                if kind == "document" and not release and not projection["partial"] and self.service._can(s, actor, pid, "knowledge:edit")
                else None,
                **projection,
                "native": describe(
                    self.service,
                    s,
                    actor,
                    pid,
                    choices,
                    row,
                    chapters,
                    self._packages(s, actor, pid, choices, kind="handbook"),
                )
                if native and kind == "document"
                else None,
            }

    def current_document_location(self, actor, pid, aid, rid, section_id=None):
        """Resolve the same logical objects in an authorized draft."""
        with self.reader.reading.db() as s:
            analysis, release = self.reader.reading.baseline(s, actor, pid, aid)
            if release or analysis.state != "draft":
                raise missing()

            def visible_revision(revision_id, kind):
                revision = s.get(Revision, revision_id, options=(load_only(
                    Revision.id, Revision.entity_id, Revision.project_id, Revision.artifact_id,
                    Revision.metadata_json,
                ),))
                entity = s.get(Entity, revision.entity_id) if revision else None
                if (
                    not entity
                    or entity.type != kind
                    or revision.metadata_json.get("status") == "removed"
                    or not self.service._visible_revision(s, actor, pid, revision)
                ):
                    return None
                return entity, revision

            source = visible_revision(rid, "document")
            if not source:
                raise missing()
            document, previous = source
            choice = s.get(Selection, (aid, document.id))
            current = visible_revision(choice.entity_revision_id, "document") if choice else None
            if not current or current[0].id != document.id:
                raise missing()
            selected = current[1]
            selected_section = None
            if section_id:
                chapter = visible_revision(section_id, "section")
                if not chapter:
                    raise missing()
                try:
                    if not self.documents.section_members(s, document, previous, {section_id}):
                        raise missing()
                    selected_chapter = s.get(Selection, (aid, chapter[0].id))
                    candidate = visible_revision(selected_chapter.entity_revision_id, "section") if selected_chapter else None
                    if (
                        candidate
                        and candidate[0].id == chapter[0].id
                        and self.documents.section_members(s, document, selected, {candidate[1].id})
                    ):
                        selected_section = candidate[1].id
                except DomainError as error:
                    if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                        raise
                    raise missing() from None
            return {
                "document_revision_id": selected.id,
                "section_revision_id": selected_section,
                "section_missing": bool(section_id and not selected_section),
            }

    def _target_rows(self, s, actor, pid, choices, package_id, target, *, normalize=False):
        """Find selected anchors before loading content; legacy identities remain valid."""
        from .interactive_targets import selected_targets

        ids = selected_targets(self.service, s, pid, choices, package_id, target, DOMTarget, normalize=normalize)
        return self._rows(s, actor, pid, choices, revision_ids=ids) if ids else []

    def _binding_relations(self, s, analysis, release, action_ids=None, *, section_ids=None):
        kinds = {"has_business_point", "supported_by_section"}
        cached = s.info.get("vks_ready_edges", {})
        if not release and action_ids is not None and all((analysis.id, rid) in cached for rid in action_ids):
            bindings = {edge.id: edge for rid in action_ids for edge in cached[(analysis.id, rid)]
                        if edge.from_revision_id == rid and edge.relation_type == "has_business_point"}
            points = {edge.to_revision_id for edge in bindings.values()}
            # Ambiguous legacy anchors keep the original SQL traversal.
            if len(bindings) <= len(action_ids) and all((analysis.id, rid) in cached for rid in points):
                edges = {**bindings, **{edge.id: edge for rid in points for edge in cached[(analysis.id, rid)]
                                      if edge.from_revision_id == rid and edge.relation_type in kinds}}
                return [self.service.relation_dto(edge)
                        for edge in sorted(edges.values(), key=Relation.citation_order)]
        if release:
            relations = (release.binding_edges if getattr(release, "graph_read", False)
                         else self.reader.reading.index(s, release).binding_edges)
            if section_ids is not None:
                points = {r["from_revision_id"] for r in relations
                          if r["relation_type"] == "supported_by_section" and r["to_revision_id"] in section_ids}
                relations = [r for r in relations if r["from_revision_id"] in points
                             or r["relation_type"] == "has_business_point" and r["to_revision_id"] in points]
            if action_ids is not None:
                points = {
                    r["to_revision_id"]
                    for r in relations
                    if r["relation_type"] == "has_business_point" and r["from_revision_id"] in action_ids
                }
                relations = [r for r in relations if r["from_revision_id"] in action_ids | points]
            return [dict(row, evidence_ids=list(row["evidence_ids"])) for row in relations]
        query = select(Relation).where(Relation.analysis_set_id == analysis.id, Relation.relation_type.in_(kinds))
        if section_ids is not None:
            points = set()
            for batch in chunks(section_ids):
                points.update(s.scalars(select(Relation.from_revision_id).where(
                    Relation.analysis_set_id == analysis.id, Relation.relation_type == "supported_by_section",
                    Relation.to_revision_id.in_(batch),
                )))
            rows = {}
            for batch in chunks(points):
                rows.update((row.id, row) for row in s.scalars(query.where(
                    Relation.from_revision_id.in_(batch) | (
                        (Relation.relation_type == "has_business_point") & Relation.to_revision_id.in_(batch)
                    ),
                )))
            return [self.service.relation_dto(row) for row in sorted(rows.values(), key=Relation.citation_order)]
        if action_ids is not None:
            # Each action appears in both IN predicates. Bound SQLite parameters
            # and preserve a single citation order even for shared points.
            rows = {}
            for batch in chunks(action_ids, size=400):
                points = select(Relation.to_revision_id).where(
                    Relation.analysis_set_id == analysis.id,
                    Relation.relation_type == "has_business_point",
                    Relation.from_revision_id.in_(batch),
                )
                rows.update((row.id, row) for row in s.scalars(query.where(
                    Relation.from_revision_id.in_(batch) | Relation.from_revision_id.in_(points)
                )))
            return [self.service.relation_dto(row) for row in sorted(rows.values(), key=Relation.citation_order)]
        # Full and targeted projections expose the same deterministic citation order.
        return [self.service.relation_dto(r) for r in sorted(s.scalars(query), key=Relation.citation_order)]

    def binding(self, actor, pid, aid, release_id, package_id, target, *, session=None):
        with nullcontext(session) if session is not None else self.reader.reading.db() as s:
            analysis, release, choices, _ = self.reader.scope(s, actor, pid, aid, release_id, snapshot=True)
            actions = self._target_rows(s, actor, pid, choices, package_id, target, normalize=True)
            if not actions:
                return None
            relations = self._binding_relations(s, analysis, release, {r.id for _, r in actions})
            found = self._project_bindings(s, actor, pid, choices, relations)
            signature = {k: v for k, v in target.model_dump().items() if k != "open_steps"}
            return next(
                (
                    row
                    for row in found
                    if row["package_id"] == package_id
                    and {
                        k: v
                        for k, v in DOMTarget.model_validate(row["target"]).model_dump().items()
                        if k != "open_steps"
                    }
                    == signature
                ),
                None,
            )

    def bindings(
        self, actor, pid, aid=None, release_id=None, *, session=None,
        document_revision_id=None, binding_id=None, prototype_page=None, metadata_only=False, section_ids=None,
    ):
        with nullcontext(session) if session is not None else self.reader.reading.db() as s:
            analysis, release, choices, _ = self.reader.scope(s, actor, pid, aid, release_id, snapshot=True)
            if binding_id or prototype_page:
                return self._scoped_bindings(s, actor, pid, analysis, release, choices, binding_id, prototype_page)
            if document_revision_id:
                documents = self._rows(s, actor, pid, choices, types={"document"}, revision_ids={document_revision_id})
                if not documents:
                    raise missing()
                entity, revision = documents[0]
                members = {row.id for row in self.documents._sections(s, entity, revision, analysis.id)}
                section_ids = members if section_ids is None else members.intersection(section_ids)
            relations = self._binding_relations(s, analysis, release, section_ids=section_ids)
            projected = self._project_bindings(s, actor, pid, choices, relations, metadata_only=metadata_only)
            if document_revision_id:
                projected = [row for row in projected if any(
                    item["document_revision_id"] == document_revision_id for item in row["sections"]
                )]
            return projected

    def _scoped_bindings(self, s, actor, pid, analysis, release, choices, binding_id, prototype_page):
        if binding_id:
            actions = None
            if not release:
                edge = s.get(Relation, binding_id)
                if not edge or edge.analysis_set_id != analysis.id or edge.relation_type != "has_business_point":
                    return []
                actions = {edge.from_revision_id}
            relations = self._binding_relations(s, analysis, release, actions)
            anchors = [r for r in relations if r["relation_type"] == "has_business_point" and r["id"] == binding_id]
        else:
            package, route, frames = prototype_page
            anchor = Revision.metadata_json["interactive_anchor"]
            if release:
                # Frozen edges may no longer exist in the working draft.
                relations = self._binding_relations(s, analysis, release)
                batches = chunks({r["from_revision_id"] for r in relations if r["relation_type"] == "has_business_point"})
            else:
                # Resolve the page before materializing the draft's citations.
                batches = [select(Relation.from_revision_id).where(
                    Relation.analysis_set_id == analysis.id, Relation.relation_type == "has_business_point",
                )]
            candidates = set()
            for batch in batches:
                for rid, metadata in s.execute(select(Revision.id, Revision.metadata_json).where(
                    Revision.id.in_(batch), Revision.project_id == pid,
                    anchor["package_id"].as_string() == package,
                    anchor["target"]["route"].as_string() == route,
                )):
                    if metadata["interactive_anchor"]["target"].get("frame_path", []) == frames:
                        candidates.add(rid)
            if not candidates:
                return []
            if not release:
                relations = self._binding_relations(s, analysis, None, candidates)
            anchors = [r for r in relations if r["relation_type"] == "has_business_point"
                       and r["from_revision_id"] in candidates]
        points = {r["to_revision_id"] for r in anchors}
        citations = [r for r in relations if r["relation_type"] == "supported_by_section" and r["from_revision_id"] in points]
        return self._project_bindings(s, actor, pid, choices, [*anchors, *citations])

    def _project_bindings(self, s, actor, pid, choices, relations, *, metadata_only=False):
        from .reading import lookup_batches, preload_relation_policies

        if not any(edge["relation_type"] == "has_business_point" for edge in relations):
            return []
        source_allowed, trace_allowed = self.reader.reading.permissions(s, actor, pid)
        preload_relation_policies(s, rows=relations, source_allowed=source_allowed, trace_allowed=trace_allowed)
        relation_ids = {rid for edge in relations for rid in (edge["from_revision_id"], edge["to_revision_id"])}
        rows = {r.id: (e, r) for e, r in self._rows(
            s, actor, pid, choices, revision_ids=relation_ids, metadata_only=metadata_only,
        )}
        document_keys = {r.metadata_json.get("document_key") for e, r in rows.values() if e.type == "section"}
        document_ids = self._document_selections(s, pid, choices, document_keys)
        rows.update({r.id: (e, r) for e, r in self._rows(
            s, actor, pid, choices, revision_ids=document_ids, metadata_only=metadata_only,
        )})
        evidence_ids = {eid for edge in relations for eid in edge.get("evidence_ids", [])}
        evidence = []
        retained = s.info.setdefault("vks_prefetched", {})
        evidence.extend(retained[(Evidence, eid)] for eid in evidence_ids if (Evidence, eid) in retained)
        for batch in lookup_batches(s, (eid for eid in evidence_ids if (Evidence, eid) not in retained)):
            evidence.extend(s.scalars(select(Evidence).where(Evidence.id.in_(batch))))
        retained.update({(Evidence, row.id): row for row in evidence})
        self.reader.reading.preload(s, evidence=evidence)
        full_access = source_allowed and trace_allowed

        def evidence_visible(eid):
            row = s.get(Evidence, eid)
            if not full_access:
                return bool(row and self.service._visible_evidence(s, actor, pid, row))
            art = s.get(Artifact, row.artifact_id) if row else None
            return bool(row and row.project_id == pid and art and art.project_id == pid)

        visible = [
            edge
            for edge in relations
            if edge["from_revision_id"] in rows
            and edge["to_revision_id"] in rows
            and (full_access or self.service._visible_relation(s, actor, pid, edge))
            and all(evidence_visible(eid) for eid in edge.get("evidence_ids", []))
        ]
        # Superseded chapters are absent from the selected rows. Resolve the
        # distinct revisions together, retaining the same provenance and
        # visibility checks as for an individual missing citation.
        missing = [
            edge for edge in relations
            if edge["from_revision_id"] in rows
            and edge["to_revision_id"] not in rows
            and edge["relation_type"] == "supported_by_section"
            and not edge["excluded"]
            and (full_access or self.service._visible_relation(s, actor, pid, edge))
            and all(evidence_visible(eid) for eid in edge.get("evidence_ids", []))
        ]
        visible_missing = {
            row.id for row in self.reader.reading.revision_rows(
                s, (edge["to_revision_id"] for edge in missing), metadata_only=True,
            )
            if self.service._visible_revision(s, actor, pid, row)
        }
        missing_points = {edge["from_revision_id"] for edge in missing if edge["to_revision_id"] in visible_missing}
        package_ids = {p["id"] for p in self._packages(s, actor, pid, choices, kind="prototype")}
        # Index once rather than scanning all relations and documents for
        # every binding. A selected orphan chapter is not a citation to the
        # current document merely because its logical document key matches.
        section_edges = {}
        for edge in visible:
            if edge["relation_type"] == "supported_by_section" and not edge["excluded"]:
                section_edges.setdefault(edge["from_revision_id"], []).append(edge)
        section_keys = {
            rid: rows[rid][1].metadata_json.get("document_key")
            for edges in section_edges.values()
            for edge in edges
            if (rid := edge["to_revision_id"]) in rows
        }
        documents = self._citation_documents(s, rows.values(), section_keys)
        out = []
        for edge in visible:
            action = rows[edge["from_revision_id"]][1]
            meta = action.metadata_json.get("interactive_anchor")
            if edge["relation_type"] != "has_business_point" or not meta or meta["package_id"] not in package_ids:
                continue
            point = rows[edge["to_revision_id"]][1]
            citations = []
            missing_citation = point.id in missing_points or not section_edges.get(point.id)
            for citation in ordered_citation_edges(point, section_edges.get(point.id, [])):
                section = rows[citation["to_revision_id"]][1]
                document = documents.get(section.id)
                if document:
                    citations.append(
                        {
                            "revision_id": section.id,
                            "name": section.name,
                            "content": "" if metadata_only else section.content,
                            "document_revision_id": document[1].id,
                            "document_name": document[1].name,
                        }
                    )
                else:
                    missing_citation = True
            mapping = public_mapping(point, citations)
            if "citation_groups" in point.metadata_json and not mapping:
                # Keep active edges for repair. Never compact a partial group into different numbers.
                mapping = {"citation_groups": []}
                missing_citation = True
            out.append(
                {
                    "id": edge["id"],
                    "binding_version": edge["row_version"],
                    "excluded": edge["excluded"],
                    "validity_status": "outdated"
                    if missing_citation and edge["validity_status"] == "valid"
                    else edge["validity_status"],
                    "point_revision_id": point.id,
                    "title": point.name,
                    "summary": "" if metadata_only else point.content,
                    "package_id": meta["package_id"],
                    "target": meta["target"],
                    "sections": citations,
                    **mapping,
                    "scope": "module" if meta["target"].get("selector") == "body" else "control",
                    "origin": point.metadata_json.get("origin", "manual"),
                    "model_id": point.metadata_json.get("model_id", ""),
                }
            )
        return out

    def _citation_documents(self, s, rows, section_keys):
        by_key = {}
        for rid, key in section_keys.items():
            if isinstance(key, str):
                by_key.setdefault(key, set()).add(rid)
        documents = [
            (entity, revision)
            for entity, revision in rows
            if entity.type in {"document", "prototype_proof"} and entity.stable_key in by_key
        ]
        if len(documents) > 1:
            self.documents.prefetch_section_members(s, documents)
        result = {}
        for entity, document in documents:
            try:
                members = self.documents.section_members(s, entity, document, by_key[entity.stable_key])
            except DomainError:
                continue
            for rid in members:
                result[rid] = (entity, document)
        return result

    @staticmethod
    def _document_selections(s, pid, choices, keys):
        from .reading import chunks

        ids = set()
        scoped = s.info.get("vks_completion_batch") or s.info.get("vks_read_batch")
        entities = s.info.setdefault("vks_document_entities", {}) if scoped else {}
        for batch in chunks(key for key in keys if (pid, key) not in entities):
            entities.update({(pid, key): [] for key in batch})
            for entity in s.scalars(
                select(Entity).where(Entity.project_id == pid, Entity.type.in_(("document", "prototype_proof")),
                                     Entity.stable_key.in_(batch))
            ):
                entities[(pid, entity.stable_key)].append(entity.id)
        for key in keys:
            for eid in entities.get((pid, key), ()):
                if eid in choices:
                    ids.add(choices[eid])
        return ids

    def _selected_citation_documents(self, s, actor, pid, choices, sections):
        section_keys = {row.id: row.metadata_json.get("document_key") for row in sections}
        return self._selected_citation_documents_for_keys(s, actor, pid, choices, section_keys)

    def _selected_citation_documents_for_keys(self, s, actor, pid, choices, section_keys, *, mapped_only=False):
        corpus = s.info.pop("vks_corpus_documents", None)
        if mapped_only and corpus and pid == corpus[0] and choices == corpus[1]:
            return self._citation_documents(s, corpus[2], section_keys)
        keys = {key for key in section_keys.values() if isinstance(key, str)}
        ids = self._document_selections(s, pid, choices, keys)
        if mapped_only:
            scoped = {eid: rid for eid, rid in choices.items() if rid in ids}
            projected = self.reader.reading.inspection_rows(s, actor, pid, scoped, documents_only=True)
            if projected is not None:
                return self._citation_documents(s, projected, section_keys)
        cache = s.info.setdefault("vks_citation_document_rows", {})
        key = (actor, pid, frozenset(ids))
        scoped = s.info.get("vks_completion_batch") and s.bind.dialect.name == "sqlite"
        documents = cache.get(key) if scoped else None
        if documents is None:
            documents = {r.id: (e, r) for e, r in self._rows(s, actor, pid, choices, revision_ids=ids)}
            if scoped:
                cache[key] = documents
        return self._citation_documents(s, documents.values(), section_keys)

    def save(self, actor, pid, form, expected, key, *, generation=None, validate=None, session=None):
        service = self.service
        with (nullcontext(session) if session is not None else service.db()) as s:
            analysis, choices = draft(s, service, actor, pid, form.analysis_set_id, allow_frozen=True)
            package = next(
                (p for p in self._packages(s, actor, pid, choices, kind="prototype", package_id=form.package_id)), None
            )
            if not package:
                raise missing()
            art = s.get(Artifact, form.package_id)
            locator = form.target.model_dump()
            signature = {k: v for k, v in locator.items() if k != "open_steps"}
            action_key = (
                "interactive."
                + sha(canonical({"package": package.get("package_key") or art.id, "target": signature}))[:40]
            )
            existing = next((r for _, r in self._target_rows(s, actor, pid, choices, art.id, form.target)), None)
            action_entity = s.get(Entity, existing.entity_id) if existing else _identity(s, pid, "action", action_key)
            prior_action = s.get(Revision, choices.get(action_entity.id)) if action_entity else None
            prior_edges = _edges(s, analysis, prior_action.id) if prior_action else []
            binding = next((edge for edge in prior_edges if edge.relation_type == "has_business_point"), None)

            def write():
                if analysis.state == "frozen":
                    raise DomainError("VKS_STATE_CONFLICT", "快照已冻结，请先创建草稿", 409)
                # Internal model writes validate all exact inputs again under
                # this project/transaction lock. Other background links may have
                # advanced the counter without changing those inputs.
                version(
                    analysis.selection_version,
                    analysis.selection_version if generation and expected is None else expected,
                )
                if validate:
                    validate(s, analysis, choices)
                if binding:
                    _require_edges(s, service, actor, pid, [binding])
                    version(binding.id, form.binding_id)
                    version(binding.row_version, form.binding_version)
                    version(binding.to_revision_id, form.point_revision_id)
                elif form.binding_id or form.binding_version or form.point_revision_id:
                    raise missing()
                if len(form.section_revision_ids) != len(set(form.section_revision_ids)):
                    raise DomainError("VKS_INVALID_EVIDENCE", "正文引用编号重复，保留原关联", 422)
                requested = set(form.section_revision_ids) | set(generation["input_revision_ids"] if generation else [])
                retained = s.info.setdefault("vks_prefetched", {})
                requested_rows = self.reader.reading.revision_rows(s, requested)
                retained.update({(Revision, row.id): row for row in requested_rows})
                refs = [
                    selected_id(s, service, actor, pid, choices, rid, "section")[1]
                    for rid in form.section_revision_ids
                ]
                members = self._selected_citation_documents(s, actor, pid, choices, refs)
                if any(r.id not in members for r in refs):
                    raise missing()
                inspections = [r for r in refs if members[r.id][0].type == "prototype_proof"]
                if inspections:
                    from .association_roles import blocked
                    from .prototype_evidence import available, marker

                    item = {"package_id": art.id, "target": locator}
                    verified = available(service, s, actor, pid, analysis.id, [item]).get(marker(item))
                    if not verified or [r.id for r in inspections] != [verified.id]:
                        blocked("supplement_invalid")
                action = prior_action
                if not action:
                    action_entity_new = action_entity or _new_entity(s, pid, "action", action_key)
                    action = self.documents._revision(
                        s,
                        action_entity_new,
                        art,
                        form.target.label,
                        "",
                        {"kind": "file", "relative_path": art.relative_path},
                        {
                            "interactive_anchor": {
                                "package_id": art.id,
                                "sha256": art.sha256,
                                "adapter_version": "charge-dom-1",
                                "target": locator,
                            }
                        },
                    )
                    _select(s, analysis, action)
                prior = s.get(Revision, binding.to_revision_id) if binding else None
                point_entity = (
                    s.get(Entity, prior.entity_id)
                    if prior
                    else _new_entity(s, pid, "business_point", action_key + ".knowledge")
                )
                edges = _edges(s, analysis, prior.id) if prior else []
                _require_edges(s, service, actor, pid, edges)
                roles = None
                supplements = ()
                if prior and (prior.metadata_json.get("origin") == "model"
                              or any(e.metadata_json.get("origin") == "prototype_inspection" for e in edges)):
                    from .association_roles import blocked, resolve_roles

                    if generation and any(
                        edge.excluded and edge.metadata_json.get("origin") == "prototype_inspection"
                        and edge.to_revision_id in form.section_revision_ids for edge in edges
                    ):
                        blocked("source_removed")
                    roles = resolve_roles(
                        service, s, actor, pid, binding, prior, action, choices, edges=edges,
                        automatic=bool(generation and prior.metadata_json.get("origin") == "model"),
                    )
                    supplements = roles.supplements
                inputs = (
                    [
                        selected_id(s, service, actor, pid, choices, rid, "section")[1]
                        for rid in generation["input_revision_ids"]
                    ]
                    if generation
                    else []
                )
                point = self.editor._point_revision(
                    s, pid, action, point_entity, prior, form, refs, input_revisions=inputs, generation=generation
                )
                _select(s, analysis, point)
                if prior and prior.id != point.id:
                    _repoint(edges, prior, point, stale=False)
                self.editor._citations(s, analysis, point, edges, refs, supplements=supplements)
                ev = _evidence(s, analysis, point, s.get(Artifact, point.artifact_id))
                saved = _write_relation(s, analysis, action, point, "has_business_point", ev, binding)
                if generation and generation.get("origin") == "model":
                    saved.manual_lock = False
                    s.get(Evidence, ev).evidence_kind = "inferred"
                    s.get(Evidence, ev).claim = "模型根据原文章节推断的控件知识关联"
                analysis.selection_version += 1
                s.flush()
                if (roles and generation and generation.get("citation_recovery")
                        and generation.get("scope_review") and generation.get("local_rebind")
                        and generation.get("origin") == "model"):
                    from .association_lectures import carry_recovered_lecture

                    carry_recovered_lecture(service, s, actor, pid, prior, point, saved, art.id, locator,
                                            roles, form.section_revision_ids)
                if generation and generation.get("increment"):
                    from .association_lectures import carry_unchanged_lecture

                    carry_unchanged_lecture(service, s, actor, pid, prior, point, saved, art.id,
                                            locator, roles, form.section_revision_ids)
                service.audit(s, actor, pid, "interactive.binding.save", saved.id)
                return {"binding_id": saved.id, "selection_version": analysis.selection_version}

            result = service.idem(
                s, actor, pid, "interactive.binding.save", key, {"expected": expected, **form.model_dump()}, write
            )
            current = s.get(Relation, result["binding_id"])
            if not current:
                raise missing()
            _require_edges(s, service, actor, pid, [current])
            return result

    def exclude(self, actor, pid, bid, form, expected):
        with self.service.db() as s:
            analysis, _ = draft(s, self.service, actor, pid, form.analysis_set_id)
            version(analysis.selection_version, expected)
            edge = s.get(Relation, bid)
            if (
                not edge
                or edge.analysis_set_id != analysis.id
                or not s.get(Revision, edge.from_revision_id).metadata_json.get("interactive_anchor")
            ):
                raise missing()
            _require_edges(s, self.service, actor, pid, [edge])
            version(edge.row_version, form.binding_version)
            edge.excluded = form.excluded
            analysis.selection_version += 1
            self.service.audit(s, actor, pid, "interactive.binding.exclude", bid)
            return {"selection_version": analysis.selection_version}


def install_interactive(app, service, actor, envelope):
    from .interactive_ai import install_interactive_ai

    install_interactive_ai(app, service, actor, envelope)
    shared = InteractiveKnowledgeService(service)
    prefix = "/api/v3/projects/{pid}/interactive"
    ActorDep = Annotated[Actor, Depends(actor)]

    @app.get(prefix + "/catalog", response_model=PrototypeEnvelope[InteractiveCatalog])
    @snapshot_read
    def catalog(
        pid: str, request: Request, a: ActorDep, analysis_set_id: str | None = None, release_id: str | None = None,
        separate_graph_material: bool = False,
        prototype_entry: Annotated[str | None, Query(max_length=100)] = None,
        page_ref: Annotated[str | None, Query(max_length=100)] = None,
        entry_binding: UUID | None = None,
    ):
        result = shared.catalog(
            a, pid, analysis_set_id, release_id,
            prototype_entry=prototype_entry if analysis_set_id and not release_id else None,
            page_ref=page_ref, entry_binding=str(entry_binding) if entry_binding else None,
        )
        if not separate_graph_material and result["graph_documents"]:
            # Previously installed Studio bundles need the full exact-lookup list.
            result["documents"] = sorted(
                [*result["documents"], *result["graph_documents"]], key=lambda row: row["name"],
            )
        return envelope(request, result)

    @app.get(prefix + "/packages/{package_id}/content", response_class=Response)
    def content(
        pid: str,
        package_id: str,
        request: Request,
        a: ActorDep,
        analysis_set_id: str | None = None,
        release_id: str | None = None,
        portal: Literal["shell", "resources", "packet", "entry"] | None = None,
        resource_ids: Annotated[str | None, Query(max_length=400, pattern=r"^[0-9]{1,5}(?:,[0-9]{1,5}){0,63}$")] = None,
        wire_br: bool = False,
        entry_route: Annotated[str | None, Query(max_length=1000)] = None,
    ):
        raw, digest = shared.verified_content(a, pid, package_id, analysis_set_id, release_id)
        headers = {
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "ETag": f'W/"{digest}"',
        }
        conditional = ",".join(request.headers.getlist("if-none-match"))
        if portal:
            parts = split_portal(raw)
            if parts:
                shell, resources, gzip_ids, startup = parts
                media = "application/octet-stream"
                if portal == "shell":
                    raw = shell
                else:
                    ids = startup.get(entry_route, ()) if portal == "entry" else sorted(
                        {int(i) for i in (resource_ids or "").split(",") if i}
                    )
                    if portal != "entry" and (not ids or not all(i in resources for i in ids)):
                        raise missing()
                    if portal in ("entry", "packet"):
                        rows = tuple((i, resources[i], i in gzip_ids) for i in ids)
                        if portal == "entry":
                            rows = ((ENTRY_SHELL, shell, False), *rows)
                        try:
                            headers["X-Content-SHA256"], raw = resource_packet(rows, wire_br)
                        except (ValueError, OSError, EOFError) as exc:
                            raise DomainError("VKS_PORTAL_PACKET_UNAVAILABLE", "原型资源需要使用兼容读取", 422) from exc
                        if wire_br:
                            media = "application/vnd.vks.portal-br"
                    else:
                        raw = json.dumps({i: resources[i] for i in ids}, separators=(",", ":")).encode()
                if portal not in ("entry", "packet"):
                    headers["X-Content-SHA256"] = sha(raw)
                # Entry packets contain decoded scripts. Follow-up packets can
                # be mostly compressed assets. Keep the Sites Brotli path intact.
                compressible = portal == "entry" and not wire_br and len(raw) >= 64 * 1024
                if compressible:
                    headers["Vary"] = "Accept-Encoding"
                if _matches_package_etag(conditional, digest):
                    return Response(status_code=304, headers=headers)
                if compressible and _accepts_gzip(request):
                    encoded = compressed_entry(raw)
                    if encoded is not None:
                        headers["Content-Encoding"] = "gzip"
                        raw = encoded
                return Response(raw, media_type=media, headers=headers)
            if portal != "shell":
                raise missing()
        if _matches_package_etag(conditional, digest):
            return Response(status_code=304, headers=headers)
        return Response(raw, media_type="application/octet-stream", headers=headers)

    @app.get(prefix + "/documents/{rid}", response_model=PrototypeEnvelope[InteractiveDocument])
    def document(
        pid: str,
        rid: str,
        request: Request,
        a: ActorDep,
        analysis_set_id: str | None = None,
        release_id: str | None = None,
        native: bool = True,
    ):
        return envelope(request, shared.document(a, pid, rid, analysis_set_id, release_id, native=native))

    @app.get(prefix + "/documents/{rid}/current-location", response_model=PrototypeEnvelope[DraftDocumentLocation])
    def current_document_location(
        pid: str,
        rid: UUID,
        request: Request,
        a: ActorDep,
        analysis_set_id: UUID,
        section_revision_id: UUID | None = None,
    ):
        return envelope(request, shared.current_document_location(
            a, pid, str(analysis_set_id), str(rid), str(section_revision_id) if section_revision_id else None,
        ))

    @app.get(prefix + "/bindings", response_model=PrototypeEnvelope[list[InteractiveBindingOutput]])
    def bindings(
        pid: str, request: Request, a: ActorDep, analysis_set_id: str | None = None, release_id: str | None = None,
        document_revision_id: UUID | None = None,
        binding_id: UUID | None = None, package_id: UUID | None = None,
        route: Annotated[str | None, Query(max_length=1000)] = None,
        frame_path: Annotated[str | None, Query(max_length=8192)] = None,
    ):
        page = None
        if any(value is not None for value in (package_id, route, frame_path)):
            if not package_id or binding_id or document_revision_id:
                raise DomainError("VKS_INVALID_INPUT", "请选择一个关联或原型页面", 422)
            try:
                target = DOMTarget.model_validate({
                    "route": route, "frame_path": json.loads(frame_path or ""),
                    "selector": "body", "label": "页面",
                })
            except ValueError:
                raise DomainError("VKS_INVALID_INPUT", "原型页面定位无效", 422) from None
            page = (str(package_id), target.route, target.frame_path)
        if binding_id and document_revision_id:
            raise DomainError("VKS_INVALID_INPUT", "请选择一个关联范围", 422)
        return envelope(request, shared.bindings(
            a, pid, analysis_set_id, release_id,
            document_revision_id=str(document_revision_id) if document_revision_id else None,
            binding_id=str(binding_id) if binding_id else None, prototype_page=page,
        ))

    @app.post(prefix + "/bindings", response_model=PrototypeEnvelope[InteractiveSaved])
    def save(
        pid: str,
        payload: InteractiveBinding,
        request: Request,
        a: ActorDep,
        if_match: Annotated[str, Header()],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        return envelope(request, shared.save(a, pid, payload, if_match, idempotency_key))

    @app.post(prefix + "/bindings/{bid}/exclude", response_model=PrototypeEnvelope[InteractiveSelection])
    def exclude(
        pid: str, bid: str, payload: Exclusion, request: Request, a: ActorDep, if_match: Annotated[str, Header()]
    ):
        return envelope(request, shared.exclude(a, pid, bid, payload, if_match))
