"""Read exact cross-document Markdown without changing the source revision."""

from dataclasses import dataclass
from functools import cached_property

from sqlalchemy import select
from sqlalchemy.orm import defer

from packages.analyzers.document_references import SourceLines, embedded_href

from .document_embed_contracts import EmbedDeclaration
from .document_references import (
    DocumentService,
    Resolver,
    _declarations,
    _document,
    _load_documents,
    body_hash,
    signature,
)
from .documents import fail
from .knowledge_workbench_scope import build_scope, resolve_scope
from .models import Entity, Release, Revision
from .reading import ReadingService
from .service import DomainError

EMBED_VERSION = 1
EMBED_RESOLVER = "document-embeds-v1"
MAX_EMBEDS = 50
MAX_DEPTH = 2
MAX_CHARS = 24_000


def _sidecar(revision):
    metadata = revision.metadata_json
    if (payload := metadata.get("document_embeds")) is None:
        return (), ()
    if (
        not isinstance(payload, dict)
        or payload.get("version") != EMBED_VERSION
        or payload.get("markdown_sha256") != body_hash(revision)
        or metadata.get("document_embeds_sha256") != signature(payload)
        or not isinstance(payload.get("items"), list)
        or not isinstance(payload.get("suppressed_reference_ids"), list)
    ):
        fail("VKS_REFERENCE_INDEX_INVALID", "嵌入声明的正文或摘要不匹配", 409)
    return payload["items"], payload["suppressed_reference_ids"]


def _embed_id(reference_id):
    return "embed-" + signature(reference_id)[:40]


def may_have_embeds(revision):
    metadata = revision.metadata_json
    if metadata.get("document_embeds", {}).get("items"):
        return True
    authored = metadata.get("reference_sidecar", {}).get("declarations")
    if authored is not None:
        return any(embedded_href(ref["href"]) for ref in authored)
    return "![[" in revision.content or "vks:embed/" in revision.content


def _render_declarations(document, references=None):
    saved, suppressed = _sidecar(document.revision)
    if references is None:
        if not saved and not may_have_embeds(document.revision):
            return []
        references = _declarations(document)
    exclude = set(suppressed)
    explicit = {row["reference_id"]: row for row in saved}
    rows = [
        (
            ref,
            explicit.get(ref["id"])
            or {
                "embed_id": _embed_id(ref["id"]),
                "reference_id": ref["id"],
                "mode": "follow_scope",
                "target": None,
                "render": {"collapsed": False, "show_source": True},
            },
        )
        for ref in references
        if not ref["excluded"] and ref["id"] not in exclude and (ref["id"] in explicit or embedded_href(ref["href"]))
    ]
    return sorted(rows, key=lambda item: ((item[0].get("source_range") or {}).get("start_offset", -1), item[0]["id"]))


class _Catalogue:
    def __init__(self, service, s, actor, analysis, release=None, resolver=None):
        self.service, self.s, self.actor = service, s, actor
        self.project_id = analysis.project_id if analysis else release.project_id
        self.reading = ReadingService(service)
        self.root = _Selection(self, analysis, release, resolver)
        self.releases = {}
        self.visibility = {}

    def pinned(self, release_id):
        if release_id not in self.releases:
            if self.root.release and self.root.release.id == release_id:
                self.releases[release_id] = self.root
            else:
                source = self.s.scalar(
                    select(Release).options(defer(Release.manifest_json))
                    .where(Release.id == release_id, Release.project_id == self.project_id)
                )
                self.releases[release_id] = _Selection(self, None, source) if source else None
        return self.releases[release_id]

    def visible(self, item):
        if self.actor is None:
            return True
        if not isinstance(item, Revision):
            # A tentative source/chapter inherits an already authorized save edit.
            return True
        if item.id not in self.visibility:
            self.visibility[item.id] = self.service._visible_revision(self.s, self.actor, self.project_id, item)
        return self.visibility[item.id]


class _Selection:
    def __init__(self, catalogue, analysis, release, resolver=None):
        self.catalogue = catalogue
        self.analysis, self.release, self.resolver = analysis, release, resolver
        self.documents, self.by_key = {}, {}
        self.index = catalogue.reading.index(catalogue.s, release) if release else None
        self.choices = (
            self.index.selections if self.index else catalogue.reading.selections(catalogue.s, analysis, None)[0]
        )
        self._scope = None

    @property
    def scope(self):
        if self._scope is None:
            self._scope = build_scope(self.catalogue.service, self.catalogue.s, self.analysis, self.release)
        return self._scope

    def selected_revision(self, rid):
        row = self.catalogue.s.get(Revision, rid) if rid else None
        if row and self.choices.get(row.entity_id) == rid and row.project_id == self.catalogue.project_id:
            return row

    def document(self, rid):
        if rid not in self.documents:
            s = self.catalogue.s
            revision = self.selected_revision(rid)
            entity = s.get(Entity, revision.entity_id) if revision else None
            document = None
            if entity and entity.type == "document":
                try:
                    chapters = DocumentService._sections(
                        s, entity, revision, self.analysis.id if self.analysis else None
                    )
                    if all(self.choices.get(row.entity_id) == row.id for row in chapters):
                        document = _document(s, entity, revision, chapters)
                except DomainError as error:
                    if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                        raise
            self.documents[rid] = document
        return self.documents[rid]

    def document_key(self, key):
        if self.resolver is not None:
            return self.resolver.documents.get(key)
        if key not in self.by_key:
            s = self.catalogue.s
            eid = s.scalar(
                select(Entity.id).where(
                    Entity.project_id == self.catalogue.project_id,
                    Entity.type == "document",
                    Entity.stable_key == key,
                )
            )
            self.by_key[key] = self.document(self.choices[eid]) if eid in self.choices else None
        return self.by_key[key]

    def resolve(self, source, ref):
        binding = ref["binding"]
        if binding and "document_key" in binding and self.resolver is None:
            document = self.document_key(binding["document_key"])
            if document is None:
                return "out_of_scope" if ref["basis_target_content_sha256"] else "missing_document", None, None
            key = binding.get("section_key")
            section = document.sections.get(key)
            return ("missing_section" if key and section is None else "resolved"), document, section
        if self.resolver is None:
            docs, _ = _load_documents(self.catalogue.service, self.catalogue.s, self.analysis)
            self.resolver = Resolver(docs)
        state, _, document, section, candidates = self.resolver.resolve(source, ref)
        if state == "ambiguous" and any(
            not self.accessible(target, chapter, require_whole=False) for target, chapter in candidates
        ):
            return "unavailable", None, None
        return state, document, section

    def accessible(self, document, section, *, require_whole=True):
        if not self.catalogue.visible(document.revision):
            return False
        if section is not None:
            return self.catalogue.visible(section)
        return not require_whole or all(self.catalogue.visible(item) for item in document.sections.values())


@dataclass
class _Edge:
    ref: dict
    declaration: dict
    status: str
    selection: _Selection | None = None
    document: object = None
    section: object = None


def _resolve_edge(catalogue, selection, source, ref, declaration):
    target_scope = selection
    target = declaration["target"]
    if target and "status" in target:
        return _Edge(ref, declaration, target["status"])
    if declaration["mode"] == "pinned":
        target_scope = catalogue.pinned(target["release_id"])
        document = target_scope.document(target["document_revision_id"]) if target_scope else None
        section = document.sections.get(target["section_key"]) if document else None
        matches_origin = not target.get("origin_manifest_sha256") or (
            target_scope and target_scope.release.manifest_sha256 == target["origin_manifest_sha256"]
        )
        status = (
            "resolved"
            if matches_origin
            and document
            and document.entity.stable_key == target["document_key"]
            and (section.id if section else None) == target.get("section_revision_id")
            and (section is not None) == bool(target.get("section_key"))
            and (
                not target.get("content_sha256") or body_hash(section or document.revision) == target["content_sha256"]
            )
            else "out_of_scope"
        )
    elif target is not None:
        document = target_scope.document_key(target["document_key"])
        section = document.sections.get(target["section_key"]) if document else None
        status = "resolved" if document else "missing_document"
        if document and target["section_key"] and section is None:
            status = "missing_section"
    else:
        status, document, section = selection.resolve(source, ref)
    if document and not target_scope.accessible(document, section, require_whole=status == "resolved"):
        return _Edge(ref, declaration, "unavailable")
    if status != "resolved":
        return _Edge(ref, declaration, status)
    return _Edge(ref, declaration, status, target_scope, document, section)


def _frozen_edge(catalogue, selection, record):
    origin = record.get("origin")
    target_scope = catalogue.pinned(origin["release_id"]) if origin else selection
    status = record["resolution_status"]
    if status != "resolved":
        return _Edge(record["reference"], record["declaration"], status)
    target = record["target"]
    document = target_scope.document(target["document_revision_id"]) if target_scope else None
    section = document.sections.get(target["section_key"]) if document else None
    if (
        document is None
        or (origin and target_scope.release.manifest_sha256 != origin["manifest_sha256"])
        or document.entity.stable_key != target["document_key"]
        or (section.id if section else None) != target["section_revision_id"]
        or (section is not None) != bool(target["section_key"])
        or body_hash(section or document.revision) != target["content_sha256"]
        or not target_scope.accessible(document, section)
    ):
        return _Edge(record["reference"], record["declaration"], "unavailable")
    return _Edge(record["reference"], record["declaration"], status, target_scope, document, section)


class TraversalEmbeds:
    """Resolve the current occurrence without spending the reader's nested-card budget."""

    def __init__(self, service, s, actor, analysis, release):
        self.service, self.s, self.actor = service, s, actor
        self.analysis, self.release = analysis, release
        self.frozen = ReadingService(service).index(s, release).embed_by_reference if release else None
        self.drafts = {}

    @cached_property
    def catalogue(self):
        return _Catalogue(self.service, self.s, self.actor, self.analysis, self.release)

    def edge(self, row):
        did, rid = row["source"]["document_revision_id"], row["id"]
        if self.frozen is not None:
            if record := self.frozen.get(did, {}).get(rid):
                return _frozen_edge(self.catalogue, self.catalogue.root, record)
            return None
        if did not in self.drafts:
            revision = self.s.scalar(select(Revision).where(
                Revision.id == did, Revision.metadata_json["document_embeds"]["version"].as_integer() == EMBED_VERSION,
            ))
            saved, suppressed = _sidecar(revision) if revision else ((), ())
            self.drafts[did] = {item["reference_id"]: item for item in saved}, set(suppressed)
        saved, suppressed = self.drafts[did]
        declaration = saved.get(rid)
        if declaration is None:
            if rid in suppressed or not embedded_href(row.get("href", row["raw_href"])):
                return None
            if row["resolution_status"] != "resolved":
                return _Edge(row, {}, row["resolution_status"])
            target = row["target"]
            declaration = {"mode": "follow_scope", "target": {
                "document_key": target["document_stable_key"], "section_key": target["section_stable_key"],
            }}
        return _resolve_edge(self.catalogue, self.catalogue.root, None, row, declaration)


def _evidence(selection, document, section, *, pinned=False):
    return {
        "document_id": document.entity.id,
        "document_revision_id": document.revision.id,
        "document_key": document.entity.stable_key,
        "section_revision_id": section.id if section else None,
        "section_key": document.section_keys_by_id[section.id] if section else None,
        "content_sha256": body_hash(section or document.revision),
        "source_scope": selection.scope,
        "scope_relation": "pinned_dependency" if pinned else "root",
    }


def _node(selection, document, section):
    return (
        selection.release.id if selection.release else None,
        document.revision.id or document.entity.id,
        section.id if section else None,
    )


class _Projection:
    def __init__(self, catalogue, include_content, *, target_allowed=None, source_allowed=None):
        self.catalogue, self.include_content = catalogue, include_content
        self.target_allowed = target_allowed
        self.source_allowed = source_allowed
        self.nodes = MAX_EMBEDS
        self.chars = MAX_CHARS
        self.cutoff = False
        self.dependencies = set()
        self.offsets = {}

    def read(self, selection, document, section, *, overridden=None, frozen_rows=None):
        items, actual, semantic = self._expand(
            selection, document, section, (), overrides=overridden, frozen_rows=frozen_rows,
        )
        scope = selection.scope
        return {
            "scope": scope,
            "items": items,
            "state": "not_available" if selection.index and selection.index.embed_by_document is None else "ready",
            "composite_content_fingerprint": actual,
            "final_content_fingerprint": semantic,
            "dependency_document_ids": sorted(self.dependencies),
            "truncated": self.cutoff,
        }

    def _rows(self, selection, document, overrides):
        if selection.index:
            index = selection.index.embed_by_document or {}
            return [(row["reference"], row["declaration"], row) for row in index.get(document.revision.id, ())]
        return [
            (ref, declaration, None)
            for ref, declaration in (overrides if overrides is not None else _render_declarations(document))
        ]

    def _expand(self, selection, document, section, path, *, overrides=None, frozen_rows=None):
        path = (*path, _node(selection, document, section))
        items, actual, semantic = [], [], []
        rows = self._rows(selection, document, overrides) if frozen_rows is None else frozen_rows
        for ref, declaration, frozen in rows:
            source_section = document.sections.get(ref["source_section_key"])
            if (section is not None and source_section is not section) or (
                source_section is not None and not self.catalogue.visible(source_section)
            ):
                continue
            if self.source_allowed and not self.source_allowed(selection, document, source_section):
                continue
            if not self.nodes:
                self.cutoff = True
                actual.append("budget_limit")
                semantic.append("budget_limit")
                break
            self.nodes -= 1
            edge = (
                _frozen_edge(self.catalogue, selection, frozen)
                if frozen
                else _resolve_edge(self.catalogue, selection, document, ref, declaration)
            )
            if edge.document and self.target_allowed and not self.target_allowed(edge):
                edge = _Edge(ref, declaration, "out_of_scope")
            item, version_inputs, semantic_inputs = self._item(selection, document, source_section, path, edge)
            items.append(item)
            actual.append(version_inputs)
            semantic.append(semantic_inputs)
        if not actual:
            return items, None, None
        stable = [EMBED_RESOLVER, document.entity.stable_key, body_hash(section or document.revision)]
        return (
            items,
            signature([*stable, document.revision.id, section.id if section else None, actual]),
            signature([*stable, semantic]),
        )

    def _item(self, selection, source, section, path, edge):
        ref, declaration = edge.ref, edge.declaration
        root = self.catalogue.root
        item = {
            "embed_id": declaration["embed_id"],
            "reference_id": declaration["reference_id"],
            "mode": declaration["mode"],
            "resolution_status": edge.status,
            "source": _evidence(selection, source, section, pinned=selection is not root),
            "source_range": ref["source_range"],
            "raw_href": ref["raw_href"] if ref["source_range"] and edge.status != "unavailable" else None,
            "render": declaration["render"],
            "render_state": "ready",
            "dependencies": [],
            "truncated": False,
        }
        stable = [declaration["embed_id"], declaration["mode"], declaration["render"], ref["source_range"], edge.status]
        if edge.status != "resolved":
            return item, stable, stable

        target_document, target_section, target_scope = edge.document, edge.section, edge.selection
        target_body = target_section or target_document.revision
        target = _evidence(
            target_scope,
            target_document,
            target_section,
            pinned=target_scope is not root or declaration["mode"] == "pinned",
        )
        self.dependencies.add(target_document.entity.id)
        basis = ref.get("basis_target_content_sha256")
        source_lines = target_body.locator
        item.update(
            target=target,
            target_document_title=target_document.revision.name,
            target_section_title=target_section.name if target_section else None,
            target_release_no=(
                target_scope.index.portable_release_no or target_scope.release.release_no
            )
            if target_scope.release
            else None,
            target_line_offset=(source_lines.get("startLine") or source_lines.get("line_start") or 1) - 1
            if target_section
            else 0,
            content_status=("unchanged" if basis == target["content_sha256"] else "changed") if basis else "unknown",
        )
        node = _node(target_scope, target_document, target_section)
        if node in path:
            item["render_state"] = "cycle"
        elif len(path) > MAX_DEPTH:
            item["render_state"] = "depth_limit"
        elif len(target_body.content) > self.chars:
            item["render_state"] = "budget_limit"
        else:
            self.chars -= len(target_body.content)
            if self.include_content:
                item["markdown"] = target_body.content
                item["target_markdown_offset"] = 0
                if target_section:
                    key = target_document.revision.id
                    if key not in self.offsets:
                        self.offsets[key] = SourceLines(target_document.revision.content).offsets
                    offsets = self.offsets[key]
                    line = item["target_line_offset"]
                    start = offsets[line] if 0 <= line < len(offsets) else None
                    item["target_markdown_offset"] = (
                        start
                        if start is not None and target_document.revision.content.startswith(target_body.content, start)
                        else None
                    )
            item["dependencies"], nested, nested_semantic = self._expand(
                target_scope,
                target_document,
                target_section,
                path,
            )
            target["composite_content_fingerprint"] = nested
        if item["render_state"] != "ready":
            item["truncated"] = self.cutoff = True
            nested = nested_semantic = None
        origin = target["source_scope"] if target_scope is not root else {}
        head = [
            *stable,
            target["document_key"],
            target["section_key"],
            target["content_sha256"],
            origin.get("release_id"),
            origin.get("manifest_sha256"),
            item["render_state"],
        ]
        versions = [*head, target["document_revision_id"], target["section_revision_id"], nested]
        item["dependency_fingerprint"] = signature(versions)
        item["composite_content_fingerprint"] = signature([EMBED_RESOLVER, item["source"]["content_sha256"], versions])
        return item, versions, [*head, nested_semantic]


def _normalize_patches(patches):
    from .document_embed_contracts import EmbedPatch

    return [EmbedPatch.model_validate(patch).model_dump(mode="json") for patch in patches]


def prepare_embed_edit(service, s, actor, analysis, source, previous, patches, *, reference_metadata, resolver=None):
    """Prepare embed-sidecar data in the document transaction, using its final occurrences."""
    stored, suppressed = _sidecar(previous.revision)
    if not stored and not suppressed and not patches:
        return {}
    references = reference_metadata.get("reference_sidecar", {}).get("declarations")
    if references is None:
        references = _declarations(source)
    by_id = {row["id"]: row for row in references if not row["excluded"]}
    by_range = {(pos["start_offset"], pos["end_offset"]): row for row in by_id.values() if (pos := row["source_range"])}
    saved = {row["embed_id"]: row for row in stored if row["reference_id"] in by_id}
    suppressed = set(suppressed) & by_id.keys()
    current = {
        _embed_id(ref["id"]): ref["id"]
        for ref in by_id.values()
        if embedded_href(ref["href"]) and ref["id"] not in suppressed
    }
    current.update({embed_id: item["reference_id"] for embed_id, item in saved.items()})
    catalogue = _Catalogue(service, s, actor, analysis, resolver=resolver)
    repeated = set()
    for patch in _normalize_patches(patches):
        embed_id = patch["embed_id"]
        if embed_id in repeated:
            fail("VKS_INVALID_INPUT", "同一嵌入不能在一次保存中重复修改")
        repeated.add(embed_id)
        if patch["op"] == "remove":
            ref_id = current.pop(embed_id, None)
            if ref_id is None or (patch["reference_id"] and patch["reference_id"] != ref_id):
                fail("VKS_VERSION_CONFLICT", "找不到当前嵌入位置，请刷新文档", 412)
            saved.pop(embed_id, None)
            suppressed.add(ref_id)
            continue
        if position := patch["source_range"]:
            ref = by_range.get((position["start_offset"], position["end_offset"]))
        else:
            ref = by_id.get(patch["reference_id"])
        if ref is None or (embed_id in current and current[embed_id] != ref["id"]):
            fail("VKS_VERSION_CONFLICT", "找不到当前嵌入位置，请刷新文档", 412)
        if any(key != embed_id and item["reference_id"] == ref["id"] for key, item in saved.items()):
            fail("VKS_VERSION_CONFLICT", "此引用已绑定一个嵌入声明", 412)
        declaration = EmbedDeclaration(
            embed_id=embed_id,
            reference_id=ref["id"],
            mode=patch["mode"],
            target=patch["target"],
            render=patch["render"],
        ).model_dump(mode="json")
        edge = _resolve_edge(catalogue, catalogue.root, source, ref, declaration)
        if edge.status != "resolved":
            fail("VKS_NOT_FOUND", "未找到所选范围内可读取的嵌入目标", 404)
        saved[embed_id] = declaration
        current[embed_id] = ref["id"]
        suppressed.discard(ref["id"])
    payload = {
        "version": EMBED_VERSION,
        "markdown_sha256": body_hash(source.revision),
        "items": sorted(saved.values(), key=lambda item: item["embed_id"]),
        "suppressed_reference_ids": sorted(suppressed),
    }
    return {"document_embeds": payload, "document_embeds_sha256": signature(payload)}


def carry_imported_embeds(service, s, analysis, source, previous, reference_metadata):
    payload = source.revision.metadata_json.get("document_embeds")
    if payload is None:
        return {}
    if payload.get("markdown_sha256") == body_hash(source.revision):
        _sidecar(source.revision)
        return {}
    if previous is None or payload != previous.revision.metadata_json.get("document_embeds"):
        fail("VKS_REFERENCE_INDEX_INVALID", "嵌入侧车与导入正文不匹配", 409)
    return prepare_embed_edit(
        service,
        s,
        None,
        analysis,
        source,
        previous,
        (),
        reference_metadata=reference_metadata,
    )


def _source_document(catalogue, selection, revision_id, section_id):
    document = selection.document(revision_id)
    if document is None or not catalogue.visible(document.revision):
        fail("VKS_NOT_FOUND", "未找到当前范围内可读取的文档", 404)
    section = document.sections.get(document.section_keys_by_id.get(section_id))
    if section_id and (section is None or not catalogue.visible(section)):
        fail("VKS_NOT_FOUND", "未找到当前文档内可读取的章节", 404)
    return document, section


def document_embeds(
    service, s, actor, analysis, release, document_revision_id, *, section_revision_id=None, include_content=True
):
    scope_key = (actor, analysis.id if analysis else None, release.id if release else None)
    cache = s.info.setdefault("vks_embed_catalogues", {}) if s.info.get("vks_read_only") else {}
    catalogue = cache.get(scope_key)
    if catalogue is None:
        catalogue = _Catalogue(service, s, actor, analysis, release)
        cache[scope_key] = catalogue
    document, section = _source_document(catalogue, catalogue.root, document_revision_id, section_revision_id)
    return _Projection(catalogue, include_content).read(catalogue.root, document, section)


def projected_embed_dependencies(service, s, actor, analysis, resolver, source, *, section_revision_id=None):
    catalogue = _Catalogue(service, s, actor, analysis, resolver=resolver)
    section = source.sections.get(source.section_keys_by_id.get(section_revision_id))
    if section_revision_id and section is None:
        fail("VKS_NOT_FOUND", "未找到当前文档内可读取的章节", 404)
    return _Projection(catalogue, False).read(catalogue.root, source, section)


def preview_embeds(service, actor, pid, form):
    with ReadingService(service).db() as s:
        analysis, release, _ = resolve_scope(service, s, actor, pid, form)
        if "expected_selection_version" in form:
            if release:
                fail("VKS_INVALID_INPUT", "已保存版本使用固定清单")
            service._version(analysis.selection_version, form["expected_selection_version"])
        catalogue = _Catalogue(service, s, actor, analysis, release)
        selection = catalogue.root
        document, section = _source_document(
            catalogue,
            selection,
            form["document_revision_id"],
            form.get("section_revision_id"),
        )
        overrides = None
        if "declarations" in form:
            refs = {row["id"]: row for row in _declarations(document) if not row["excluded"]}
            if len(form["declarations"]) != len({row["reference_id"] for row in form["declarations"]}):
                fail("VKS_INVALID_INPUT", "同一引用不能重复预览")
            overrides = []
            for declaration in form["declarations"]:
                if (ref := refs.get(declaration["reference_id"])) is None:
                    fail("VKS_NOT_FOUND", "未找到当前文档的引用位置", 404)
                overrides.append((ref, declaration))
        return _Projection(catalogue, form.get("include_content", True)).read(
            selection,
            document,
            section,
            overridden=overrides,
        )


def freeze_embeds(service, s, analysis, release_id, reference_snapshot, *, actor=None):
    """Commit direct edges and pin origins. Origin manifests recursively commit the remaining closure."""
    from .models import Selection

    catalogue = _Catalogue(service, s, actor, analysis)
    selection = catalogue.root
    source_ids = {
        row["source"]["document_revision_id"]
        for row in (reference_snapshot or {}).get("references", ())
        if embedded_href(row.get("href", row["raw_href"]))
    }
    source_ids.update(
        s.scalars(
            select(Revision.id)
            .join(Selection, Selection.entity_revision_id == Revision.id)
            .where(
                Selection.analysis_set_id == analysis.id,
                Revision.metadata_json["document_embeds"]["version"].as_integer() == EMBED_VERSION,
            )
        )
    )
    records = {}
    for rid in sorted(source_ids):
        document = selection.document(rid)
        if document is None or not catalogue.visible(document.revision):
            continue
        entries = []
        for ref, declaration in _render_declarations(document):
            section = document.sections.get(ref["source_section_key"])
            if section is not None and not catalogue.visible(section):
                continue
            edge = _resolve_edge(catalogue, selection, document, ref, declaration)
            record = {
                "reference": {
                    "id": ref["id"],
                    "source_section_key": ref["source_section_key"],
                    "source_range": ref["source_range"],
                    "raw_href": ref["raw_href"] if edge.status != "unavailable" else None,
                    "basis_target_content_sha256": ref["basis_target_content_sha256"]
                    if edge.status == "resolved"
                    else None,
                },
                "declaration": {key: declaration[key] for key in ("embed_id", "reference_id", "mode", "render")},
                "resolution_status": edge.status,
            }
            if edge.document:
                target = _evidence(edge.selection, edge.document, edge.section)
                record["target"] = {
                    key: target[key]
                    for key in (
                        "document_key",
                        "document_revision_id",
                        "section_key",
                        "section_revision_id",
                        "content_sha256",
                    )
                }
                if edge.selection is not selection:
                    record["origin"] = {key: target["source_scope"][key] for key in ("release_id", "manifest_sha256")}
            entries.append(record)
        if entries:
            records[rid] = entries
    return {"version": EMBED_VERSION, "release_id": release_id, "documents": records}


def embed_extension(
    service,
    s,
    actor,
    release,
    document_revision_ids=None,
    *,
    section_revision_ids=None,
    allow_revision=None,
):
    """Publish only the authorized embed projection for selected exported documents."""
    catalogue = _Catalogue(service, s, actor, None, release)
    selection = catalogue.root
    records = selection.index.embed_by_document
    if records is None:
        return None
    allowed_documents = set(document_revision_ids) if document_revision_ids is not None else None
    allowed_sections = set(section_revision_ids) if section_revision_ids is not None else None
    allowed_hosts = records.keys() if allowed_documents is None else records.keys() & allowed_documents

    def target_allowed(edge):
        target = edge.document
        section = edge.section
        if edge.selection is selection:
            if allowed_documents is not None and target.revision.id not in allowed_documents:
                return False
            if allowed_sections is not None and any(
                chapter.id not in allowed_sections for chapter in ([section] if section else target.sections.values())
            ):
                return False
        return allow_revision is None or all(
            allow_revision(row) for row in [target.revision, *([section] if section else target.sections.values())]
        )

    def source_allowed(source_scope, source, chapter):
        if source_scope is not selection or allowed_sections is None:
            return True
        return all(row.id in allowed_sections for row in ([chapter] if chapter else source.sections.values()))

    projected = {}
    for rid in sorted(allowed_hosts):
        document = selection.document(rid)
        if document is None or not catalogue.visible(document.revision):
            continue
        read = _Projection(
            catalogue,
            True,
            target_allowed=target_allowed,
            source_allowed=source_allowed,
        ).read(selection, document, None)
        projected[rid] = {key: read[key] for key in ("items", "composite_content_fingerprint", "truncated")}
        by_section = {}
        for record in records[rid]:
            ref = record["reference"]
            key = ref["source_section_key"]
            if key in document.sections:
                by_section.setdefault(key, []).append((ref, record["declaration"], record))
        fingerprints = {}
        for key, section_rows in by_section.items():
            section = document.sections[key]
            if source_allowed(selection, document, section) and catalogue.visible(section):
                # Start the traversal at this exact section. A document root
                # has different cycle detection and shares its rendering budget across sections.
                section_read = _Projection(
                    catalogue, False, target_allowed=target_allowed, source_allowed=source_allowed,
                ).read(selection, document, section, frozen_rows=section_rows)
                if fingerprint := section_read["composite_content_fingerprint"]:
                    fingerprints[section.id] = fingerprint
        projected[rid]["section_composite_content_fingerprints"] = fingerprints
    return {"version": EMBED_VERSION, "scope": selection.scope, "documents": projected}


def check_embed_snapshot_access(service, s, actor, project_id, snapshot):
    """Authorize the pinned endpoints before returning a raw snapshot manifest."""
    if not snapshot:
        return
    catalogue = None
    for records in snapshot.get("documents", {}).values():
        for row in records:
            if not (origin := row.get("origin")):
                continue
            if catalogue is None:
                release = s.scalar(
                    select(Release).where(
                        Release.id == origin["release_id"],
                        Release.project_id == project_id,
                    )
                )
                if release is None:
                    fail("VKS_FORBIDDEN", "需要读取嵌入依赖来源的权限", 403)
                catalogue = _Catalogue(service, s, actor, None, release)
            edge = _frozen_edge(catalogue, catalogue.root, row)
            if edge.status != "resolved":
                fail("VKS_FORBIDDEN", "需要读取嵌入依赖来源的权限", 403)
