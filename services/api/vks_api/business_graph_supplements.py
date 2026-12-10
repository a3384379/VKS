"""Attach already saved Markdown to exact graph gaps as supplemental material."""

import os
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import PurePosixPath
from typing import Annotated
from unicodedata import normalize
from uuid import UUID

from fastapi import Depends, Request
from markdown_it import MarkdownIt
from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import defer

from packages.private_files import write_private_file

from .business_graph_contracts import (
    GraphDigest,
    GraphEvidence,
    GraphGapState,
    GraphKey,
    GraphRecord,
    GraphSupplementStatus,
)
from .business_graph_generation import GraphGenerator
from .business_graph_overview import gap_overview, project_gaps
from .business_graphs import MAX_GRAPH_BYTES, load_graph_file, missing
from .documents import parse_sections
from .graph_material import GRAPH_MATERIAL, GRAPH_MATERIAL_KEY, GRAPH_MATERIAL_NAME
from .inference_pipeline import READ_SESSION
from .materials import ActivateMaterials, MaterialService, MaterialTrash
from .models import Artifact, Entity, Release, Revision, Selection
from .prototype_contracts import PrototypeEnvelope
from .reading import artifact_policy, chunks
from .service import Actor, DomainError, canonical, sha

_MARKDOWN = MarkdownIt("commonmark")
_GRAPH = re.compile(r"模块键\s+`([a-z][a-z0-9_-]{0,95})`")
_VERSION_LABEL = r"(?:v[0-9]+|v5-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
_RELEASE = re.compile(rf"缺口清单\s+({_VERSION_LABEL})\s*[（(]([0-9a-fA-F-]{{36}})[）)]")
_MENU = re.compile(rf"({_VERSION_LABEL})\s+原型定位标识\s+`([0-9a-f]{{64}})`")
_NUMBER = re.compile(r"缺口编号\s+`([0-9a-f]{64})`")
_STATUS = re.compile(r"(项目闭环状态|处理结果)\s+\*\*(待验证|待补资料|已核实)\*\*")
_BASIS = re.compile(r"资料依据\s*·\s*(.{1,160})")
_TITLE = re.compile(r"缺口\s+[0-9]+\s*·\s*.+")
_RELEASE_NO = re.compile(r"v([0-9]+)")
_BINDING_UNAVAILABLE = "缺口无法关联，请确认每处缺口只有一份补充资料，并使用最新保存版本"
_COVERAGE_CHARS = 6400
_COVERAGE_INPUTS = 8
Filename = Annotated[str, Field(
    min_length=4, max_length=255, pattern=r"^[^/\\\x00-\x1f]+\.(?:[mM][dD]|[mM][aA][rR][kK][dD][oO][wW][nN])$",
)]
MAX_INLINE_BYTES = 6 * 1024 * 1024
MAX_INLINE_DOCUMENT = 2 * 1024 * 1024


class InlineGraphSupplementDocument(GraphRecord):
    filename: Filename
    markdown: str = Field(min_length=1, max_length=MAX_INLINE_DOCUMENT)


class InlineGraphSupplementRequest(GraphRecord):
    analysis_set_id: UUID
    documents: list[InlineGraphSupplementDocument] = Field(min_length=1, max_length=100)
    idempotency_key: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9._:-]+$")
    expected_selection_version: int | None = Field(default=None, ge=1)


class GraphSupplementImport(GraphRecord):
    source_release_id: UUID
    filenames: list[Filename] = Field(default_factory=list, max_length=128)
    document_ids: list[UUID] = Field(default_factory=list, max_length=128)
    material_package_id: UUID | None = None

    @model_validator(mode="after")
    def one_selection(self):
        if bool(self.filenames) == bool(self.document_ids):
            raise ValueError("传入 Markdown 文件名或文档 ID，二者只选一种")
        if self.material_package_id is not None and self.document_ids:
            raise ValueError("资料包定位仅与文件名同时使用")
        items = self.filenames or self.document_ids
        if len(set(items)) != len(items):
            raise ValueError("文件或文档不能重复")
        return self


class GraphSupplementRef(GraphRecord):
    graph_key: GraphKey
    gap_key: GraphDigest
    release_id: UUID
    manifest_sha256: GraphDigest
    page_ref: GraphDigest
    source_release_id: UUID
    document_id: UUID
    document_revision_id: UUID
    section_revision_id: UUID
    content_sha256: GraphDigest
    status: GraphSupplementStatus
    source_label: str | None = Field(default=None, max_length=160)


class GraphSupplementStore(GraphRecord):
    project_id: UUID
    links: list[GraphSupplementRef] = Field(max_length=2500)


class GraphGapCoverage(GraphRecord):
    fingerprint: GraphDigest
    source_manifest_sha256: GraphDigest
    source_root_hash: GraphDigest | None = None
    inputs: list[tuple[UUID, GraphDigest]] = Field(min_length=1, max_length=_COVERAGE_INPUTS)
    sufficient: bool
    reason: str = Field(min_length=1, max_length=600)
    quote: str = Field(default="", max_length=450)

    @property
    def status(self):
        return "已核实" if self.sufficient else "待补资料"


class GraphSupplementLink(GraphRecord):
    graph_key: GraphKey
    gap_key: GraphDigest
    target_key: GraphKey
    question: str
    release_id: UUID
    source_release_id: UUID
    source_release_no: str
    document_id: UUID
    document_revision_id: UUID
    section_revision_id: UUID
    document_label: str
    section_label: str
    status: GraphSupplementStatus
    source_label: str | None


class GraphSupplementSkipped(GraphRecord):
    filename: str
    reason: str


class GraphSupplementList(GraphRecord):
    links: list[GraphSupplementLink]


class GraphSupplementResult(GraphSupplementList):
    source_release_id: UUID
    source_release_no: str
    linked_files: int
    linked_gaps: int
    unmatched: list[GraphSupplementSkipped]


@dataclass(frozen=True)
class GraphSupplementTarget:
    release: Release
    graph_key: str
    page_ref: str
    gaps: Sequence[GraphGapState]
    gap_evidence: Mapping[str, Sequence[GraphEvidence]]


@dataclass(frozen=True)
class GraphCoverageWork:
    ref: GraphSupplementRef
    key: str
    question: str
    missing: str
    excerpts: tuple[str, ...]
    inputs: tuple[tuple[str, str], ...]
    source_manifest_sha256: str
    source_root_hash: str | None

    def model_input(self):
        return {"key": self.key, "question": self.question, "missing": self.missing, "excerpts": list(self.excerpts)}


def _fields(content, level):
    tokens = _MARKDOWN.parse(content.lstrip("\ufeff"))
    if (
        len(tokens) < 3
        or tokens[0].type != "heading_open"
        or tokens[0].tag != level
        or tokens[0].level != 0
    ):
        return None, []
    fields = []
    for i, token in enumerate(tokens[3:], start=3):
        if token.level == 0 and token.type == "heading_open":
            break
        if (
            token.level == 1 and token.type == "list_item_open"
            and i + 3 < len(tokens)
            and [row.type for row in tokens[i + 1 : i + 4]] == ["paragraph_open", "inline", "paragraph_close"]
        ):
            paragraph = tokens[i + 2].content.strip()
            if "\n" not in paragraph:
                fields.append(paragraph)
    return tokens[1].content.strip(), fields


def _exact(fields, matcher):
    matched = [found for value in fields if (found := matcher.fullmatch(value))]
    return matched[0] if len(matched) == 1 else None


def parse_manifest(content):
    title, fields = _fields(content, "h1")
    if not title or not title.endswith("VKS 图谱资料补充"):
        return None
    graph = _exact(fields, _GRAPH)
    release = _exact(fields, _RELEASE)
    menu = _exact(fields, _MENU)
    if not all((graph, release, menu)) or release[1] != menu[1]:
        return None
    try:
        return graph[1], UUID(release[2]), release[1], menu[2]
    except ValueError:
        return None


def parse_gap(content):
    title, fields = _fields(content, "h2")
    if not title or not _TITLE.fullmatch(title):
        return None
    number = _exact(fields, _NUMBER)
    status = _exact(fields, _STATUS)
    basis = _exact(fields, _BASIS)
    if not number:
        return None
    return number[1], status[2] if status else "待补资料", basis[1] if basis else None


def _basename(path):
    return PurePosixPath(path.replace("\\", "/")).name


def _key(ref):
    return ref.release_id, ref.graph_key, ref.gap_key


def _newer_version(active, source):
    current_no, incoming_no = (_RELEASE_NO.fullmatch(row.release_no) for row in (active, source))
    if current_no and incoming_no:
        return int(current_no[1]) > int(incoming_no[1])
    return active.created_at > source.created_at


def _inline_bytes(documents):
    files = []
    seen = set()
    total = 0
    for document in documents:
        name = normalize("NFC", document.filename)
        if name.casefold() in seen:
            raise DomainError("VKS_INVALID_INPUT", "同一批补充资料不能有同名文档", 422)
        seen.add(name.casefold())
        try:
            raw = document.markdown.encode("utf-8")
        except UnicodeEncodeError as error:
            raise DomainError("VKS_INVALID_INPUT", "补充正文包含无效 Unicode 字符", 422) from error
        if not document.markdown.strip() or "\x00" in document.markdown:
            raise DomainError("VKS_INVALID_INPUT", "补充正文必须是可读的 Markdown", 422)
        total += len(raw)
        if len(raw) > MAX_INLINE_DOCUMENT or total > MAX_INLINE_BYTES:
            raise DomainError("VKS_LIMIT_EXCEEDED", "补充正文单篇上限为 2 MiB，每批上限为 6 MiB", 413)
        files.append((name, raw))
    return sorted(files)


def _supplement_blocks(raw):
    text = raw.decode("utf-8-sig")
    lines = text.splitlines(keepends=True)
    sections = parse_sections(text, "图谱补充资料")
    manifest = parse_manifest(sections[0]["content"]) if sections else None
    if manifest is None:
        raise DomainError("VKS_INTEGRITY_ERROR", "图谱资料缺少有效的清单", 409)
    starts = [
        (section["startLine"] - 1, gap[0])
        for section in sections[1:] if (gap := parse_gap(section["content"]))
    ]
    first = starts[0][0] if starts else len(lines)
    blocks = {
        key: "".join(lines[start : starts[index + 1][0] if index + 1 < len(starts) else len(lines)]).strip()
        for index, (start, key) in enumerate(starts)
    }
    return manifest, "".join(lines[:first]).rstrip(), blocks


def match_gap_sections(previous, sections, matched):
    old = {gap[0]: revision for revision in previous if (gap := parse_gap(revision.content))}
    old_ids = {row.entity_id for row in old.values()}
    new = {index: gap[0] for index, row in enumerate(sections) if (gap := parse_gap(row["content"]))}
    matched = {
        index: row for index, row in matched.items() if index not in new and row.entity_id not in old_ids
    }
    matched.update({index: old[key] for index, key in new.items() if key in old})
    return matched


class GraphSupplements:
    def __init__(self, graphs):
        self.graphs = graphs
        self.service = graphs.links.service

    def _baseline_targets(self, s, actor, pid):
        @cache
        def resolve(baseline):
            # Project against the saved graph without overlays. Its gap keys and
            # menu refer to the immutable source the submission claims to use.
            context = READ_SESSION.set((self.service, s))
            try:
                _, release = self.graphs.reading.baseline(s, actor, pid, release_id=str(baseline), graph=True)
                overview = gap_overview(self.graphs, actor, pid, str(baseline), None, include_supplement_status=False)
                return release, {row.graph_key: row for row in overview.modules if row.has_graph}
            except DomainError as error:
                if error.status in (403, 404):
                    return None
                raise
            finally:
                READ_SESSION.reset(context)

        return resolve

    def _inline_preflight(self, s, actor, pid, files):
        baseline_targets = self._baseline_targets(s, actor, pid)
        skipped = {}
        prepared = {}
        counts = Counter()
        for filename, raw in files:
            sections = parse_sections(raw.decode("utf-8-sig"), PurePosixPath(filename).stem)
            manifest = parse_manifest(sections[0]["content"]) if sections else None
            if manifest is None:
                skipped[filename] = "缺少模块键、缺口清单版本或原型标识"
                continue
            graph_key, baseline, release_no, page_ref = manifest
            target = baseline_targets(baseline)
            module = target[1].get(graph_key) if target else None
            if module is None or (target[0].release_no, module.menu.page_ref) != (release_no, page_ref):
                skipped[filename] = "清单版本或原型标识与可读图谱不匹配"
                continue
            known_gaps = {gap.key for gap in module.gaps}
            revisions = [parse_gap(item["content"]) for item in sections[1:] if _TITLE.fullmatch(item["title"].strip())]
            if not revisions or any(item is None or item[0] not in known_gaps for item in revisions):
                skipped[filename] = "缺口章节缺少编号或与可读清单不匹配"
                continue
            keys = [(baseline, graph_key, item[0]) for item in revisions]
            counts.update(keys)
            prepared[filename] = (raw, keys)

        accepted = []
        for name, (raw, keys) in prepared.items():
            if any(counts[key] != 1 for key in keys):
                skipped[name] = "同一缺口存在多份或重复章节，请保留一份后重试"
            else:
                accepted.append((name, raw))
        return accepted, [{"filename": filename, "reason": reason} for filename, reason in skipped.items()]

    def bind_inline(self, actor, pid, form):
        from .integration_sync import bind_write_target
        from .materials import ROOT, MaterialEffective, root

        materials = MaterialService(self.service)
        aid = str(form.analysis_set_id)
        bind_write_target(aid)
        with self.service.db() as s:
            project = self.service.require(s, actor, pid, "knowledge:edit")
            for scope in ("source:import", "source:read", "trace:read"):
                self.service.require(s, actor, pid, scope)
            s.refresh(project, with_for_update=True)
            files = _inline_bytes(form.documents)
            version = form.expected_selection_version
            payload = {"analysis": aid, "selection_version": version, "entries": [(name, sha(raw)) for name, raw in files]}

            def commit_materials():
                analysis = materials._draft(s, actor, pid, aid)
                if version is not None:
                    self.service._version(analysis.selection_version, version)
                accepted, unmatched = self._inline_preflight(s, actor, pid, files)
                if not accepted:
                    raise DomainError("VKS_INVALID_INPUT", "未找到可关联的补充资料", 422, {"unmatched": unmatched})
                package_id = s.scalar(select(Entity.id).where(
                    Entity.project_id == pid, Entity.type == "page", Entity.stable_key == GRAPH_MATERIAL_KEY,
                ))
                current = s.get(Selection, (aid, package_id)) if package_id else None
                effective = s.get(MaterialEffective, (aid, package_id)) if package_id and not current else None
                base = root(s, pid, current.entity_revision_id if current else effective.revision_id) if current or effective else None
                saved_files = {}
                if base:
                    for row in self.graphs.reading.revision_rows(s, base.metadata_json[ROOT]["members"]):
                        path = row.metadata_json.get("material_path", "")
                        if row.metadata_json.get("material_purpose") == GRAPH_MATERIAL and path:
                            saved_files[path] = row.content.encode()
                targets, retained = [], []
                touched_paths = set()
                for filename, raw in accepted:
                    manifest, header, incoming = _supplement_blocks(raw)
                    graph_key, baseline, _, _ = manifest
                    path = f"graph-supplements/current/{baseline}/{graph_key}.md"
                    touched_paths.add(path)
                    blocks = {}
                    if path in saved_files:
                        previous, header, blocks = _supplement_blocks(saved_files[path])
                        if previous != manifest:
                            raise DomainError("VKS_STATE_CONFLICT", "补充资料的图谱范围已变化，请重新下载清单", 409)
                    for gap_key, body in incoming.items():
                        key = [str(baseline), graph_key, gap_key]
                        targets.append([*key, filename])
                        if blocks.get(gap_key) == body:
                            retained.append(key)
                    blocks.update(incoming)
                    saved_files[path] = ("\n\n".join([header, *blocks.values()]) + "\n").encode()
                staged = materials.stage_inline_documents(
                    s, actor, pid, analysis, GRAPH_MATERIAL_NAME, sorted(saved_files.items()), package_id=package_id,
                    original_files=accepted,
                )
                revision_id = staged["revision_id"]
                release = None
                name = f"{GRAPH_MATERIAL_NAME} · 修订 {revision_id}"
                if staged.get("unchanged"):
                    release = s.scalar(select(Release.id).where(
                        Release.project_id == pid, Release.change_note == name,
                        ~Release.id.in_(select(MaterialTrash.target_id).where(
                            MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
                        )),
                    ).order_by(Release.created_at.desc()).limit(1))
                else:
                    materials._activate(s, actor, pid, analysis, ActivateMaterials(
                        analysis_set_id=aid, revision_ids=[revision_id], prepared=True, auto_migrate=False,
                    ), analysis.selection_version, None)
                if release is None:
                    key = f"graph-material.{revision_id}.{analysis.selection_version}"
                    if self.service.catalogue_writes:
                        from .versioning.service import VersionService

                        named = VersionService(self.service).save_workspace(
                            actor, pid, {"analysis_set_id": aid, "name": name,
                                         "expected_selection_version": analysis.selection_version}, key, session=s,
                        )
                        release = named["release_id"]
                    else:
                        release = materials.checkpoint(
                            actor, pid, aid, name, key, expected_selection_version=analysis.selection_version, session=s,
                        )["id"]
                documents = [
                    row.entity_id for row in self.graphs.reading.revision_rows(s, root(s, pid, revision_id).metadata_json[ROOT]["members"])
                    if row.metadata_json.get("material_path") in touched_paths
                ]
                return {
                    "source_release_id": release, "document_ids": documents, "targets": targets,
                    "retained": retained, "unmatched": unmatched,
                }

            staged = self.service.idem(s, actor, pid, "graph.supplements.inline", form.idempotency_key, payload, commit_materials)

        # The graph overlay reads a committed snapshot. A retry reuses that
        # snapshot and cannot supersede a newer supplement linked in the meantime.
        result = self.bind(
            actor, pid, GraphSupplementImport.model_validate({
                key: value for key, value in staged.items() if key not in {"unmatched", "targets", "retained"}
            }),
            targets={(UUID(rid), graph, gap): filename for rid, graph, gap, filename in staged["targets"]}
            if "targets" in staged else None,
            retained={(UUID(rid), graph, gap) for rid, graph, gap in staged.get("retained", [])},
        )
        return result.model_copy(update={"unmatched": [
            *(GraphSupplementSkipped.model_validate(row) for row in staged["unmatched"]), *result.unmatched,
        ]})

    def _path(self, pid):
        return self.graphs.directory / "supplements" / f"{UUID(pid)}.json"

    def _store(self, pid):
        path = self._path(pid)
        stored = load_graph_file(path, GraphSupplementStore)
        if stored is not None and str(stored.project_id) == pid:
            return stored
        if path.exists():
            raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "无法读取现有补充资料关联", 503)
        return GraphSupplementStore(project_id=pid, links=[])

    def _graph(self, s, actor, pid, release_id, key):
        loaded = self.graphs._load(s, actor, pid, str(release_id), key, include_impacts=True)
        if loaded is None:
            return None
        analysis, release, choices, _, projection = loaded
        _, resolve_impact = self.graphs.reference_resolvers(s, actor, pid, analysis, release, choices)
        gaps = {gap.key: gap for gap in project_gaps(projection, resolve_impact)}
        return release, projection.graph.menu, gaps

    def _versions(self, s, actor, pid, choices, form):
        wanted = set(form.filenames)
        names = defaultdict(set)
        if form.document_ids:
            for document in form.document_ids:
                if revision := choices.get(str(document)):
                    names[str(document)].add(revision)
        else:
            query = (
                select(Revision.id, Revision.locator, Artifact.relative_path)
                .join(Entity, Entity.id == Revision.entity_id)
                .outerjoin(Artifact, Artifact.id == Revision.artifact_id)
                .where(Revision.project_id == pid, Entity.project_id == pid, Entity.type == "document")
            )
            if form.material_package_id is not None:
                query = query.where(Revision.metadata_json["material_package_id"].as_string() == str(form.material_package_id))
            for batch in chunks(choices.values()):
                for rid, locator, artifact_path in s.execute(query.where(Revision.id.in_(batch))):
                    paths = {path for path in ((locator or {}).get("path"), artifact_path) if isinstance(path, str)}
                    for name in {_basename(path) for path in paths} & wanted:
                        names[name].add(rid)
        visible = {
            row.id: (entity, row)
            for entity, row in self.graphs.links._rows(
                s, actor, pid, choices, types={"document"},
                revision_ids={rid for candidates in names.values() for rid in candidates},
            )
            if row.metadata_json.get("status") != "removed"
        }
        return {key: [visible[rid] for rid in ids if rid in visible] for key, ids in names.items()}

    def _sections(self, s, actor, pid, choices, entity, doc):
        ordered = self.graphs.links.documents._sections(s, entity, doc)
        visible = {
            row.id
            for _, row in self.graphs.links._rows(
                s, actor, pid, choices, types={"section"}, revision_ids={item.id for item in ordered}
            )
            if row.metadata_json.get("status") != "removed"
        }
        return ordered, visible

    @staticmethod
    def _unavailable_versions(s, pid, source_ids):
        return {
            target
            for ids in chunks(source_ids)
            for target in s.scalars(select(MaterialTrash.target_id).where(
                MaterialTrash.project_id == pid,
                MaterialTrash.kind.in_(("version", "purged_version")), MaterialTrash.target_id.in_(ids),
            ))
        }

    @staticmethod
    def _match_targets(refs, targets):
        selected = {
            (target.release.id, target.graph_key): (
                target.release.manifest_sha256, target.page_ref,
                {gap.key: (gap, target.gap_evidence[gap.key]) for gap in target.gaps},
            )
            for target in targets
        }
        for ref in refs:
            match = selected.get((str(ref.release_id), ref.graph_key))
            if match and match[:2] == (ref.manifest_sha256, ref.page_ref) and ref.gap_key in match[2]:
                gap, evidence = match[2][ref.gap_key]
                yield ref, gap, evidence

    def _source_choices(self, s, actor, pid, release_id):
        release = s.get(Release, release_id)
        if release and release.project_id == pid and release.storage_format == "state_root":
            from .versioning.export import release_projection

            compiled, choices, _ = release_projection(self.service, s, actor, pid, release, include_graphs=False)
            compiled.created_at = release.created_at
            return compiled, choices
        reading = self.graphs.reading
        analysis, release = reading.baseline(s, actor, pid, release_id=release_id)
        choices, _ = reading.selections(s, analysis, release)
        return release, choices

    def _source_revision_choices(self, s, actor, pid, release_id, refs):
        release = s.get(Release, release_id, options=(defer(Release.manifest_json),))
        facts = s.info.get("vks_graph_read_facts")
        if release and release.project_id == pid and release.storage_format == "legacy_manifest" and facts:
            reading = self.graphs.reading
            analysis, release = reading.baseline(s, actor, pid, release_id=release_id)
            revision_ids = {str(key) for ref in refs for key in (ref.document_revision_id, ref.section_revision_id)}
            revisions = reading.revision_rows(s, revision_ids, metadata_only=True)
            return release, facts.manifest_selections(
                s, release, (row.entity_id for row in revisions if row.project_id == pid),
                lambda: reading.selections(s, analysis, release)[0],
            )
        if not release or release.project_id != pid or release.storage_format != "state_root":
            return self._source_choices(s, actor, pid, release_id)
        from .versioning.service import VersionService
        from .versioning.state_tree import StateTree

        versions = VersionService(self.service)
        versions.authorize_read_scope(s, actor, pid, release_id)
        release = versions._named(s, pid, release_id)
        revision_ids = {
            str(revision) for ref in refs for revision in (ref.document_revision_id, ref.section_revision_id)
        }
        revisions = self.graphs.reading.revision_rows(s, revision_ids, metadata_only=True)
        tree = StateTree(self.service.objects, s)
        from .graph_read_facts import selections_for

        return release, selections_for(tree, pid, release.root_hash, [row.entity_id for row in revisions])

    def _visible_sources(self, s, actor, pid, references):
        by_release = defaultdict(list)
        for ref in references:
            by_release[str(ref.source_release_id)].append(ref)
        unavailable = self._unavailable_versions(s, pid, by_release)
        sources = {}
        document_reader = self.graphs.links.documents
        for source_id, refs in by_release.items():
            if source_id in unavailable:
                continue
            try:
                release, choices = self._source_revision_choices(s, actor, pid, source_id, refs)
            except DomainError as error:
                if error.status in (403, 404) or error.code == "VKS_INTEGRITY_ERROR":
                    continue
                raise
            by_document = defaultdict(set)
            for ref in refs:
                by_document[str(ref.document_revision_id)].add(str(ref.section_revision_id))
            docs = {
                row.id: (entity, row)
                for entity, row in self.graphs.links._rows(
                    s, actor, pid, choices, types={"document"}, revision_ids=by_document,
                )
                if row.metadata_json.get("status") != "removed"
            }
            document_reader.prefetch_section_members(s, docs.values())
            members = {}
            for rid, (entity, doc) in docs.items():
                try:
                    members[rid] = document_reader.section_members(s, entity, doc, by_document[rid])
                except DomainError as error:
                    if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                        raise
            section_ids = {section_id for ordered in members.values() for section_id in ordered}
            if not section_ids:
                continue
            sections = {
                row.id: row
                for _, row in self.graphs.links._rows(
                    s, actor, pid, choices, types={"section"}, revision_ids=section_ids,
                )
                if row.metadata_json.get("status") != "removed"
            }
            for ref in refs:
                rid, sid = str(ref.document_revision_id), str(ref.section_revision_id)
                if sid not in members.get(rid, ()) or sid not in sections:
                    continue
                doc, section = docs[rid][1], sections[sid]
                if doc.entity_id == str(ref.document_id) and section.content_sha256 == ref.content_sha256:
                    sources[_key(ref)] = (release, doc, section)
        return sources

    def _coverage_path(self, pid, ref):
        binding = sha(canonical(ref.model_dump(mode="json")))
        return self.graphs.directory / "supplement-coverage" / str(UUID(pid)) / f"{binding}.json"

    @staticmethod
    def _coverage_fingerprint(ref, source_digest, gap, evidence, inputs, excerpts):
        return sha(canonical([
            ref.model_dump(mode="json"), source_digest, gap.question, gap.missing_evidence,
            [row.model_dump(mode="json") for row in evidence], inputs, excerpts,
        ]))

    def _saved_coverage(self, pid, ref, release):
        result = load_graph_file(self._coverage_path(pid, ref), GraphGapCoverage)
        if not result:
            return None
        root = getattr(release, "root_hash", None)
        if root:
            # Legacy receipts used a digest of the compatibility manifest for
            # this immutable release ID. Recheck their exact inputs and question
            # below. New receipts also bind directly to the verified state root.
            return result if result.source_root_hash in (None, root) else None
        return result if result.source_manifest_sha256 == release.manifest_sha256 else None

    def _coverage(self, s, actor, pid, ref, source, gap, evidence, *, allowed_sections=None, saved=None):
        release, doc, _ = source
        result = saved if saved is not None else self._saved_coverage(pid, ref, release)
        if result is None:
            return None
        # The source release freezes the cited document and its ordered sections.
        # Rebuild the fingerprint from the current question/evidence and only the
        # recorded inputs, avoiding a full document scan on each status read.
        inputs, excerpts = [], []
        remaining = _COVERAGE_CHARS
        for stored_id, digest in result.inputs:
            sid = str(stored_id)
            if allowed_sections is not None and (doc.id, sid) not in allowed_sections:
                return None
            section = s.get(Revision, sid)
            if (
                not section or section.artifact_id != doc.artifact_id or section.content_sha256 != digest
                or section.metadata_json.get("status") == "removed"
                or not self.service._visible_revision(s, actor, pid, section)
            ):
                return None
            excerpt = self._model_excerpt(section)[:remaining]
            if not excerpt:
                return None
            inputs.append((sid, digest))
            excerpts.append(excerpt)
            remaining -= len(excerpt)
        fingerprint = self._coverage_fingerprint(ref, result.source_manifest_sha256, gap, evidence, inputs, excerpts)
        return result if result.fingerprint == fingerprint else None

    @staticmethod
    def _may_send(s, pid, revision, allow_source):
        artifact = s.get(Artifact, revision.artifact_id) if revision and revision.artifact_id else None
        if not artifact or artifact.project_id != pid or artifact.sensitivity == "confidential":
            return False
        policy = artifact_policy(s, artifact)
        return (
            (allow_source or not policy.get("requires_source_read"))
            and policy.get("allow_external") is not False
            and policy.get("allow_platform_llm") is not False
        )

    @staticmethod
    def _gap_sections(ordered, anchor):
        at = next((i for i, section in enumerate(ordered) if section.id == anchor.id), None)
        if at is None:
            return
        yield anchor
        anchor_path = anchor.metadata_json.get("heading_path", [])
        if anchor_path:
            for section in ordered[at + 1:]:
                path = section.metadata_json.get("heading_path", [])
                if len(path) <= len(anchor_path) or path[:len(anchor_path)] != anchor_path:
                    break
                yield section

    @staticmethod
    def _model_excerpt(section):
        body = []
        for line in section.content.splitlines():
            field = line.strip().removeprefix("- ")
            if any(pattern.fullmatch(field) for pattern in (_NUMBER, _STATUS, _BASIS)):
                continue
            if re.fullmatch(r'<a id="gap-[a-f0-9]{64}"></a>', field):
                continue
            body.append(line)
        # A Markdown heading and form fields do not answer the question.
        if not any(line.strip() and not line.lstrip().startswith(("#", "- 关联位置 ", "- 目标 ")) for line in body):
            return ""
        return "\n".join(body).strip()

    def _coverage_items(self, s, actor, pid, refs, allow_source):
        graphs = {}
        documents = {}

        def visible_refs():
            for batch in chunks(refs, 16):
                sources = self._visible_sources(s, actor, pid, batch)
                for ref in batch:
                    if (source := sources.get(_key(ref))) is not None:
                        yield ref, source

        for ref, (release, doc, anchor) in visible_refs():
            key = (ref.release_id, ref.graph_key)
            if key not in graphs:
                graphs[key] = self._graph(s, actor, pid, *key)
            target = graphs[key]
            if target is None:
                continue
            saved, menu, gaps = target
            if (saved.manifest_sha256, menu.page_ref) != (ref.manifest_sha256, ref.page_ref):
                continue
            gap = gaps.get(ref.gap_key)
            if gap is None:
                continue
            # These saved references are also the provenance of the question
            # and its expected missing information sent in the model request.
            if not all(
                self._may_send(s, pid, s.get(Revision, str(rid)), allow_source)
                for e in gap.evidence for rid in (e.document_revision_id, e.section_revision_id)
            ):
                continue
            if not self._may_send(s, pid, doc, allow_source):
                continue
            document_key = (release.id, doc.id)
            if document_key not in documents:
                analysis, compiled = self.graphs.reading.baseline(s, actor, pid, release_id=release.id, graph=True)
                choices, _ = self.graphs.reading.selections(s, analysis, compiled)
                try:
                    documents[document_key] = self._sections(s, actor, pid, choices, s.get(Entity, doc.entity_id), doc)
                except DomainError as error:
                    if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                        raise
                    documents[document_key] = ([], set())
            ordered, visible = documents[document_key]
            excerpts, inputs = [], []
            remaining = _COVERAGE_CHARS
            for section in self._gap_sections(ordered, anchor):
                if section.id not in visible or not self._may_send(s, pid, section, allow_source):
                    continue
                if excerpt := self._model_excerpt(section)[:remaining]:
                    excerpts.append(excerpt)
                    inputs.append((section.id, section.content_sha256))
                    remaining -= len(excerpt)
                    if not remaining or len(inputs) >= _COVERAGE_INPUTS:
                        break
            if excerpts:
                saved = self._saved_coverage(pid, ref, release)
                if saved and saved.fingerprint == self._coverage_fingerprint(
                    ref, saved.source_manifest_sha256, gap, gap.evidence, inputs, excerpts,
                ) and [
                    (str(sid), digest) for sid, digest in saved.inputs
                ] == inputs:
                    continue
                root = getattr(release, "root_hash", None)
                source_digest = root or release.manifest_sha256
                fingerprint = self._coverage_fingerprint(ref, source_digest, gap, gap.evidence, inputs, excerpts)
                yield GraphCoverageWork(
                    ref, fingerprint, gap.question, gap.missing_evidence, tuple(excerpts), tuple(inputs),
                    source_digest, root,
                )

    def coverage_work(
        self, actor, pid, *, release_id=None, analysis_set_id=None, graph_key=None, source_release_id=None,
        limit=4, allow_source=False,
    ):
        with self.graphs.reading.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            if release_id and analysis_set_id:
                raise DomainError("VKS_INVALID_INPUT", "请选择一个图谱保存版本或当前资料", 422)
            scope = None
            if analysis_set_id:
                token = READ_SESSION.set((self.service, s))
                try:
                    overview = gap_overview(self.graphs, actor, pid, None, str(analysis_set_id), include_supplement_status=False)
                    scope = {
                        (row.source_release_id or row.release_id, row.graph_key)
                        for row in overview.modules if row.has_graph
                    }
                finally:
                    READ_SESSION.reset(token)
            refs = [
                ref for ref in self._store(pid).links
                if ref.status != "已核实"
                and (not release_id or str(ref.release_id) == str(release_id))
                and (not source_release_id or str(ref.source_release_id) == str(source_release_id))
                and (not graph_key or ref.graph_key == graph_key)
                and (scope is None or (ref.release_id, ref.graph_key) in scope)
            ]
            work = []
            for item in self._coverage_items(s, actor, pid, refs, allow_source):
                work.append(item)
                if len(work) >= limit:
                    return work
            return work

    def _current_work(self, s, actor, pid, work, allow_source):
        self.service.require(s, actor, pid, "knowledge:edit")
        requested = {_key(item.ref): item.key for item in work}
        active = [ref for ref in self._store(pid).links if _key(ref) in requested and ref.status != "已核实"]
        return [
            item for item in self._coverage_items(s, actor, pid, active, allow_source)
            if item.key == requested[_key(item.ref)]
        ]

    def preflight_coverage(self, actor, pid, work, *, allow_source=False):
        with self.graphs.reading.db() as s:
            return len(self._current_work(s, actor, pid, work, allow_source)) == len(work)

    def save_coverage(self, actor, pid, work, decisions, *, allow_source=False):
        with GraphGenerator(self.graphs)._write_session(pid) as s:
            proposals = []
            for item in self._current_work(s, actor, pid, work, allow_source):
                if item.key not in decisions:
                    continue
                decision = decisions[item.key]
                if not isinstance(decision, dict):
                    decision = decision.model_dump()
                receipt = GraphGapCoverage(
                    **decision, fingerprint=item.key, inputs=list(item.inputs),
                    source_manifest_sha256=item.source_manifest_sha256, source_root_hash=item.source_root_hash,
                )
                if receipt.sufficient and (not receipt.quote.strip() or not any(
                    receipt.quote in text for text in item.excerpts
                )):
                    continue
                proposals.append((self._coverage_path(pid, item.ref), receipt))
            try:
                for path, receipt in proposals:
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    write_private_file(path, receipt.model_dump_json().encode())
            except OSError as error:
                raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "资料分析结果暂时无法保存", 503) from error
            return len(proposals)

    def apply_statuses(self, s, actor, pid, targets, *, allowed_sections=None, equivalent_sections=None):
        try:
            store = self._store(pid)
        except DomainError as error:
            if error.code == "VKS_DEPENDENCY_UNAVAILABLE":
                return
            raise
        matches = [
            (ref, gap, evidence) for ref, gap, evidence in self._match_targets(store.links, targets)
            if allowed_sections is None or equivalent_sections is not None
            or (str(ref.document_revision_id), str(ref.section_revision_id)) in allowed_sections
        ]
        visible = self._visible_sources(s, actor, pid, (ref for ref, _, _ in matches))
        scoped_matches = []
        for ref, gap, evidence in matches:
            source = visible.get(_key(ref))
            if source is None:
                continue
            permitted = allowed_sections
            did, sid = str(ref.document_revision_id), str(ref.section_revision_id)
            if permitted is not None and (did, sid) not in permitted:
                shared = equivalent_sections(source[0].id, did) if equivalent_sections is not None else ()
                if sid not in shared:
                    continue
                permitted = allowed_sections | {(did, section_id) for section_id in shared}
            saved = self._saved_coverage(pid, ref, source[0])
            scoped_matches.append((ref, gap, evidence, source, permitted, saved))
        self.graphs.reading.revision_rows(s, {
            str(sid)
            for _, _, _, (_, doc, _), permitted, saved in scoped_matches if saved
            for sid, _ in saved.inputs
            if permitted is None or (doc.id, str(sid)) in permitted
        })
        overlays = {}
        for ref, gap, evidence, source, permitted, saved in scoped_matches:
            assessment = self._coverage(
                s, actor, pid, ref, source, gap, evidence, allowed_sections=permitted, saved=saved,
            ) if saved else None
            overlays[_key(ref)] = (gap, ref.status, assessment)
        # Projections share their gap objects with the rendered response.
        # Validate all fingerprints before replacing any original gap wording.
        for gap, status, assessment in overlays.values():
            gap.status = assessment.status if assessment else status
            if assessment and not assessment.sufficient:
                gap.missing_evidence = assessment.reason

    def generation_sections(self, s, actor, pid, graph_key, target, chapters):
        """Prioritize exact linked chapters within the already approved model corpus."""
        approved = {(row["document_revision_id"], row["revision_id"]) for row in chapters}
        refs = [ref for ref in self._store(pid).links if ref.graph_key == graph_key and (
            str(ref.document_revision_id), str(ref.section_revision_id)
        ) in approved]
        targets = []
        for release_id in dict.fromkeys(ref.release_id for ref in refs):
            graph = self._graph(s, actor, pid, release_id, graph_key)
            if graph is None:
                continue
            release, menu, gaps = graph
            if menu.package_key != target.menu.package_key:
                continue
            if menu.page_ref != target.menu.page_ref:
                analysis, _ = self.graphs.reading.baseline(s, actor, pid, release_id=release.id, graph=True)
                choices, _ = self.graphs.reading.selections(s, analysis, release)
                old_page = self.graphs._menu_page(s, actor, pid, choices, menu)
                if old_page is None or not self.graphs._same_menu_slot(target.page, old_page):
                    continue
            targets.append(GraphSupplementTarget(
                release, graph_key, menu.page_ref, list(gaps.values()),
                {key: gap.evidence for key, gap in gaps.items()},
            ))
        matches = list(self._match_targets(refs, targets))
        visible = self._visible_sources(s, actor, pid, (ref for ref, _, _ in matches))
        groups = []
        documents = {}
        for ref, gap, evidence in matches:
            if (source := visible.get(_key(ref))) is None:
                continue
            _, doc, anchor = source
            if doc.id not in documents:
                documents[doc.id] = self.graphs.links.documents._sections(s, s.get(Entity, doc.entity_id), doc)
            children = [
                section.id for section in self._gap_sections(documents[doc.id], anchor)
                if section.id != anchor.id and (doc.id, section.id) in approved
            ]
            assessment = self._coverage(s, actor, pid, ref, source, gap, evidence, allowed_sections=approved)
            status = assessment.status if assessment else ref.status
            groups.append(([*children, anchor.id], {"gap": anchor.name, "status": status}))
        result = {}
        # Prefer the first substantive chapter of every gap before metadata and
        # deeper subsections consume the finite prompt budget.
        for position in range(max((len(ids) for ids, _ in groups), default=0)):
            for ids, status in groups:
                if position < len(ids):
                    result.setdefault(ids[position], status)
        return result

    @staticmethod
    def _link(ref, source_release, doc, section, gap, *, status=None):
        return GraphSupplementLink(
            graph_key=ref.graph_key,
            gap_key=ref.gap_key,
            target_key=gap.target_key,
            question=gap.question,
            release_id=ref.release_id,
            source_release_id=ref.source_release_id,
            source_release_no=source_release.release_no,
            document_id=ref.document_id,
            document_revision_id=ref.document_revision_id,
            section_revision_id=ref.section_revision_id,
            document_label=doc.name,
            section_label=section.name,
            status=status or ref.status,
            source_label=ref.source_label,
        )

    def bind(self, actor, pid, form, *, targets=None, retained=frozenset()):
        with GraphGenerator(self.graphs)._write_session(pid) as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            # Binding outcomes depend on the current evidence, including private
            # sources and traces. Require both read scopes before evaluating it.
            self.service.require(s, actor, pid, "source:read")
            self.service.require(s, actor, pid, "trace:read")
            if self._unavailable_versions(s, pid, [str(form.source_release_id)]):
                raise DomainError("VKS_NOT_FOUND", "未找到可读取的补充资料保存版本", 404)
            source_release, choices = self._source_choices(s, actor, pid, str(form.source_release_id))
            requested = form.filenames or [str(uid) for uid in form.document_ids]
            versions = self._versions(s, actor, pid, choices, form)
            stored, proposed, skipped = self._store(pid), [], defaultdict(list)

            baseline_context = self._baseline_targets(s, actor, pid)

            def skip(filename, reason):
                skipped[filename].append(reason)

            for filename in requested:
                documents = versions.get(filename, [])
                if len(documents) != 1:
                    skip(filename, "保存版本内找不到唯一可读文档，请核对导入文件")
                    continue
                entity, doc = documents[0]
                try:
                    sections, visible = self._sections(s, actor, pid, choices, entity, doc)
                except DomainError as error:
                    if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                        raise
                    skip(filename, "文档章节无法准确定位，请核对文件并重新导入")
                    continue
                manifest = parse_manifest(sections[0].content) if sections and sections[0].id in visible else None
                if manifest is None:
                    skip(filename, "缺少模块键、缺口清单版本或原型标识，请选择模块补充 Markdown")
                    continue
                key, baseline, number, expected_page = manifest
                target = baseline_context(baseline)
                module = target[1].get(key) if target else None
                if module is None or (target[0].release_no, module.menu.page_ref) != (number, expected_page):
                    skip(filename, "清单版本或原型标识与可读图谱不匹配")
                    continue
                base_release = target[0]
                gaps = {gap.key: gap for gap in module.gaps}
                added = 0
                invalid = 0
                for section in sections[1:]:
                    if section.id not in visible or not _TITLE.fullmatch(section.name.strip()):
                        continue
                    fields = parse_gap(section.content)
                    if fields is None or fields[0] not in gaps:
                        invalid += 1
                        continue
                    gap_key, status, basis = fields
                    identity = (baseline, key, gap_key)
                    if targets is not None and identity not in targets:
                        continue
                    ref = GraphSupplementRef(
                        graph_key=key, gap_key=gap_key, release_id=baseline,
                        manifest_sha256=base_release.manifest_sha256, page_ref=expected_page,
                        source_release_id=source_release.id, document_id=entity.id,
                        document_revision_id=doc.id, section_revision_id=section.id,
                        content_sha256=section.content_sha256,
                        status="待补资料" if status == "已核实" else status, source_label=basis,
                    )
                    proposed.append((targets[identity] if targets else filename, ref,
                                     self._link(ref, source_release, doc, section, gaps[gap_key])))
                    added += 1
                if invalid:
                    skip(filename, f"{invalid} 个缺口章节缺少编号或与可读清单不匹配")
                elif not added:
                    skip(filename, "没有找到与可读清单匹配的缺口章节")

            duplicates = Counter(_key(ref) for _, ref, _ in proposed)
            merged = {_key(ref): ref for ref in stored.links}
            previous_ids = {
                str(previous.source_release_id)
                for _, ref, _ in proposed
                if duplicates[_key(ref)] == 1
                and (previous := merged.get(_key(ref))) is not None
                and previous.source_release_id != ref.source_release_id
            }
            # A newer source can replace an archived binding while the previous
            # release's immutable identity and precedence remain known.
            previous_releases = {
                row.id: row
                for ids in chunks(previous_ids)
                for row in s.execute(select(Release.id, Release.release_no, Release.created_at).where(
                    Release.project_id == pid, Release.id.in_(ids),
                ))
            }
            unavailable = self._unavailable_versions(s, pid, previous_ids)
            accepted = []
            for filename, ref, dto in proposed:
                identity = _key(ref)
                previous = merged.get(identity)
                active = previous_releases.get(str(previous.source_release_id)) if previous else None
                if (identity in retained and previous and active and active.id not in unavailable
                        and previous.document_id == ref.document_id
                        and previous.content_sha256 == ref.content_sha256):
                    accepted.append((filename, dto.model_copy(update={
                        "source_release_id": previous.source_release_id, "source_release_no": active.release_no,
                        "document_revision_id": previous.document_revision_id,
                        "section_revision_id": previous.section_revision_id, "status": previous.status,
                    })))
                    continue
                # Each saved source binds one exact section per gap. A later
                # write must pin a strictly newer version, even after a retry.
                newer = active is not None and _newer_version(source_release, active)
                same = previous is not None and previous.model_dump(exclude={"status"}) == ref.model_dump(
                    exclude={"status"},
                )
                if duplicates[identity] != 1 or (previous is not None and not same and not newer):
                    if _BINDING_UNAVAILABLE not in skipped[filename]:
                        skip(filename, _BINDING_UNAVAILABLE)
                    continue
                accepted.append((filename, dto.model_copy(update={"status": previous.status}) if same else dto))
                merged[identity] = previous if same else ref
            if accepted:
                path = self._path(pid)
                changed = list(merged.values())
                if changed != stored.links:
                    raw = stored.model_copy(update={"links": changed}).model_dump_json().encode()
                    if len(changed) > 2500 or len(raw) > MAX_GRAPH_BYTES:
                        raise DomainError("VKS_LIMIT_EXCEEDED", "项目的补充资料关联超过保存上限", 413)
                    try:
                        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        write_private_file(path, raw)
                    except OSError as error:
                        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "补充资料关联暂时无法保存", 503) from error
            if accepted and os.getenv("VKS_GRAPH_EVOLUTION_RUNS", "1") != "0":
                from .graph_auto_evolution import queue
                from .versioning.commits import working_analysis

                if active := working_analysis(s, pid):
                    queue(self.service, s, actor, pid, active.id, source="supplement",
                          source_release_id=source_release.id,
                          revision_ids=[dto.document_revision_id for _, dto in accepted], key=sha(canonical([
                              "graph-supplement", source_release.id,
                              sorted((dto.graph_key, dto.gap_key, str(dto.section_revision_id)) for _, dto in accepted),
                          ])))
            return GraphSupplementResult(
                source_release_id=source_release.id,
                source_release_no=source_release.release_no,
                linked_files=len({filename for filename, _ in accepted}),
                linked_gaps=len(accepted),
                unmatched=[
                    GraphSupplementSkipped(filename=filename, reason="。".join(skipped[filename]))
                    for filename in requested if filename in skipped
                ],
                links=[dto for _, dto in accepted],
            )

    def read(self, actor, pid, release_id, key):
        with self.graphs.reading.db() as s:
            target = self._graph(s, actor, pid, release_id, key)
            if target is None:
                raise missing()
            release, menu, gaps = target
            refs = [ref for ref in self._store(pid).links if (ref.release_id, ref.graph_key) == (release_id, key)]
            graph_target = GraphSupplementTarget(
                release, key, menu.page_ref, list(gaps.values()), {key: gap.evidence for key, gap in gaps.items()},
            )
            matches = list(self._match_targets(refs, [graph_target]))
            visible = self._visible_sources(s, actor, pid, (ref for ref, _, _ in matches))
            links = []
            for ref, gap, evidence in matches:
                if (source := visible.get(_key(ref))) is None:
                    continue
                assessment = self._coverage(s, actor, pid, ref, source, gap, evidence)
                status = assessment.status if assessment else ref.status
                links.append(self._link(ref, *source, gap, status=status))
            return GraphSupplementList(links=links)


def install_graph_supplements(app, graphs, actor, envelope):
    supplements = GraphSupplements(graphs)
    prefix = "/api/v3/projects/{pid}/business-graphs"
    ActorDep = Annotated[Actor, Depends(actor)]

    @app.post(prefix + "/supplements", response_model=PrototypeEnvelope[GraphSupplementResult])
    def bind_graph_supplements(pid: UUID, form: GraphSupplementImport, request: Request, a: ActorDep):
        return envelope(request, supplements.bind(a, str(pid), form))

    @app.post(prefix + "/supplements/inline", response_model=PrototypeEnvelope[GraphSupplementResult])
    def import_inline_graph_supplements(pid: UUID, form: InlineGraphSupplementRequest, request: Request, a: ActorDep):
        return envelope(request, supplements.bind_inline(a, str(pid), form))

    @app.get(prefix + "/{graph_key}/supplements", response_model=PrototypeEnvelope[GraphSupplementList])
    def get_graph_supplements(pid: UUID, graph_key: GraphKey, release_id: UUID, request: Request, a: ActorDep):
        return envelope(request, supplements.read(a, str(pid), release_id, graph_key))
