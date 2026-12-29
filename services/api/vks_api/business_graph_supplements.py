"""Attach already saved Markdown to exact graph gaps as supplemental material."""

import os
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from functools import cache
from pathlib import PurePosixPath
from typing import Annotated
from unicodedata import normalize
from uuid import UUID

from fastapi import Depends, Request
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
from .business_graph_generation import GraphGenerator, review_contexts
from .business_graph_overview import gap_overview, project_gaps
from .business_graphs import MAX_GRAPH_BYTES, BusinessGraphProjection, load_graph_file, missing
from .documents import _BLOCKS, parse_sections
from .graph_material import GRAPH_MATERIAL, GRAPH_MATERIAL_KEY, GRAPH_MATERIAL_NAME
from .graph_parse_cache import ParseCache
from .inference_pipeline import READ_SESSION
from .materials import ActivateMaterials, MaterialService, MaterialTrash
from .models import Artifact, Entity, Release, Revision, Selection, document_structure
from .prototype_contracts import PrototypeEnvelope
from .reading import chunks, permits_project_model
from .service import Actor, DomainError, canonical, sha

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


class BindingRepair(GraphRecord):
    analysis_set_id: UUID
    expected_plan: GraphDigest | None = None


class BindingReport(GraphRecord):
    plan: GraphDigest
    applied: bool
    relocated: list[GraphDigest]
    unresolved: list[GraphDigest]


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
    workspace_graph: tuple | None = None
    projection: BusinessGraphProjection | None = None


def _authorized_targets(scopes, visible):
    """The target includes conditions on incident paths, not just the gap's own evidence."""
    return {key: context for key, (context, inputs) in scopes.items()
            if context and all(name in visible for name in inputs)}


def _coverage_status(ref, assessment):
    # A legacy declaration by itself cannot establish an answer.
    if assessment:
        return assessment.status
    return "待补资料" if ref.status == "已核实" else ref.status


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
    target: dict
    context_only: tuple[str, ...] = ()

    def model_input(self):
        item = {"key": self.key, "question": self.question, "missing": self.missing,
                "target": self.target, "excerpts": list(self.excerpts)}
        if self.context_only:
            item["context_only"] = list(self.context_only)
        return item


def usable_quote(quote, excerpts, restricted):
    matches = [f"C{i}" for i, text in enumerate(excerpts, 1) if quote in text]
    return bool(quote.strip() and len(matches) == 1 and matches[0] not in restricted
                and sum(text.count(quote) for text in excerpts) == 1)


def supported_answer(question, missing, quote, excerpts, restricted, *, target=None):
    from .graph_gap_rules import rejection
    from .graph_review_citations import proof_passages

    if not usable_quote(quote, excerpts, restricted):
        return False
    passages = proof_passages({"excerpts": excerpts, "context_only": restricted})
    return not rejection(question, [quote], missing=missing, target=target, passages=passages)


def _fields(content, level):
    tokens = _BLOCKS.parse(content.lstrip("\ufeff"))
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


_gap_syntax = ParseCache(384, 256 * 1024)


def parse_gap(content):
    # The exact field is mandatory, even for pending gaps.
    if "缺口编号" not in content:
        return None
    if len(content) <= 4096:
        parsed = _gap_syntax.get(content)
        if parsed is not None:
            return parsed
    title, fields = _fields(content, "h2")
    if not title or not _TITLE.fullmatch(title):
        return None
    number = _exact(fields, _NUMBER)
    status = _exact(fields, _STATUS)
    basis = _exact(fields, _BASIS)
    if not number:
        return None
    result = number[1], status[2] if status else "待补资料", basis[1] if basis else None
    return _gap_syntax.remember(content, result, len(content)) if len(content) <= 4096 else result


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

    @staticmethod
    def _scopes(graph, record, *, context_sink=None):
        from .business_graph_generation import track_gaps
        from .business_graphs import graph_gap_key

        keys = Counter(graph_gap_key(graph.graph_key, gap) for gap in graph.gaps)
        if any(n > 1 for n in keys.values()):
            # Legacy duplicate rows remain readable but cannot authorize an attachment.
            return {}
        identities = track_gaps(graph, graph, record)
        frequency = Counter(identities.values())
        contexts = review_contexts(graph)
        if context_sink is not None:
            context_sink.update(contexts)
        return {
            key: (identities[key], graph.menu.package_key, graph.menu.page_ref, context)
            for key, (context, _) in contexts.items() if identities.get(key) and frequency[identities[key]] == 1
        }

    def _workspace_scopes(self, s, pid, graph, record, *, context_sink=None):
        # The progress outline deliberately omits business conditions. Resolve
        # the pinned archive lazily, only when a matching supplement exists.
        if not hasattr(graph, "default_scenario_key"):
            from .versioning.graphs import graph_revision

            graph = graph_revision(self.service, s, pid, record).graph
        return self._scopes(graph, record, context_sink=context_sink) if graph else {}

    def _scope_reader(self, s, actor, pid, workspace=None):
        @cache
        def scopes(key, rid):
            narrow = bool(s.info.get("vks_graph_read_facts") and s.info.get("vks_read_only"))
            selection = self.graphs._selected_graphs(s, actor, pid, rid, None) if rid else workspace
            if selection:
                tree, root = selection
                pointer = tree.find(pid, root, "graphs", key)
                if not pointer:
                    return {}
                record = tree.record(pointer)
                loaded = self.graphs._load_selection(s, actor, pid, selection, key, narrow=narrow)
            else:
                record = {}
                loaded = self.graphs._load(s, actor, pid, rid, key, narrow=narrow)
            return self._scopes(loaded[4].graph, record) if loaded else {}
        return scopes

    def _generated_material(self, s, actor, pid, workspace, aid, identity, before, after, *, replacing=False, repairing=False):
        """Updating the original material cannot authorize a decision or retract a manual edit."""
        from .graph_review_generated import generated_paths

        refs = [r for r in self._store(pid, s).links if _key(r) == identity]
        if len(refs) != 1:
            return False
        tree, root = workspace
        loaded = self.graphs._load_selection(s, actor, pid, workspace, identity[1])
        if not loaded:
            return False
        record = tree.record(tree.find(pid, root, "graphs", identity[1]))
        analysis, _ = self.graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
        choices, _ = self.graphs.reading.selections(s, analysis, None)
        return generated_paths(self, s, actor, pid, loaded[4].graph, record, choices, refs[0], before, after,
                               replacing=replacing, repairing=repairing)

    def _inline_preflight(self, s, actor, pid, files, aid):
        workspace = self.graphs._selected_graphs(s, actor, pid, None, aid)
        scopes = self._scope_reader(s, actor, pid, workspace)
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
            if workspace:
                was = scopes(graph_key, str(baseline))
                current = scopes(graph_key, None)
                if any(k not in current or k not in was or (
                    current[k] != was[k] and not self._generated_material(
                        s, actor, pid, workspace, aid, (baseline, graph_key, k), was[k], current[k], replacing=True,
                    )
                ) for k, _, _ in revisions):
                    raise DomainError("VKS_VERSION_CONFLICT", "清单中的问题或目标操作已变化，请重新生成清单", 412)
            if any(not self._answer_text(block) for block in _supplement_blocks(raw)[2].values()):
                skipped[filename] = "补充章节缺少有效正文，请提供可回查的原文依据"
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

            created = False

            def commit_materials():
                nonlocal created
                created = True
                analysis = materials._draft(s, actor, pid, aid)
                if version is not None:
                    self.service._version(analysis.selection_version, version)
                accepted, unmatched = self._inline_preflight(s, actor, pid, files, aid)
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
                    for gap_key in blocks.keys() - incoming.keys():
                        retained.append([str(baseline), graph_key, gap_key])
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

                        # This internal source pin must precede its own queued scan.
                        named = VersionService(self.service).save_workspace(
                            actor, pid, {"analysis_set_id": aid, "name": name,
                                         "expected_selection_version": analysis.selection_version}, key, session=s,
                            intermediate=True,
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

            if self._workspace_index(s, pid):
                # Managed materials, binding index and outbox share the same transaction.
                s.flush()
                return self._finish_inline(actor, pid, staged, session=s, replay=not created)
        return self._finish_inline(actor, pid, staged)

    def _finish_inline(self, actor, pid, staged, *, session=None, replay=False):
        result = self.bind(
            actor, pid, GraphSupplementImport.model_validate({
                key: value for key, value in staged.items() if key not in {"unmatched", "targets", "retained"}
            }),
            targets={(UUID(rid), graph, gap): filename for rid, graph, gap, filename in staged["targets"]}
            if "targets" in staged else None,
            session=session, replay=replay and "targets" in staged, retained={(UUID(rid), graph, gap) for rid, graph, gap in staged.get("retained", [])},
        )
        if session is not None and "targets" in staged and result.linked_gaps != len(staged["targets"]):
            raise DomainError("VKS_VERSION_CONFLICT", "补充材料未能完整关联，请重新读取清单", 412)
        return result.model_copy(update={"unmatched": [
            *(GraphSupplementSkipped.model_validate(row) for row in staged["unmatched"]), *result.unmatched,
        ]})

    def _path(self, pid):
        return self.graphs.directory / "supplements" / f"{UUID(pid)}.json"

    def _workspace_index(self, s, pid):
        from .versioning.graphs import GRAPH_WORKSPACE
        from .versioning.models import ProjectCommit, ProjectHead
        from .versioning.state_tree import StateTree

        head = s.get(ProjectHead, pid)
        if not head:
            return None
        tree = StateTree.for_read(self.service.objects, s)
        root = s.get(ProjectCommit, head.head_commit_id).root_hash
        marker = tree.find(pid, root, "workspace", GRAPH_WORKSPACE)
        return (tree, tree.record(marker)) if marker else None

    def _publish_index(self, s, actor, pid, store):
        from .versioning.commits import locked_head, publish, working_analysis
        from .versioning.graphs import GRAPH_WORKSPACE

        index = self._workspace_index(s, pid)
        if not index:
            return False
        head = locked_head(s, pid)
        tree, marker = index
        ref = tree.put_record(store.model_dump(mode="json"))
        pointer = tree.put_record({**marker, "gap_state_ref": ref}, dependencies=[ref])
        publish(s, self.service.objects, actor.id, working_analysis(s, pid),
                {"workspace": {GRAPH_WORKSPACE: pointer}}, expected=head.workspace_generation,
                kind="graph.gap_bindings", tree=tree)
        s.info.setdefault("v5_captured_projects", set()).add(pid)
        return True

    def _store(self, pid, s=None):
        if s is not None and (index := self._workspace_index(s, pid)):
            tree, marker = index
            if ref := marker.get("gap_state_ref"):
                stored = GraphSupplementStore.model_validate(tree.record(ref))
                if str(stored.project_id) != pid:
                    raise DomainError("VKS_INTEGRITY_ERROR", "补充资料不属于当前项目", 409)
                return stored
        path = self._path(pid)
        stored = load_graph_file(path, GraphSupplementStore)
        if stored is not None and str(stored.project_id) == pid:
            return stored
        if path.exists():
            raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "无法读取现有补充资料关联", 503)
        return GraphSupplementStore(project_id=pid, links=[])

    def _graph(self, s, actor, pid, release_id, key, *, contexts=False):
        narrow = bool(s.info.get("vks_graph_read_facts") and s.info.get("vks_read_only"))
        loaded = self.graphs._load(s, actor, pid, str(release_id), key, include_impacts=True, narrow=narrow)
        if loaded is None:
            return None
        analysis, release, choices, _, projection = loaded
        _, resolve_impact = self.graphs.reference_resolvers(
            s, actor, pid, analysis, release, choices, narrow=narrow,
        )
        gaps = {gap.key: gap for gap in project_gaps(projection, resolve_impact)}
        if contexts:
            return release, projection.graph.menu, gaps, review_contexts(projection.graph), projection.evidence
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
        facts = s.info.get("vks_graph_read_facts")
        known = facts.trash_status if facts and facts.project == pid and s.info.get("vks_read_only") else {}
        requested = set(source_ids)
        for ids in chunks(requested - known.keys()):
            missing = set(s.scalars(select(MaterialTrash.target_id).where(
                MaterialTrash.project_id == pid,
                MaterialTrash.kind.in_(("version", "purged_version")), MaterialTrash.target_id.in_(ids),
            )))
            known.update((rid, rid in missing) for rid in ids)
        return {rid for rid in requested if known[rid]}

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
            analysis, release = reading.baseline(s, actor, pid, release_id=release_id, graph=True)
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

    def review_lookup(self, s, actor, pid, *, review_records=None):
        """Share only immutable source reads within one response and one authorization snapshot."""
        @cache
        def load():
            links = self._store(pid, s).links
            facts = s.info.get("vks_graph_read_facts")
            if facts and facts.project == pid and s.info.get("vks_read_only") and 1 < len(links) <= 1024:
                # Prime the immutable roots and trash rows once. Each module
                # still authorizes its release and verifies both chapter ends.
                releases = {str(ref.source_release_id) for ref in links}
                if len(releases) <= 48:
                    unavailable = self._unavailable_versions(s, pid, releases)
                    facts.prepare_history(s, releases, include_manifests=bool(review_records))
                    if review_records:
                        from .graph_progress_evidence import prepare_supplements

                        prepare_supplements(self.graphs, s, pid, links, review_records, unavailable)
            return links, self._baseline_targets(s, actor, pid), self._scope_reader(s, actor, pid)

        return load

    def review_links(self, s, actor, pid, graph, targets, choices, record, *, lookup=None, context_sink=None, for_review=False):
        """Across snapshots require the original readable question, menu and exact active document."""
        refs, origin, scopes = lookup or (
            self._store(pid, s).links, self._baseline_targets(s, actor, pid), self._scope_reader(s, actor, pid),
        )
        current = None
        matches = []
        for ref in refs:
            if (ref.graph_key != graph.graph_key or ref.gap_key not in targets or ref.page_ref != graph.menu.page_ref
                    or choices.get(str(ref.document_id)) != str(ref.document_revision_id)):
                continue
            if str(ref.release_id) == str(graph.release_id):
                if ref.manifest_sha256 != graph.manifest_sha256:
                    continue
            else:
                source = origin(ref.release_id)
                if not source or source[0].manifest_sha256 != ref.manifest_sha256:
                    continue
                module = source[1].get(graph.graph_key)
                if not module or module.menu.package_key != graph.menu.package_key or module.menu.page_ref != ref.page_ref:
                    continue
                if not any(g.key == ref.gap_key for g in module.gaps):
                    continue
            if current is None:
                current = self._workspace_scopes(s, pid, graph, record, context_sink=context_sink)
            original = scopes(ref.graph_key, str(ref.release_id))
            if ref.gap_key not in original or ref.gap_key not in current:
                continue
            before, after = original[ref.gap_key], current[ref.gap_key]
            if before == after:
                matches.append(ref)
            elif for_review:
                from .graph_review_generated import generated_paths

                if generated_paths(self, s, actor, pid, graph, record, choices, ref, before, after):
                    matches.append(ref)
        return matches

    def pending_reviews(self, s, actor, pid, graph, record, choices, *, lookup=None):
        from .graph_proofs import proof_map

        decisions = record.get("gap_judgments", {})
        keys = decisions.keys() | proof_map(record).keys()
        if not keys:
            return set()
        try:
            refs = self.review_links(s, actor, pid, graph, keys, choices, record, lookup=lookup() if lookup else None)
        except DomainError as error:
            if error.code != "VKS_DEPENDENCY_UNAVAILABLE":
                raise
            return set(keys)
        visible = self._visible_sources(s, actor, pid, refs)
        from .graph_gap_materials import material_keys
        from .graph_proofs import proof_keys

        proofs = proof_map(record)
        pending = {k for k in keys if material_keys(record, k).difference(
            decisions[k]["inputs"] if k in decisions else proof_keys(proofs.get(k))
        )}
        return pending | {ref.gap_key for ref in refs if _key(ref) in visible and not any(
            item["document_revision_id"] == str(ref.document_revision_id)
            for item in decisions.get(ref.gap_key, {}).get("supplements", ())
        )}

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
                if document_structure(row).get("status") != "removed"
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

    def _coverage(self, s, actor, pid, ref, source, gap, evidence, *, target, allowed_sections=None, saved=None):
        if not target:
            return None
        release, doc, anchor = source
        result = saved if saved is not None else self._saved_coverage(pid, ref, release)
        if result is None:
            return None
        # Older receipts may contain only a prefix. Reconstruct the entire
        # immutable subtree before trusting a saved decision.
        ordered = self.graphs.links.documents._sections(s, s.get(Entity, doc.entity_id), doc)

        def permitted(row):
            return ((allowed_sections is None or (doc.id, row.id) in allowed_sections)
                    and row.metadata_json.get("status") != "removed"
                    and self.service._visible_revision(s, actor, pid, row))

        inputs, excerpts, restricted = self._coverage_tree(ordered, anchor, permitted)
        if not inputs or inputs != [(str(sid), digest) for sid, digest in result.inputs]:
            return None
        if result.sufficient and not supported_answer(
            gap.question, gap.missing_evidence, result.quote, excerpts, restricted, target=target,
        ):
            return None
        fingerprint = self._coverage_fingerprint(ref, result.source_manifest_sha256, gap, evidence, inputs, excerpts)
        return result if result.fingerprint == fingerprint else None

    @staticmethod
    def _may_send(s, pid, revision, allow_source):
        artifact = s.get(Artifact, revision.artifact_id) if revision and revision.artifact_id else None
        return permits_project_model(s, pid, artifact, allow_source=allow_source)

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
        return GraphSupplements._answer_text(section.content)

    @staticmethod
    def _answer_text(content):
        from .graph_proofs import placeholder

        body = []
        for line in content.splitlines():
            field = line.strip().removeprefix("- ")
            if any(pattern.fullmatch(field) for pattern in (_NUMBER, _STATUS, _BASIS)):
                continue
            if re.fullmatch(r'<a id="gap-[a-f0-9]{64}"></a>', field):
                continue
            body.append(line)
        # A Markdown heading and form fields do not answer the question.
        if not any(not placeholder(line) and not line.lstrip().startswith(("#", "- 关联位置 ", "- 目标 ")) for line in body):
            return ""
        return "\n".join(body).strip()

    def _coverage_tree(self, ordered, anchor, permitted):
        from .graph_review_supplements import pending_section

        inputs, excerpts, restricted = [], [], []
        remaining = _COVERAGE_CHARS
        for section in self._gap_sections(ordered, anchor):
            if not permitted(section):
                return [], [], []
            if not (excerpt := self._model_excerpt(section)):
                continue
            if len(excerpt) > remaining or len(inputs) >= _COVERAGE_INPUTS:
                return [], [], []
            inputs.append((section.id, section.content_sha256))
            excerpts.append(excerpt)
            remaining -= len(excerpt)
            if pending_section(section):
                restricted.append(f"C{len(inputs)}")
        return (inputs, excerpts, restricted) if len(inputs) > len(restricted) else ([], [], [])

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
                graphs[key] = self._graph(s, actor, pid, *key, contexts=True)
            target = graphs[key]
            if target is None:
                continue
            saved, menu, gaps, scopes, evidence = target
            if (saved.manifest_sha256, menu.page_ref) != (ref.manifest_sha256, ref.page_ref):
                continue
            gap = gaps.get(ref.gap_key)
            if gap is None:
                continue
            context, keys = scopes[ref.gap_key]
            if any(k not in evidence for k in keys):
                continue
            # These saved references are also the provenance of the question
            # and its expected missing information sent in the model request.
            if not all(
                self._may_send(s, pid, s.get(Revision, str(rid)), allow_source)
                for k in keys for rid in (evidence[k].document_revision_id, evidence[k].section_revision_id)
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
            inputs, excerpts, restricted = self._coverage_tree(
                ordered, anchor,
                lambda row, visible=visible: row.id in visible and self._may_send(s, pid, row, allow_source),
            )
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
                    source_digest, root, context, tuple(restricted),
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
                ref for ref in self._store(pid, s).links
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
        requested = {_key(item.ref): item for item in work}
        active = [ref for ref in self._store(pid, s).links if _key(ref) in requested and ref.status != "已核实"]
        return [
            item for item in self._coverage_items(s, actor, pid, active, allow_source)
            if item == requested[_key(item.ref)]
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
                if receipt.sufficient and not supported_answer(
                    item.question, item.missing, receipt.quote, item.excerpts, item.context_only, target=item.target,
                ):
                    continue
                proposals.append((self._coverage_path(pid, item.ref), receipt))
            try:
                for path, receipt in proposals:
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    write_private_file(path, receipt.model_dump_json().encode())
            except OSError as error:
                raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "资料分析结果暂时无法保存", 503) from error
            return len(proposals)

    def apply_statuses(self, s, actor, pid, targets, *, allowed_sections=None, equivalent_sections=None, lookup=None):
        try:
            links, origin, scopes = (lookup or self.review_lookup(s, actor, pid))()
        except DomainError as error:
            if error.code == "VKS_DEPENDENCY_UNAVAILABLE":
                return
            raise
        # Legacy snapshots and cropped exports stay pinned to their exact source.
        legacy = [target for target in targets if not target.workspace_graph]
        legacy_views = {(row.release.id, row.graph_key): row.projection for row in legacy}

        @cache
        def legacy_contexts(release_id, graph_key):
            view = legacy_views.get((release_id, graph_key))
            return _authorized_targets(review_contexts(view.graph), view.evidence) if view else {}

        authorized = {}
        matches = [
            (ref, gap, evidence) for ref, gap, evidence in self._match_targets(links, legacy)
            if allowed_sections is None or equivalent_sections is not None
            or (str(ref.document_revision_id), str(ref.section_revision_id)) in allowed_sections
        ]
        # One permission-scoped cache per response, even for large multi-module checklists.
        by_graph = defaultdict(list)
        for ref in links:
            by_graph[ref.graph_key].append(ref)
        for target in targets:
            if not target.workspace_graph or target.graph_key not in by_graph:
                continue
            graph, record, choices = target.workspace_graph
            gaps = {gap.key: gap for gap in target.gaps}
            contexts = {}
            refs = self.review_links(
                s, actor, pid, graph, gaps, choices, record, lookup=(by_graph[target.graph_key], origin, scopes),
                context_sink=contexts,
            )
            # Reuse the exact scope used for matching (including a hydrated
            # progress outline) and the caller's permission-filtered references.
            if refs and target.projection:
                visible = _authorized_targets(contexts, target.projection.evidence)
                authorized.update({_key(ref): visible.get(ref.gap_key) for ref in refs})
            matches.extend((ref, gaps[ref.gap_key], target.gap_evidence[ref.gap_key]) for ref in refs)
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
            if saved and _key(ref) not in authorized:
                authorized[_key(ref)] = legacy_contexts(str(ref.release_id), ref.graph_key).get(ref.gap_key)
            assessment = self._coverage(
                s, actor, pid, ref, source, gap, evidence, target=authorized.get(_key(ref)),
                allowed_sections=permitted, saved=saved,
            ) if saved else None
            overlays[_key(ref)] = (gap, _coverage_status(ref, assessment), assessment)
        # Projections share their gap objects with the rendered response.
        # Validate all fingerprints before replacing any original gap wording.
        for gap, status, assessment in overlays.values():
            gap.status = status
            if assessment and not assessment.sufficient:
                gap.missing_evidence = assessment.reason

    def generation_sections(self, s, actor, pid, graph_key, target, chapters):
        """Prioritize exact linked chapters within the already approved model corpus."""
        approved = {(row["document_revision_id"], row["revision_id"]) for row in chapters}
        refs = [ref for ref in self._store(pid, s).links if ref.graph_key == graph_key and (
            str(ref.document_revision_id), str(ref.section_revision_id)
        ) in approved]
        targets = []
        authorized = {}
        for release_id in dict.fromkeys(ref.release_id for ref in refs):
            graph = self._graph(s, actor, pid, release_id, graph_key, contexts=True)
            if graph is None:
                continue
            release, menu, gaps, contexts, evidence = graph
            if menu.package_key != target.menu.package_key:
                continue
            if menu.page_ref != target.menu.page_ref:
                analysis, _ = self.graphs.reading.baseline(s, actor, pid, release_id=release.id, graph=True)
                choices, _ = self.graphs.reading.selections(s, analysis, release)
                old_page = self.graphs._menu_page(s, actor, pid, choices, menu)
                if old_page is None or not self.graphs._same_menu_slot(target.page, old_page):
                    continue
            authorized[release_id] = _authorized_targets(contexts, evidence)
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
            assessment = self._coverage(
                s, actor, pid, ref, source, gap, evidence,
                target=authorized[ref.release_id].get(ref.gap_key), allowed_sections=approved,
            )
            status = _coverage_status(ref, assessment)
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

    def repair(self, actor, pid, form):
        """Recover stale links only when a sibling proves the current source snapshot."""
        from .versioning.commits import locked_head, working_analysis

        with GraphGenerator(self.graphs)._write_session(pid) as s:
            for scope in ("knowledge:edit", "knowledge:read", "source:read", "trace:read"):
                self.service.require(s, actor, pid, scope)
            head = locked_head(s, pid)
            analysis = working_analysis(s, pid)
            if not head or not analysis or analysis.id != str(form.analysis_set_id) or not self._workspace_index(s, pid):
                raise DomainError("VKS_INVALID_SCOPE", "请选择已接入版本管理的当前工作区", 409)
            choices, _ = self.graphs.reading.selections(s, analysis, None)
            store = self._store(pid, s)
            visible = self._visible_sources(s, actor, pid, store.links)
            active = gap_overview(self.graphs, actor, pid, None, analysis.id, session=s)
            known = {(m.graph_key, g.key, m.menu.page_ref) for m in active.modules for g in m.gaps}
            candidates = defaultdict(set)
            for ref in store.links:
                if _key(ref) in visible and choices.get(str(ref.document_id)) == str(ref.document_revision_id):
                    candidates[ref.document_id].add(ref.source_release_id)
            selection = self.graphs._selected_graphs(s, actor, pid, None, analysis.id)
            scopes = self._scope_reader(s, actor, pid, selection)
            replacements, unresolved, generated = {}, [], []
            for ref in store.links:
                if _key(ref) not in visible or (ref.graph_key, ref.gap_key, ref.page_ref) not in known:
                    continue
                rid = choices.get(str(ref.document_id))
                before = scopes(ref.graph_key, str(ref.release_id)).get(ref.gap_key)
                after = scopes(ref.graph_key, None).get(ref.gap_key)
                if not before or not after or before != after:
                    # Even a current document can leave a stale path on the graph.
                    # Only the planner may use the original generated leaf to
                    # reconcile a stale graph. No judgment inherits this exception.
                    if before and after and selection and self._generated_material(
                        s, actor, pid, selection, analysis.id, _key(ref), before, after, repairing=True,
                    ):
                        generated.append(ref)
                    else:
                        unresolved.append(ref.gap_key)
                    continue
                if rid == str(ref.document_revision_id):
                    continue
                sources = candidates[ref.document_id]
                if not rid or len(sources) != 1:
                    unresolved.append(ref.gap_key)
                    continue
                doc = s.get(Revision, rid)
                old = visible[_key(ref)][1]
                if doc.metadata_json.get("material_purpose") != GRAPH_MATERIAL:
                    unresolved.append(ref.gap_key)
                    continue
                manifest, _, blocks = _supplement_blocks(doc.content.encode())
                original, _, previous = _supplement_blocks(old.content.encode())
                if (manifest != original or (manifest[0], manifest[1], manifest[3]) !=
                        (ref.graph_key, ref.release_id, ref.page_ref) or ref.gap_key not in blocks
                        or previous.get(ref.gap_key) != blocks[ref.gap_key]):
                    unresolved.append(ref.gap_key)
                    continue
                rows, allowed = self._sections(s, actor, pid, choices, s.get(Entity, doc.entity_id), doc)
                matches = [r for r in rows if (fields := parse_gap(r.content)) and fields[0] == ref.gap_key]
                if len(matches) != 1 or any(r.id not in allowed for r in self._gap_sections(rows, matches[0])):
                    unresolved.append(ref.gap_key)
                    continue
                anchor = matches[0]
                next_ref = ref.model_copy(update={
                    "source_release_id": next(iter(sources)), "document_revision_id": UUID(doc.id),
                    "section_revision_id": UUID(anchor.id), "content_sha256": anchor.content_sha256,
                })
                if _key(ref) not in self._visible_sources(s, actor, pid, [next_ref]):
                    unresolved.append(ref.gap_key)
                    continue
                replacements[_key(ref)] = next_ref
            updated = store.model_copy(update={"links": [replacements.get(_key(r), r) for r in store.links]})
            from .graph_gap_migration import migration_plans

            current = [r for r in updated.links if (_key(r) in visible and (r.graph_key, r.gap_key, r.page_ref) in known
                       and r.gap_key in scopes(r.graph_key, None)
                       and scopes(r.graph_key, None)[r.gap_key] == scopes(r.graph_key, str(r.release_id)).get(r.gap_key))]
            plans, blocked = migration_plans(self, s, actor, pid, selection, choices, [*current, *generated])
            relocated = {r.gap_key for r in replacements.values()} | {k for p in plans for k in p.gaps}
            unresolved = sorted(set(unresolved) | blocked)
            plan = sha(canonical([pid, head.head_commit_id, store.model_dump(mode="json"), updated.model_dump(mode="json"),
                                  [p.graph.model_dump(mode="json") for p in plans], unresolved]))
            if form.expected_plan:
                if form.expected_plan != plan:
                    raise DomainError("VKS_VERSION_CONFLICT", "修复依据已变化，请重新预检", 412)
                self._relocate(s, actor, pid, current, plans=plans)
                self._publish_index(s, actor, pid, updated)
            return BindingReport(plan=plan, applied=bool(form.expected_plan),
                                 relocated=sorted(relocated - blocked), unresolved=unresolved)

    def _relocate(self, s, actor, pid, moved, *, plans=None):
        """Carry a decision only across identical, completely readable Markdown blocks."""
        from .versioning.commits import working_analysis
        from .versioning.graphs import update_graph_workspace

        if (not moved and not plans) or not (analysis := working_analysis(s, pid)):
            return
        selection = self.graphs._selected_graphs(s, actor, pid, None, analysis.id)
        if not selection:
            return
        from .business_graph_authoring import GraphAuthoring
        from .graph_gap_migration import migration_plans

        live, _ = self.graphs.reading.selections(s, analysis, None)
        if plans is None:
            plans, _ = migration_plans(self, s, actor, pid, selection, live, moved)
        for plan in plans:
            proposal = GraphAuthoring._proposal(actor, plan.target, plan.graph)
            GraphGenerator(self.graphs)._publish(pid, plan.target, [proposal], session=s, actor=actor)
        tree, root_hash = self.graphs._selected_graphs(s, actor, pid, None, analysis.id) if plans else selection
        # Cache only within this write and this actor's selection. One merged
        # document can carry many unchanged questions and child sections.
        @cache
        def parts(revision):
            return _supplement_blocks(s.get(Revision, revision).content.encode())

        @cache
        def sections_for(doc_id, rid):
            return self._sections(s, actor, pid, live, s.get(Entity, doc_id), s.get(Revision, rid))

        from .graph_review_sources import question_blocks, same_question_block

        blocks = question_blocks(self.graphs, s, actor, pid, live)
        changed = {}
        for ref in moved:
            doc_id = str(ref.document_id)
            rid = str(ref.document_revision_id)
            if live.get(doc_id) != rid:
                continue
            graph = ref.graph_key
            pointer = tree.find(pid, root_hash, "graphs", graph)
            if not pointer:
                continue
            record = changed.get(graph) or tree.record(pointer)
            judgment = record.get("gap_judgments", {}).get(ref.gap_key)
            if not judgment:
                continue
            ordered, visible = sections_for(doc_id, rid)
            anchor = s.get(Revision, str(ref.section_revision_id))
            sections = list(self._gap_sections(ordered, anchor))
            if not sections or any(row.id not in visible for row in sections):
                continue
            usable = [row for row in sections if self._model_excerpt(row)]
            groups = defaultdict(list)
            for item in judgment.get("supplements", ()):
                groups[item["document_revision_id"]].append(item)
            for old_id, items in groups.items():
                old = s.get(Revision, old_id)
                if old_id == rid or not old or old.entity_id != doc_id or len(items) != len(usable):
                    continue
                old_manifest, _, previous = parts(old_id)
                new_manifest, _, current = parts(rid)
                if (old_manifest != new_manifest or ref.gap_key not in current
                        or previous.get(ref.gap_key) != current[ref.gap_key]):
                    continue
                pairs = list(zip(items, usable, strict=True))
                if not all(
                    (prior := s.get(Revision, item["section_revision_id"])) is not None
                    and prior.content_sha256 == item["content_sha256"]
                    and self._model_excerpt(prior) == self._model_excerpt(row)
                    and same_question_block(s, old, s.get(Revision, rid), prior, row, blocks(old_id), blocks(rid))
                    for item, row in pairs
                ):
                    continue
                from .graph_review_sources import rebind_conflict

                moves = {
                    item["key"]: (item, dict(item, key="supp_" + UUID(row.id).hex, document_revision_id=rid,
                                             section_revision_id=row.id, content_sha256=row.content_sha256),
                                  self._model_excerpt(row))
                    for item, row in pairs
                }
                rename = {k: new["key"] for k, (_, new, _) in moves.items()}
                if (len(moves) != len(pairs) or len(set(rename.values())) != len(pairs)
                        or (set(judgment["inputs"]) - moves.keys()).intersection(rename.values())):
                    continue
                rebound = rebind_conflict(judgment, moves)
                if rebound is None:
                    continue
                for item, new, _ in moves.values():
                    item.update(new)
                judgment = record["gap_judgments"][ref.gap_key] = rebound
                for field in ("members", "inputs"):
                    judgment[field] = [rename.get(k, k) for k in judgment[field]]
                changed[graph] = record
        if changed:
            update_graph_workspace(self.service, s, pid, actor.id, list(changed.values()), kind="graph.gap_status")

    def bind(self, actor, pid, form, *, targets=None, retained=frozenset(), session=None, replay=False):
        with nullcontext(session) if session is not None else GraphGenerator(self.graphs)._write_session(pid) as s:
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
            stored, proposed, skipped = self._store(pid, s), [], defaultdict(list)

            baseline_context = self._baseline_targets(s, actor, pid)
            from .versioning.commits import working_analysis

            active = working_analysis(s, pid) if not replay and targets is None and self._workspace_index(s, pid) else None
            scopes = self._scope_reader(s, actor, pid, self.graphs._selected_graphs(s, actor, pid, None, active.id)) if active else None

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
                    if scopes and (gap_key not in scopes(key, None) or
                                   scopes(key, None)[gap_key] != scopes(key, str(baseline)).get(gap_key)):
                        invalid += 1
                        continue
                    identity = (baseline, key, gap_key)
                    if targets is not None and identity not in targets and identity not in retained:
                        continue
                    ref = GraphSupplementRef(
                        graph_key=key, gap_key=gap_key, release_id=baseline,
                        manifest_sha256=base_release.manifest_sha256, page_ref=expected_page,
                        source_release_id=source_release.id, document_id=entity.id,
                        document_revision_id=doc.id, section_revision_id=section.id,
                        content_sha256=section.content_sha256,
                        status="待补资料" if status == "已核实" else status, source_label=basis,
                    )
                    proposed.append((targets.get(identity, filename) if targets else filename, ref,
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
            moved = []
            for filename, ref, dto in proposed:
                identity = _key(ref)
                if replay:
                    # Reconstruct the original receipt from its authorized immutable source.
                    if identity in targets and duplicates[identity] == 1:
                        accepted.append((filename, dto))
                    continue
                previous = merged.get(identity)
                active = previous_releases.get(str(previous.source_release_id)) if previous else None
                if (identity in retained and previous and active and active.id not in unavailable
                        and previous.document_revision_id == ref.document_revision_id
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
                if previous and previous.document_id == ref.document_id:
                    moved.append(ref)
                if targets is None or identity in targets:
                    accepted.append((filename, dto.model_copy(update={"status": previous.status}) if same else dto))
                merged[identity] = previous if same else ref
            if accepted and not replay:
                self._relocate(s, actor, pid, moved)
                path = self._path(pid)
                changed = list(merged.values())
                if changed != stored.links:
                    raw = stored.model_copy(update={"links": changed}).model_dump_json().encode()
                    if len(changed) > 2500 or len(raw) > MAX_GRAPH_BYTES:
                        raise DomainError("VKS_LIMIT_EXCEEDED", "项目的补充资料关联超过保存上限", 413)
                    if not self._publish_index(s, actor, pid, stored.model_copy(update={"links": changed})):
                        try:
                            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                            write_private_file(path, raw)
                        except OSError as error:
                            raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "补充资料关联暂时无法保存", 503) from error
            if accepted and not replay and os.getenv("VKS_GRAPH_EVOLUTION_RUNS", "1") != "0":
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
            target = self._graph(s, actor, pid, release_id, key, contexts=True)
            if target is None:
                raise missing()
            release, menu, gaps, contexts, evidence = target
            authorized = _authorized_targets(contexts, evidence)
            refs = [ref for ref in self._store(pid, s).links if (ref.release_id, ref.graph_key) == (release_id, key)]
            graph_target = GraphSupplementTarget(
                release, key, menu.page_ref, list(gaps.values()), {key: gap.evidence for key, gap in gaps.items()},
            )
            matches = list(self._match_targets(refs, [graph_target]))
            visible = self._visible_sources(s, actor, pid, (ref for ref, _, _ in matches))
            links = []
            for ref, gap, evidence in matches:
                if (source := visible.get(_key(ref))) is None:
                    continue
                assessment = self._coverage(
                    s, actor, pid, ref, source, gap, evidence, target=authorized.get(ref.gap_key),
                )
                status = _coverage_status(ref, assessment)
                links.append(self._link(ref, *source, gap, status=status))
            return GraphSupplementList(links=links)


def install_graph_supplements(app, graphs, actor, envelope):
    supplements = GraphSupplements(graphs)
    prefix = "/api/v3/projects/{pid}/business-graphs"
    ActorDep = Annotated[Actor, Depends(actor)]

    @app.post(prefix + "/supplements/repair", response_model=PrototypeEnvelope[BindingReport])
    def repair_graph_supplements(pid: UUID, form: BindingRepair, request: Request, a: ActorDep):
        return envelope(request, supplements.repair(a, str(pid), form))

    @app.post(prefix + "/supplements", response_model=PrototypeEnvelope[GraphSupplementResult])
    def bind_graph_supplements(pid: UUID, form: GraphSupplementImport, request: Request, a: ActorDep):
        return envelope(request, supplements.bind(a, str(pid), form))

    @app.post(prefix + "/supplements/inline", response_model=PrototypeEnvelope[GraphSupplementResult])
    def import_inline_graph_supplements(pid: UUID, form: InlineGraphSupplementRequest, request: Request, a: ActorDep):
        return envelope(request, supplements.bind_inline(a, str(pid), form))

    @app.get(prefix + "/{graph_key}/supplements", response_model=PrototypeEnvelope[GraphSupplementList])
    def get_graph_supplements(pid: UUID, graph_key: GraphKey, release_id: UUID, request: Request, a: ActorDep):
        return envelope(request, supplements.read(a, str(pid), release_id, graph_key))
