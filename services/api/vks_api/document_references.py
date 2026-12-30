"""Document link declarations, rebuildable current projections and frozen snapshots."""

from __future__ import annotations

import json
import re
import unicodedata
from base64 import b64decode, urlsafe_b64encode
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from html import unescape
from itertools import chain, islice
from pathlib import PurePosixPath
from types import SimpleNamespace
from urllib.parse import urlencode

from markdown_it.common.utils import unescapeAll
from sqlalchemy import and_, delete, func, insert, inspect, or_, select
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value

from packages.analyzers.cancellation import checkpoint
from packages.analyzers.document_references import (
    MAX_REFERENCE_HREF_CHARS,
    SOURCE_PARSER_VERSION,
    declarations_for_links,
    embedded_href,
    extract,
    heading_aliases,
    selector,
    valid_binding,
    valid_reference_id,
)

from .documents import DocumentService, canonical, digest, fail
from .knowledge import document_origin
from .knowledge_locator import section_reference
from .models import (
    Analysis,
    Artifact,
    DocumentReferenceGeneration,
    DocumentReferenceIndex,
    Entity,
    Job,
    Relation,
    Revision,
    Selection,
    now,
)
from .reading import ReadingService, chunks
from .service import DomainError

RESOLVER_VERSION = "document-references-v1"
MAX_REFERENCES = 200_000
RELATED_SCAN_LIMIT = 2_048
RELATED_SCAN_PAGE = 64
RELATED_PATH_LIMIT = 64
REBUILD_INLINE_LIMIT = 2_000
RESPONSE_BUDGET = 192 * 1024
NUMBERED_PAGE_BUDGET = 3 * 1024 * 1024
_HANDBOOK_PACKAGE = re.compile(r"material\.[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
EMPTY_TARGET = {
    "document_revision_id": None,
    "section_revision_id": None,
    "document_stable_key": None,
    "section_stable_key": None,
    "content_sha256": None,
}


def signature(value):
    return digest(canonical(value))


def body_hash(row):
    return row.semantic_content_sha256 or digest(row.content)


@dataclass
class Document:
    entity: Entity
    revision: Revision
    artifact: Artifact | None
    namespace: str | None
    path: str
    sections: dict
    starts: list = field(init=False)
    section_order: list = field(init=False)
    aliases: dict | None = field(default=None, init=False)
    explicit_aliases: dict = field(default_factory=dict, init=False)
    anchors: dict = field(default_factory=dict, init=False)
    section_keys_by_id: dict = field(init=False)

    def __post_init__(self):
        self.section_order = sorted(
            (
                (line, key, row)
                for key, row in self.sections.items()
                if isinstance(line := row.locator.get("startLine") or row.locator.get("line_start"), int)
            ),
            key=lambda record: record[0],
        )
        self.starts = [item[0] for item in self.section_order]
        self.section_keys_by_id = {row.id: key for key, row in self.sections.items()}

    def section_key_at(self, line):
        if line is None:
            return None
        index = bisect_right(self.starts, line) - 1
        if index >= 0:
            _, key, row = self.section_order[index]
            if line <= (row.locator.get("endLine") or row.locator.get("line_end") or 0):
                return key
        return None

    def matches(self, fragment):
        if fragment in self.sections:
            return [fragment]
        native = self.revision.metadata_json.get("reference_native_anchors", {})
        if fragment in native or fragment in self.anchors:
            matches = native[fragment] if fragment in native else self.anchors[fragment]
            # Exact HTML anchors take precedence, including a detectable duplicate.
            return [match for match in matches if match in self.sections]
        if key := self.section_keys_by_id.get(fragment.removeprefix("section-")):
            return [key]
        if self.aliases is None:
            self.aliases = defaultdict(list)
            self.explicit_aliases = defaultdict(list)
            for key, revision in self.sections.items():
                explicit, aliases = heading_aliases(revision.name)
                for alias in explicit:
                    self.explicit_aliases[alias].append(key)
                for alias in aliases:
                    self.aliases[alias].append(key)
        return self.explicit_aliases.get(fragment) or self.aliases.get(fragment, [])


def _document(s, entity, revision, chapters, *, key_by_entity=None):
    artifact = s.get(Artifact, revision.artifact_id) if revision.artifact_id else None
    path = (
        revision.metadata_json.get("material_path")
        or revision.locator.get("path")
        or revision.locator.get("relative_path")
        or (artifact.relative_path if artifact else entity.stable_key)
    )
    section_keys = key_by_entity or {row.entity_id: s.get(Entity, row.entity_id).stable_key for row in chapters}
    return Document(
        entity,
        revision,
        artifact,
        document_origin(s, revision) or entity.stable_key,
        path,
        {section_keys[row.entity_id]: row for row in chapters},
    )


def draft_document(s, entity, artifact, content, locator, metadata, chapters):
    # This view is used before the one immutable document revision is written.
    view = SimpleNamespace(
        content=content,
        semantic_content_sha256=digest(content),
        artifact_id=artifact.id,
        locator=locator,
        metadata_json=metadata,
        id=None,
    )
    return _document(s, entity, view, chapters)


def _choice_statement(analysis_id):
    return (
        select(Entity.id, Entity.type, Entity.stable_key, Selection.entity_revision_id)
        .join(Selection, Selection.entity_id == Entity.id)
        .where(Selection.analysis_set_id == analysis_id, Entity.type.in_(("document", "section")))
        .order_by(Entity.id)
    )


def _selection_facts(s, analysis):
    return list(s.execute(_choice_statement(analysis.id)))


def _revisions_without_body(s, ids):
    retained = s.info.setdefault("vks_prefetched", {})
    ids = set(ids)
    for batch in chunks(rid for rid in ids if (Revision, rid) not in retained):
        for row in s.scalars(select(Revision).options(defer(Revision.content)).where(Revision.id.in_(batch))):
            retained[(Revision, row.id)] = row
    return {rid: retained[(Revision, rid)] for rid in ids if (Revision, rid) in retained}


def _load_documents(service, s, analysis, choices=None):
    facts = _selection_facts(s, analysis) if choices is None else choices
    reading = ReadingService(service)
    rows = _revisions_without_body(s, (row.entity_revision_id for row in facts))
    reading.preload(s, rows.values())
    key_by_entity = {row.id: row.stable_key for row in facts}
    documents, warnings = [], []
    for eid, kind, key, rid in facts:
        if kind != "document":
            continue
        entity = s.get(Entity, eid)
        revision = rows.get(rid)
        ids = revision.metadata_json.get("section_revision_ids") if revision else None
        if isinstance(ids, list) and all(r in rows for r in ids):
            chapters = [rows[r] for r in ids]
            if (
                len(set(ids)) != len(ids)
                or len(ids) != revision.metadata_json.get("section_count")
                or any(
                    chapter.project_id != analysis.project_id
                    or chapter.artifact_id != revision.artifact_id
                    or chapter.metadata_json.get("document_key") != key
                    or (element := s.get(Entity, chapter.entity_id)) is None
                    or element.type != "section"
                    or element.project_id != analysis.project_id
                    for chapter in chapters
                )
            ):
                chapters = None
        elif ids is None and revision:
            try:
                chapters = DocumentService._sections(s, entity, revision, analysis.id)
                if any(row.id not in rows for row in chapters):
                    chapters = None
            except DomainError as problem:
                if problem.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                    raise
                chapters = None
        else:
            chapters = None
        if (
            chapters is None
            or not revision
            or revision.project_id != analysis.project_id
            or entity.project_id != analysis.project_id
            or revision.entity_id != eid
        ):
            warnings.append(_warning("REFERENCE_INDEX_PARTIAL", "文档的准确章节映射不可用。", rid))
            continue
        documents.append(_document(s, entity, revision, chapters, key_by_entity=key_by_entity))
    return documents, warnings


def _wiki_names(document):
    return {
        unicodedata.normalize("NFC", name).strip()
        for name in (getattr(document.revision, "name", ""), PurePosixPath(document.path).stem)
        if name
    }


def _handbook_path(path):
    return path.startswith("handbook/")


def _handbook_origin(namespace):
    if namespace == "charge-offline-handbook":
        return "legacy"
    if namespace and _HANDBOOK_PACKAGE.fullmatch(namespace):
        return "material"
    return None


class Resolver:
    def __init__(self, documents):
        self.documents = {document.entity.stable_key: document for document in documents}
        self.by_path = defaultdict(list)
        self.by_wiki = defaultdict(list)
        self.by_handbook_path = defaultdict(list)
        for document in self.documents.values():
            self.by_path[(document.namespace, document.path)].append(document)
            if _handbook_path(document.path):
                self.by_handbook_path[document.path].append(document)
            for name in _wiki_names(document):
                self.by_wiki[(document.namespace, name)].append(document)

    def resolve(self, source, declaration):
        binding = declaration["binding"]
        if binding and "status" in binding:
            return binding["status"], binding["target_kind"], None, None, []
        pick = selector(declaration["href"], source.path) or {"unsupported": True}
        if binding or pick.get("document_key"):
            keys = binding or pick
            document = self.documents.get(keys["document_key"])
            kind = "section" if keys.get("section_key") else "document"
            if document is None:
                status = (
                    "out_of_scope" if binding and declaration.get("basis_target_content_sha256") else "missing_document"
                )
                return status, kind, None, None, []
            section = document.sections.get(keys.get("section_key"))
            return (
                "missing_section" if kind == "section" and section is None else "resolved",
                kind,
                document,
                section,
                [],
            )
        if pick.get("unsupported"):
            return "unsupported", "section" if "#" in declaration["href"] else "document", None, None, []
        fragment = pick.get("fragment")
        kind = "section" if fragment else "document"
        if pick.get("same_document"):
            matches = [source]
        elif "wiki_title" in pick:
            matches = self.by_wiki[(source.namespace, pick["wiki_title"])]
        else:
            matches = self.by_path[(source.namespace, pick["path"])]
            # The offline handbook was imported first as a source and later as a material package.
            # Reconnect exact paths only across those two layouts, when unambiguous in the project.
            if not matches and _handbook_path(source.path) and _handbook_path(pick["path"]):
                other = self.by_handbook_path.get(pick["path"], ())
                if len(other) == 1 and {
                    _handbook_origin(source.namespace), _handbook_origin(other[0].namespace)
                } == {"legacy", "material"}:
                    matches = other
        if not matches:
            return "missing_document", kind, None, None, []
        if len(matches) > 1:
            return "ambiguous", kind, None, None, [(match, None) for match in matches]
        document = matches[0]
        if not fragment:
            return "resolved", kind, document, None, []
        keys = document.matches(fragment)
        if len(keys) > 1:
            return "ambiguous", kind, document, None, [(document, document.sections[key]) for key in keys]
        if not keys:
            return "missing_section", kind, document, None, []
        return "resolved", kind, document, document.sections[keys[0]], []


def _warning(code, message, rid):
    return {"code": code, "message": message, "source_document_revision_id": rid}


def _make_declarations(document):
    revision = document.revision
    markdown = revision.content
    native = revision.metadata_json.get("reference_native_source")
    links, anchors = extract(markdown, document.path) if "[" in markdown or "<" in markdown else ([], {})
    native_links = {
        (item["start_offset"], item.get("converted_href", item["href"])): item
        for item in (native or {}).get("links", [])
        if "start_offset" in item
    }
    for link in links:
        position = link.get("source_range")
        if not position:
            continue
        start = position["start_offset"]
        native_link = native_links.get((start, link["raw_href"])) or native_links.get((start, link["href"]))
        if native_link:
            role = native_link["role"]
            link.update(role=role, origin="html", native_role=role)
            if "raw_href" in native_link:
                link.update(raw_href=native_link["raw_href"], href=native_link["href"])
    return declarations_for_links(links, document.entity.stable_key, document.section_key_at), anchors


def _declarations(document):
    """Only consume an immutable sidecar attached to these exact source bytes."""
    revision = document.revision
    metadata = revision.metadata_json
    sidecar = metadata.get("reference_sidecar")
    if sidecar is None:
        return _make_declarations(document)[0]
    if (
        not isinstance(sidecar, dict)
        or sidecar.get("version") != 1
        or sidecar.get("artifact_sha256") != (document.artifact.sha256 if document.artifact else None)
        or sidecar.get("markdown_sha256") != body_hash(revision)
        or metadata.get("reference_sidecar_sha256") != signature(sidecar)
        or not isinstance(sidecar.get("declarations"), list)
    ):
        fail("VKS_REFERENCE_INDEX_INVALID", "引用声明与原始制品或文档正文的摘要不匹配", 409)
    rows = sidecar["declarations"]
    if len(rows) > MAX_REFERENCES:
        fail("VKS_BUDGET_EXCEEDED", "单篇文档引用数量超过索引上限", 413)
    ids, occurrences = set(), set()
    body_length = None
    for row in rows:
        if (
            not isinstance(row, dict)
            or not valid_reference_id(row.get("id"))
            or row["id"] in ids
            or not valid_reference_id(row.get("occurrence_key"))
            or row["occurrence_key"] in occurrences
            or not isinstance(row.get("href"), str)
            or not isinstance(row.get("raw_href"), str)
            or row.get("role") not in {"content", "navigation"}
            or row.get("origin") not in {"markdown", "html", "explicit_binding"}
            or ("native_role" in row and (row["origin"] != "html" or row["native_role"] != row["role"]))
            or (row.get("source_section_key") is not None and row["source_section_key"] not in document.sections)
            or (
                row.get("binding") is not None
                and (
                    not isinstance(row["binding"], dict)
                    or not valid_binding(row["binding"], row.get("basis_target_content_sha256"))
                )
            )
        ):
            fail("VKS_REFERENCE_INDEX_INVALID", "引用声明或源章节身份无效", 409)
        placement = row.get("source_range")
        if placement is not None and body_length is None:
            body_length = len(revision.content)
        if placement is not None and (
            not isinstance(placement, dict)
            or placement.get("basis") != "document_markdown_unicode_codepoints"
            or type(placement.get("start_offset")) is not int
            or type(placement.get("end_offset")) is not int
            or not 0 <= placement["start_offset"] < placement["end_offset"] <= body_length
        ):
            fail("VKS_REFERENCE_INDEX_INVALID", "引用位置超出准确的源文档正文", 409)
        ids.add(row["id"])
        occurrences.add(row["occurrence_key"])
    return rows


def _bind(document, section):
    return {
        "document_key": document.entity.stable_key,
        "section_key": document.section_keys_by_id.get(section.id) if section else None,
    }


def _bind_resolved(declaration, target, section):
    return dict(
        declaration,
        binding=_bind(target, section),
        binding_origin="inferred",
        basis_target_content_sha256=declaration["basis_target_content_sha256"] or body_hash(section or target.revision),
    )


def _infer(resolver, document, declaration):
    if declaration["binding"] is not None:
        return declaration
    status, _, target, section, _ = resolver.resolve(document, declaration)
    return _bind_resolved(declaration, target, section) if status == "resolved" else declaration


def _markdown_anchors(document, anchors):
    lines = document.revision.content.splitlines()
    result = {}
    for anchor, positions in anchors.items():
        keys = []
        for line in positions:
            following = bisect_right(document.starts, line)
            if following < len(document.starts) and not any(
                value.strip() for value in lines[line : document.starts[following] - 1]
            ):
                keys.append(document.section_order[following][1])
            elif key := document.section_key_at(line):
                keys.append(key)
        result[anchor] = keys
    return result


def _source_metadata(document, rows, *, reparsed=False):
    if not rows and not document.revision.metadata_json.get("reference_sidecar"):
        return {}
    prior = document.revision.metadata_json.get("reference_sidecar")
    syntax = SOURCE_PARSER_VERSION if reparsed or not prior else prior.get("parser_version")
    sidecar = {
        "version": 1,
        **({"parser_version": syntax} if syntax is not None else {}),
        "artifact_sha256": document.artifact.sha256 if document.artifact else None,
        "markdown_sha256": body_hash(document.revision),
        "declarations": rows,
    }
    return {"reference_sidecar": sidecar, "reference_sidecar_sha256": signature(sidecar)}


def _migration_signature(row, markdown):
    position = row.get("source_range")
    origin = row["origin"]
    href = row["href"]
    if origin == "html" and position and markdown[position["start_offset"]] == "[":
        # A converted HTML link has Markdown syntax in the canonical body.
        origin = "markdown"
        href = unescapeAll(unescape(row["raw_href"]))
    return row["source_section_key"], href, row["link_text"], origin


def _line_locations(markdown):
    lines, starts, positions = [], [], defaultdict(list)
    offset = 0
    for line in markdown.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        lines.append(text)
        starts.append(offset)
        positions[text].append(offset)
        offset += len(line)
    return lines, starts, positions


def _carry(old_rows, new_rows, previous, source, *, inherit_native=False):
    if not old_rows:
        return new_rows
    old_markdown, new_markdown = previous.revision.content, source.revision.content
    old_ids = {row["id"] for row in old_rows}
    old_occurrences = {row["occurrence_key"] for row in old_rows}
    by_context, by_signature, by_position = defaultdict(list), defaultdict(list), {}
    sidecar_only = []
    for row in old_rows:
        if row["origin"] == "explicit_binding" and row["source_range"] is None:
            if row["source_section_key"] is None or row["source_section_key"] in source.sections:
                sidecar_only.append(dict(row))
            continue
        key = _migration_signature(row, old_markdown)
        by_context[key, row["anchor_text"]].append(row)
        by_signature[key].append(row)
        if position := row["source_range"]:
            by_position[key, position["start_offset"], position["end_offset"]] = row

    shared_length = min(len(old_markdown), len(new_markdown))
    prefix = next((n for n, pair in enumerate(zip(old_markdown, new_markdown)) if pair[0] != pair[1]), shared_length)
    suffix = next(
        (n for n, pair in enumerate(zip(reversed(old_markdown), reversed(new_markdown))) if pair[0] != pair[1]),
        shared_length,
    )
    shift = len(old_markdown) - len(new_markdown)
    line_locations = None

    def prior_at_range(key, row):
        nonlocal line_locations
        if key not in by_signature or not (position := row["source_range"]):
            return None
        start, end = position["start_offset"], position["end_offset"]
        in_prefix = end <= prefix
        in_suffix = start >= len(new_markdown) - suffix
        # Appending/truncating the complete body keeps its existing offsets.
        # For interior edits overlapping equal runs admit two alignments.
        if prefix == shared_length:
            return by_position.get((key, start, end)) if in_prefix else None
        if suffix == shared_length:
            return by_position.get((key, start + shift, end + shift)) if in_suffix else None
        if in_prefix and (not shift or (not in_suffix and start < len(old_markdown) - suffix)):
            return by_position.get((key, start, end))
        if in_suffix and not in_prefix and end + shift > prefix:
            return by_position.get((key, start + shift, end + shift))
        if line_locations is None:
            line_locations = _line_locations(old_markdown)[2], _line_locations(new_markdown)
        old_lines, (lines, starts, new_lines) = line_locations
        ordinal = bisect_right(starts, start) - 1
        if ordinal < 0:
            return None
        line, offset = lines[ordinal], starts[ordinal]
        matches = old_lines.get(line, ())
        if end <= offset + len(line) and len(matches) == len(new_lines[line]) == 1:
            delta = matches[0] - offset
            return by_position.get((key, start + delta, end + delta))
        return None

    keys = [_migration_signature(row, new_markdown) for row in new_rows]
    contexts = [(key, row["anchor_text"]) for key, row in zip(keys, new_rows)]
    new_counts, context_counts = Counter(keys), Counter(contexts)
    matches = [prior_at_range(key, row) for key, row in zip(keys, new_rows)]
    counts = Counter(row["id"] for row in matches if row)
    used = {rid for rid, count in counts.items() if count == 1}
    result = []
    for row, key, context, prior in zip(new_rows, keys, contexts, matches):
        if prior is None:
            if len(by_context[context]) == context_counts[context] == 1:
                prior = by_context[context][0]
            elif len(by_signature[key]) == new_counts[key] == 1:
                prior = by_signature[key][0]
            if prior and prior["id"] in used:
                prior = None
        elif counts[prior["id"]] != 1:
            prior = None
        if prior:
            used.add(prior["id"])
            row = dict(
                row,
                **{
                    field: prior[field]
                    for field in (
                        "id",
                        "occurrence_key",
                        "binding",
                        "binding_origin",
                        "basis_target_content_sha256",
                        "excluded",
                    )
                },
            )
            # Legacy/portable sidecars may predate native_role. HTML provenance
            # on an exact Markdown link identifies a converted occurrence.
            if (
                inherit_native
                and key[-1] == "markdown"
                and prior["origin"] == "html"
                and (counts[prior["id"]] == 1 or prior["anchor_text"] == row["anchor_text"])
            ):
                row.update(origin="html", role=prior["role"], native_role=prior["role"])
                if unescape(prior["raw_href"]) == row["raw_href"]:
                    row.update(raw_href=prior["raw_href"], href=prior["href"])
        else:
            candidate = row
            attempt = 0
            while candidate["id"] in old_ids or candidate["occurrence_key"] in old_occurrences:
                value = signature([row["occurrence_key"], row["source_range"], body_hash(source.revision), attempt])[
                    :40
                ]
                candidate = dict(row, id="ref-" + value, occurrence_key="occ-" + value)
                attempt += 1
            row = candidate
            old_ids.add(row["id"])
            old_occurrences.add(row["occurrence_key"])
        result.append(row)
    return result + sidecar_only


def _edited_anchors(previous, source, anchors):
    # Converted HTML IDs are absent from the Markdown. Their verified target
    # remains the same logical chapter while that chapter survives. Ordinary
    # Markdown anchor declarations are always re-read from the edited bytes.
    old = previous.revision.metadata_json.get("reference_native_anchors", {})
    old_authored = (
        _markdown_anchors(previous, extract(previous.revision.content, previous.path)[1])
        if old and "<" in previous.revision.content
        else {}
    )
    result = _markdown_anchors(source, anchors)
    for alias, keys in old.items():
        authored = Counter(old_authored.get(alias, ()))
        for key in keys:
            if authored[key]:
                authored[key] -= 1
            elif key in source.sections:
                result.setdefault(alias, []).append(key)
    return result


def prepare_source_declarations(source, previous, *, unchanged):
    old_rows = _declarations(previous)
    if unchanged:
        return old_rows, [dict(row) for row in old_rows], {}
    declarations, anchors = _make_declarations(source)
    rows = _carry(old_rows, declarations, previous, source, inherit_native=True)
    anchor_meta = {"reference_native_anchors": _edited_anchors(previous, source, anchors)}
    source.revision.metadata_json = dict(source.revision.metadata_json, **anchor_meta)
    return old_rows, rows, anchor_meta


def prepare_edit(service, s, actor, analysis, source, previous, patches, *, unchanged,
                 before=None, after=None, acknowledge=None, prepared=None):
    if prepared is None:
        prepared = prepare_source_declarations(source, previous, unchanged=unchanged)
    old_rows, projected_rows, anchor_meta = prepared
    if not projected_rows and not patches:
        return dict(_source_metadata(source, [], reparsed=not unchanged), **anchor_meta)
    if before is None or after is None:
        documents, _ = _load_documents(service, s, analysis)
        key = source.entity.stable_key
        other_documents = [document for document in documents if document.entity.stable_key != key]
        before = Resolver([*other_documents, previous])
        after = Resolver([*other_documents, source])
    rows = [dict(row) for row in projected_rows]
    old_by_id = {row["id"]: row for row in old_rows}
    by_id = {row["id"]: row for row in rows}
    requested_ids = set()
    for patch in patches:
        reference_id = patch["reference_id"]
        if reference_id in requested_ids:
            fail("VKS_INVALID_INPUT", "同一引用不能在一次保存中重复修复")
        requested_ids.add(reference_id)
        old, current = old_by_id.get(reference_id), by_id.get(reference_id)
        if not old or not current or signature(old) != patch["expected_source_declaration_sha256"]:
            fail("VKS_VERSION_CONFLICT", "源引用位置或声明已变化，请重新选择", 412)
        op = patch["op"]
        if op in {"bind", "acknowledge_content"} or patch.get("expect_target") is not None:
            target, section = _patch_target(service, s, actor, analysis, before, previous, old, patch)
        if op == "exclude":
            current["excluded"] = True
        elif op == "restore":
            current["excluded"] = False
        elif op == "unbind":
            if current["origin"] == "explicit_binding" and current["source_range"] is None:
                del by_id[reference_id]
            elif current["binding_origin"] == "explicit":
                current.update(binding=None, binding_origin=None, basis_target_content_sha256=None)
        elif op in {"bind", "acknowledge_content"}:
            keys = _bind(target, section)
            post_target = after.documents.get(keys["document_key"])
            post_section = (
                post_target.sections.get(keys["section_key"]) if post_target and section is not None else None
            )
            if post_target is None or (section is not None and post_section is None):
                fail("VKS_VERSION_CONFLICT", "目标章节会被本次文档修改移除，请重新选择", 412)
            # Binding records the selected revision. Acknowledgement accepts
            # the target body saved in this transaction.
            if op == "bind":
                current.update(
                    binding=keys,
                    binding_origin="explicit",
                    basis_target_content_sha256=body_hash(section or target.revision),
                )
            else:
                status, _, resolved, resolved_section, _ = after.resolve(source, current)
                if status != "resolved" or _bind(resolved, resolved_section) != keys:
                    fail("VKS_VERSION_CONFLICT", "源引用已指向另一目标，请重新核对", 412)
                if acknowledge:
                    acknowledge(old, target, section, post_target, post_section, patch)
                if current["binding"] is None:
                    current.update(binding=keys, binding_origin="inferred")
                current["basis_target_content_sha256"] = body_hash(post_section or post_target.revision)
        else:
            fail("VKS_INVALID_INPUT", "不支持的引用修复操作")
    rows = [_infer(after, source, row) for row in by_id.values()]
    return dict(_source_metadata(source, rows, reparsed=not unchanged), **anchor_meta)


def _patch_target(service, s, actor, analysis, resolver, previous, declaration, patch):
    if patch["op"] == "bind":
        requested = patch.get("target") or {}
        target = next(
            (row for row in resolver.documents.values() if row.revision.id == requested.get("document_revision_id")),
            None,
        )
        section_id = requested.get("section_revision_id")
        section = next((row for row in target.sections.values() if row.id == section_id), None) if target else None
        if target is None or (section_id and section is None):
            fail("VKS_NOT_FOUND", "未找到当前范围内可访问的引用目标", 404)
    else:
        status, _, target, section, _ = resolver.resolve(previous, declaration)
        if status != "resolved":
            fail("VKS_VERSION_CONFLICT", "引用目标当前无法定位，请重新核对", 412)
    if not all(
        service._visible_revision(s, actor, analysis.project_id, row)
        for row in (target.revision, *([section] if section else []))
    ):
        fail("VKS_NOT_FOUND", "未找到当前范围内可访问的引用目标", 404)
    expected = patch.get("expect_target") or {}
    actual = {
        "document_revision_id": target.revision.id,
        "section_revision_id": section.id if section else None,
        "content_sha256": body_hash(section or target.revision),
    }
    if any(
        actual.get(key) != value for key, value in expected.items() if value is not None or key == "section_revision_id"
    ):
        fail("VKS_VERSION_CONFLICT", "引用目标修订或正文已变化，请重新核对", 412)
    return target, section


def chapter_identity_map(s, actor, service, document, previous, sections, remaps):
    by_key = {s.get(Entity, revision.entity_id).stable_key: revision for revision in previous}
    selected = {}
    used = set()
    for entry in remaps:
        ordinal = entry["new_heading_ordinal"]
        prior = by_key.get(entry["section_key"])
        if prior is None or not service._visible_revision(s, actor, document.project_id, prior):
            fail("VKS_NOT_FOUND", "旧章节身份不属于可访问的当前文档修订", 404)
        if ordinal < 0 or ordinal >= len(sections) or ordinal in selected or prior.entity_id in used:
            fail("VKS_INVALID_INPUT", "章节映射位置或旧身份重复或超出文档范围")
        if (
            prior.id != entry["expected_section_revision_id"]
            or digest(sections[ordinal]["content"]) != entry["new_section_content_sha256"]
        ):
            fail("VKS_VERSION_CONFLICT", "章节身份映射的修订或新正文摘要已变化", 412)
        selected[ordinal] = prior
        used.add(prior.entity_id)
    return selected, used


def prepare_imported_documents(service, s, documents, *, extra_documents=(), prior_by_entity=None):
    """Prepare immutable sidecars after all exact identities in the batch exist."""
    all_documents = {doc.entity.stable_key: doc for doc in (*extra_documents, *documents)}
    resolver = Resolver(all_documents.values())
    output, pending = {}, []
    for document in documents:
        checkpoint()
        if document.artifact is None:
            continue
        if "reference_sidecar" in document.revision.metadata_json:
            _declarations(document)
            continue
        declarations, anchors = _make_declarations(document)
        native = _markdown_anchors(document, anchors)
        if native:
            document.anchors = native
        pending.append((document, declarations, native))
    for document, declarations, native in pending:
        checkpoint()
        key = document.entity.id
        if prior_by_entity and (previous := prior_by_entity.get(key)):
            declarations = _carry(_declarations(previous), declarations, previous, document)
        rows = [_infer(resolver, document, item) for item in declarations]
        data = _source_metadata(document, rows)
        if native:
            data["reference_native_anchors"] = dict(
                document.revision.metadata_json.get("reference_native_anchors", {}),
                **native,
            )
        if data:
            output[document.revision.id] = data
    return output


def _endpoint(document, section, *, basis=None):
    return {
        "document_revision_id": document.revision.id,
        "section_revision_id": section.id if section else None,
        "document_stable_key": document.entity.stable_key,
        "section_stable_key": _bind(document, section)["section_key"] if section else None,
        "content_sha256": basis,
    }


def _project(documents, warnings, *, affected=None, existing=(), infer_bindings=True):
    resolver = Resolver(documents)
    rows = [payload["reference"] for payload in existing]
    details = {payload["reference"]["id"]: payload["detail"] for payload in existing}
    sidecars = {}
    for document in documents:
        if affected is not None and document.revision.id not in affected:
            continue
        checkpoint()
        try:
            declarations = _declarations(document)
        except DomainError as problem:
            if problem.code not in {"VKS_REFERENCE_INDEX_INVALID", "VKS_BUDGET_EXCEEDED"}:
                raise
            warnings.append(_warning("REFERENCE_INDEX_PARTIAL", problem.message, document.revision.id))
            continue
        if len(rows) + len(declarations) > MAX_REFERENCES:
            warnings.append(_warning("REFERENCE_LIMIT_REACHED", "引用数超过当前范围的索引上限。", None))
            break
        if any(item["source_range"] is None and item["origin"] != "explicit_binding" for item in declarations):
            warnings.append(
                _warning(
                    "SOURCE_LOCATOR_UNAVAILABLE", "部分引用位置无法精确映射到规范 Markdown。", document.revision.id
                )
            )
        bound = {}
        for declaration in declarations:
            if declaration["id"] in details:
                warnings.append(
                    _warning("REFERENCE_INDEX_PARTIAL", "当前范围中有重复的引用身份。", document.revision.id)
                )
                continue
            if not 0 < len(declaration["raw_href"]) <= MAX_REFERENCE_HREF_CHARS:
                warnings.append(_warning("REFERENCE_INDEX_PARTIAL", "引用表达超出支持的长度。", document.revision.id))
                continue
            state, kind, target_doc, target_section, candidates = resolver.resolve(document, declaration)
            if infer_bindings and state == "resolved" and declaration["binding"] is None and document.artifact is not None:
                declaration = _bind_resolved(declaration, target_doc, target_section)
                bound[declaration["id"]] = declaration
            if state == "ambiguous":
                target_doc = None
            source_section = document.sections.get(declaration["source_section_key"])
            target_hash = body_hash(target_section or target_doc.revision) if state == "resolved" else None
            basis = declaration["basis_target_content_sha256"]
            content_state = ("unchanged" if basis == target_hash else "changed") if basis and target_hash else "unknown"
            row = {
                "id": declaration["id"],
                "kind": "references",
                "origin": "explicit_binding" if declaration["binding_origin"] == "explicit" else declaration["origin"],
                "source": _endpoint(document, source_section, basis=body_hash(document.revision)),
                "target": _endpoint(target_doc, target_section, basis=target_hash)
                if target_doc
                else dict(EMPTY_TARGET),
                "target_kind": kind,
                "source_range": declaration["source_range"],
                "resolution_status": state,
                "content_status": content_state,
                "excluded": declaration["excluded"],
                "raw_href": declaration["raw_href"],
                **({"href": declaration["href"]} if declaration["href"] != declaration["raw_href"] else {}),
                "basis_target_content_sha256": basis,
                "occurrence_key": declaration["occurrence_key"],
                "declaration_sha256": signature(declaration),
                "role": declaration["role"],
            }
            rows.append(row)
            details[row["id"]] = {
                "link_text": declaration["link_text"],
                "definition_range": declaration["definition_range"],
                "binding_origin": declaration["binding_origin"],
                "selector_sha256": _lookup_selector(document, declaration),
                "candidate_endpoints": [
                    {
                        **_endpoint(doc, section),
                        "content_sha256": body_hash(section or doc.revision),
                    }
                    for doc, section in candidates
                ],
            }
        if bound:
            sidecars[document.revision.id] = _source_metadata(
                document,
                [bound.get(item["id"], item) for item in declarations],
            )
    return rows, details, warnings, sidecars


def _input_fingerprint(analysis, facts):
    return signature([RESOLVER_VERSION, analysis.project_id, analysis.id, [list(row) for row in facts]])


def _lookup_selector(document, declaration):
    pick = declaration["binding"] or selector(declaration["href"], document.path) or {}
    if "document_key" in pick:
        return signature(["stable", pick["document_key"]])
    if "path" in pick:
        if _handbook_path(document.path) and _handbook_path(pick["path"]) and _handbook_origin(document.namespace):
            return signature(["handbook-path", pick["path"]])
        return signature(["path", document.namespace, pick["path"]])
    if "wiki_title" in pick:
        return signature(["wiki", document.namespace, pick["wiki_title"]])
    return signature(["unsupported"])


def _preload_source_bodies(s, documents, affected=None):
    pending = {
        doc.revision.id: doc.revision
        for doc in documents
        if (affected is None or doc.revision.id in affected) and "inline_content" in inspect(doc.revision).unloaded
    }
    for batch in chunks(pending):
        for rid, content in s.execute(select(Revision.id, Revision.inline_content).where(Revision.id.in_(batch))):
            set_committed_value(pending[rid], "inline_content", content)


def _source_lookups(s, facts, revision_ids, loaded):
    lookups = set()
    lookups.update(
        signature(["stable", key]) for _, kind, key, rid in facts if kind == "document" and rid in revision_ids
    )
    missing = revision_ids - loaded.keys()
    old = _revisions_without_body(s, missing)
    for row in old.values():
        entity = s.get(Entity, row.entity_id)
        if entity is not None:
            loaded[row.id] = _document(s, entity, row, ())
    lookups.update(
        signature(["path", doc.namespace, doc.path]) for rid in revision_ids if (doc := loaded.get(rid)) is not None
    )
    lookups.update(
        signature(["handbook-path", doc.path])
        for rid in revision_ids
        if (doc := loaded.get(rid)) is not None and _handbook_path(doc.path)
    )
    lookups.update(
        signature(["wiki", doc.namespace, name])
        for rid in revision_ids
        if (doc := loaded.get(rid)) is not None
        for name in _wiki_names(doc)
    )
    return lookups


def _dependent_sources(s, analysis, target_ids, selectors):
    result = set()
    query = (
        select(DocumentReferenceIndex.source_document_revision_id)
        .where(
            DocumentReferenceIndex.analysis_set_id == analysis.id,
        )
        .distinct()
    )
    for column, values in (
        (DocumentReferenceIndex.target_document_revision_id, target_ids),
        (DocumentReferenceIndex.selector_sha256, selectors),
    ):
        for batch in chunks(values):
            result.update(s.scalars(query.where(column.in_(batch))))
    return result


def _indexed_payloads(s, analysis, sources):
    query = select(DocumentReferenceIndex.reference_id, DocumentReferenceIndex.payload).where(
        DocumentReferenceIndex.analysis_set_id == analysis.id,
    )
    return {
        item.reference_id: item.payload
        for batch in (chunks(sources) if sources is not None else (None,))
        for item in s.execute(
            query.where(DocumentReferenceIndex.source_document_revision_id.in_(batch)) if batch is not None else query
        )
    }


def _affected_sources(s, analysis, current, previous, loaded):
    old_docs = {eid: rid for eid, kind, _, rid in previous if kind == "document"}
    new_docs = {eid: rid for eid, kind, _, rid in current if kind == "document"}
    changed = {eid for eid in old_docs.keys() | new_docs.keys() if old_docs.get(eid) != new_docs.get(eid)}
    old_chapters = {rid for _, kind, _, rid in previous if kind == "section"}
    new_chapters = {rid for _, kind, _, rid in current if kind == "section"}
    if delta := old_chapters ^ new_chapters:
        # A change in section membership can invalidate an otherwise unchanged
        # document choice. Include that document even if no source body changed.
        changed_keys = {
            key
            for batch in chunks(delta)
            for key in s.scalars(
                select(Revision.metadata_json["document_key"].as_string()).where(Revision.id.in_(batch))
            )
        }
        changed.update(eid for eid, kind, key, _ in current if kind == "document" and key in changed_keys)
    old_ids = {old_docs[eid] for eid in changed if eid in old_docs}
    new_ids = {new_docs[eid] for eid in changed if eid in new_docs}
    lookups = _source_lookups(s, current, new_ids, loaded)
    lookups.update(_source_lookups(s, previous, old_ids, loaded))
    return old_ids | new_ids | _dependent_sources(s, analysis, old_ids, lookups)


def _build(service, s, analysis, facts, previous=None, previous_count=0, *, infer_bindings=True):
    documents, warnings = _load_documents(service, s, analysis, facts)
    by_id = {doc.revision.id: doc for doc in documents}
    affected = None if previous is None else _affected_sources(s, analysis, facts, previous, dict(by_id))
    _preload_source_bodies(s, documents, affected)
    projection_options = {} if infer_bindings else {"infer_bindings": False}
    refs, details, warnings, sidecars = _project(documents, warnings, affected=affected, **projection_options)
    if affected is not None and sidecars:
        # Metadata-only adoptions may be the target of another existing link.
        # Those edges keep the same semantics but must point at the new exact
        # document revision, including candidate endpoints in ambiguity lists.
        adopted = set(sidecars)
        selectors = _source_lookups(s, facts, adopted, dict(by_id))
        dependent = _dependent_sources(s, analysis, adopted, selectors) - affected
        for payload in _indexed_payloads(s, analysis, dependent).values():
            reference = payload["reference"]
            refs.append(reference)
            details[reference["id"]] = payload["detail"]
        affected.update(dependent)
    existing = _indexed_payloads(s, analysis, affected)
    if affected is not None and len(refs) + previous_count - len(existing) > MAX_REFERENCES:
        # Preserve deterministic truncation when the complete scope exceeds its
        # occurrence budget. A partial generation always rebuilds from scratch.
        return _build(service, s, analysis, facts, infer_bindings=infer_bindings)
    refs.sort(key=lambda item: item["id"])
    warning_map = {signature(item): item for item in warnings}
    warnings = [warning_map[key] for key in sorted(warning_map)]
    return refs, details, warnings, sidecars, existing, affected


def _declaration_commitments(references):
    sources = defaultdict(list)
    for row in references:
        sources[row["source"]["document_revision_id"]].append((row["id"], row["declaration_sha256"]))
    return {rid: signature(sorted(declarations)) for rid, declarations in sources.items()}


def _sync_relations(s, analysis, references, sources=None):
    """Materialize one author-declared direction for every exact endpoint pair."""
    from uuid import NAMESPACE_URL, uuid5

    from .models import Evidence

    groups = defaultdict(list)
    for row in references:
        if row["resolution_status"] == "resolved":
            source, target = row["source"], row["target"]
            groups[
                (
                    source["section_revision_id"] or source["document_revision_id"],
                    target["section_revision_id"] or target["document_revision_id"],
                )
            ].append(row)
    query = select(Relation).where(
        Relation.analysis_set_id == analysis.id,
        Relation.relation_type == "references",
    )
    existing = {
        (row.from_revision_id, row.to_revision_id): row
        for batch in (chunks(sources) if sources is not None else (None,))
        for row in s.scalars(query.where(Relation.from_revision_id.in_(batch)) if batch is not None else query)
    }
    evidence_ids = {
        start: str(uuid5(NAMESPACE_URL, f"vks-document-reference-evidence/{analysis.id}/{start}"))
        for start, end in groups.keys() - existing.keys()
    }
    known_evidence = {
        eid
        for batch in chunks(set(evidence_ids.values()))
        for eid in s.scalars(select(Evidence.id).where(Evidence.id.in_(batch)))
    }
    relation_values = []
    for (start, end), occurrences in groups.items():
        row = existing.pop((start, end), None)
        metadata = {
            "origin": "document_reference",
            "reference_ids": [item["id"] for item in occurrences],
            "occurrence_count": len(occurrences),
        }
        excluded = all(item["excluded"] for item in occurrences)
        if row:
            if row.metadata_json != metadata or row.excluded != excluded:
                row.metadata_json, row.excluded = metadata, excluded
                row.row_version += 1
            continue
        source = s.get(Revision, start)
        artifact = s.get(Artifact, source.artifact_id) if source and source.artifact_id else None
        if not artifact:
            # The occurrence remains visible in the reference service. A generic
            # relation cannot assert evidence for an artifact-less source.
            continue
        evidence_id = evidence_ids[start]
        if evidence_id not in known_evidence:
            known_evidence.add(evidence_id)
            s.add(
                Evidence(
                    id=evidence_id,
                    project_id=analysis.project_id,
                    analysis_set_id=analysis.id,
                    artifact_id=artifact.id,
                    stable_key="document-reference." + start,
                    evidence_kind="static",
                    content_sha256=artifact.sha256,
                    locator=source.locator,
                    excerpt="",
                    claim="固定文档中的明确引用声明",
                )
            )
        relation_values.append(
            {
                "id": str(uuid5(NAMESPACE_URL, f"vks-document-reference/{analysis.id}/{start}/{end}")),
                "project_id": analysis.project_id,
                "analysis_set_id": analysis.id,
                "from_revision_id": start,
                "to_revision_id": end,
                "relation_type": "references",
                "excluded": excluded,
                "validity_status": "valid",
                "causal_basis": "not_established",
                "evidence_ids": [evidence_id],
                "reason": "固定文档中的明确引用",
                "row_version": 1,
                "metadata_json": metadata,
            }
        )
    for row in existing.values():
        s.delete(row)
    s.flush()
    if relation_values:
        from .versioning.tracking import record_reference_insertions

        s.execute(insert(Relation), relation_values)
        record_reference_insertions(s, analysis.id, relation_values)


def _matches_empty_edit(facts, previous, edit):
    old_choices, new_choices = map(set, edit)
    old_rows = {tuple(row) for row in previous}
    new_rows = {tuple(row) for row in facts}
    old_changes = old_rows - new_rows
    new_changes = new_rows - old_rows
    return all((row[0], row[3]) in old_choices for row in old_changes) and all(
        (row[0], row[3]) in new_choices for row in new_changes
    )


def refresh_index(
    service, s, analysis, *, force=False, sync_relations=True, prepared=None, infer_bindings=True, empty_edit=None
):
    """Replace the visible occurrence generation within the caller's transaction."""
    s.flush()
    facts = _selection_facts(s, analysis)
    fingerprint = _input_fingerprint(analysis, facts)
    header = s.get(DocumentReferenceGeneration, analysis.id)
    if header and header.scope_fingerprint == fingerprint and not force:
        return header
    previous = header.inputs if header and isinstance(header.inputs, dict) else {}
    previous_count = header.reference_count if header else 0
    count = s.scalar(
        select(func.count())
        .select_from(DocumentReferenceIndex)
        .where(
            DocumentReferenceIndex.analysis_set_id == analysis.id,
        )
    )
    incremental = (
        header is not None
        and not force
        and header.index_state == "ready"
        and "declarations" in previous
        and previous_count == count
    )
    if (
        prepared is None
        and empty_edit is not None
        and incremental
        and previous_count == 0
        and not previous["declarations"]
        and header.scope_fingerprint == _input_fingerprint(analysis, previous["selections"])
        and _matches_empty_edit(facts, previous["selections"], empty_edit)
    ):
        # This save already parsed the only affected source and proved it has
        # no declarations. No other selected document needs a resolver.
        references, details, warnings, existing = [], {}, [], {}
        affected = {empty_edit[0][0][1], empty_edit[1][0][1]}
    elif prepared is None:
        references, details, warnings, sidecars, existing, affected = _build(
            service,
            s,
            analysis,
            facts,
            previous["selections"] if incremental else None,
            previous_count,
            infer_bindings=infer_bindings,
        )
        if sidecars:
            _apply_sidecars(service, s, analysis, sidecars, references, details, warnings)
            s.flush()
            facts = _selection_facts(s, analysis)
            fingerprint = _input_fingerprint(analysis, facts)
    else:
        references, details, warnings = prepared
        existing = _indexed_payloads(s, analysis, None)
        affected = None
    declarations = (
        {rid: value for rid, value in previous["declarations"].items() if rid not in affected}
        if affected is not None
        else {}
    )
    declarations.update(_declaration_commitments(references))
    total = previous_count - len(existing) + len(references) if affected is not None else len(references)
    generation = signature([fingerprint, declarations, RESOLVER_VERSION])
    generated_at = header.generated_at if header and header.generation == generation else now()
    if header is None:
        header = DocumentReferenceGeneration(analysis_set_id=analysis.id, project_id=analysis.project_id)
        s.add(header)
    header.scope_fingerprint = fingerprint
    header.generation = generation
    header.index_state = "partial" if warnings else "ready"
    header.generated_at = generated_at
    header.warnings = warnings[:1000]
    header.inputs = {"selections": [list(item) for item in facts], "declarations": declarations}
    header.reference_count = total
    entries = [
        {
            "analysis_set_id": analysis.id,
            **reference_index_value(
                analysis.project_id,
                s.get(Revision, row["source"]["document_revision_id"]).entity_id,
                row,
                details[row["id"]],
            ),
        }
        for row in references
        if existing.get(row["id"]) != {"reference": row, "detail": details[row["id"]]}
    ]
    removed = (existing.keys() - {row["id"] for row in references}) | {
        row["reference_id"] for row in entries if row["reference_id"] in existing
    }
    for ids in chunks(removed):
        s.execute(
            delete(DocumentReferenceIndex).where(
                DocumentReferenceIndex.analysis_set_id == analysis.id,
                DocumentReferenceIndex.reference_id.in_(ids),
            )
        )
    for batch in chunks(entries):
        checkpoint()
        s.execute(insert(DocumentReferenceIndex), batch)
    if removed or entries:
        s.info.setdefault("v5_changed_scopes", set()).add((None, analysis.id))
    if sync_relations:
        starts = (
            None
            if affected is None
            else {
                row["source"]["section_revision_id"] or row["source"]["document_revision_id"]
                for row in [*(item["reference"] for item in existing.values()), *references]
            }
        )
        _sync_relations(s, analysis, references, starts)
    return header


def initialize_imported_documents(service, s, analysis, revisions, previous=None, *, selected):
    """Fill declarations using all imported identities before publishing the selection."""
    reading = ReadingService(service)
    revisions = list(revisions)
    reading.preload(s, revisions)
    inputs = [
        _document(s, entity, row, DocumentService._sections(s, entity, row, analysis.id))
        for row in revisions
        if (entity := s.get(Entity, row.entity_id)) is not None and entity.type == "document"
    ]
    if not inputs:
        return {}
    prior_views = {
        eid: _document(s, entity, row, DocumentService._sections(s, entity, row, analysis.id))
        for eid, row in (previous or {}).items()
        if (entity := s.get(Entity, row.entity_id)) is not None and entity.type == "document"
    }
    active, _ = _load_documents(service, s, analysis)
    if not selected:
        # A prepared package replaces its own namespace. A removed member of
        # the currently active package is not a target in the proposed package.
        replaced_namespaces = {document.namespace for document in inputs}
        active = [document for document in active if document.namespace not in replaced_namespaces]
    prepared = prepare_imported_documents(service, s, inputs, extra_documents=active, prior_by_entity=prior_views)
    from .document_embeds import carry_imported_embeds
    from .knowledge_properties import freeze_property_schema, prepare_imported_properties

    property_schema = freeze_property_schema(s, analysis.project_id)
    document_service = DocumentService(service)
    result = {}
    for source in inputs:
        original = source.revision
        properties = prepare_imported_properties(
            s, analysis.project_id, source, prior_views.get(source.entity.id), schema=property_schema,
        )
        reference_metadata = prepared.get(original.id, {})
        embeds = carry_imported_embeds(
            service, s, analysis, source, prior_views.get(source.entity.id), reference_metadata,
        )
        if not reference_metadata and not properties and not embeds:
            continue
        metadata = dict(original.metadata_json, **reference_metadata, **properties, **embeds)
        revision = document_service._revision(
            s,
            source.entity,
            source.artifact,
            original.name,
            original.content,
            original.locator,
            metadata,
        )
        result[original.id] = revision.id
        if selected:
            choice = s.get(Selection, (analysis.id, source.entity.id))
            if choice and choice.entity_revision_id == original.id:
                choice.entity_revision_id = revision.id
    return result


def reference_index_value(project_id, source_document_id, reference, detail):
    return {
        "reference_id": reference["id"],
        "project_id": project_id,
        "source_document_id": source_document_id,
        "source_document_revision_id": reference["source"]["document_revision_id"],
        "source_section_revision_id": reference["source"]["section_revision_id"],
        "target_document_revision_id": reference["target"]["document_revision_id"],
        "target_section_revision_id": reference["target"]["section_revision_id"],
        "occurrence_key": reference["occurrence_key"],
        "selector_sha256": detail["selector_sha256"],
        "resolution_status": reference["resolution_status"],
        "content_status": reference["content_status"],
        "excluded": reference["excluded"],
        "declaration_sha256": reference["declaration_sha256"],
        "payload": {"reference": reference, "detail": detail},
    }


def freeze_snapshot(service, s, analysis, release_id):
    """Freeze states and accurate endpoints without a circular manifest hash."""
    header = refresh_index(service, s, analysis, force=True)
    entries = list(
        s.scalars(
            select(DocumentReferenceIndex.payload)
            .where(
                DocumentReferenceIndex.analysis_set_id == analysis.id,
            )
            .order_by(DocumentReferenceIndex.reference_id)
        )
    )
    return (
        {
            "version": 1,
            "scope": {"project_id": analysis.project_id, "release_id": release_id},
            "generation": header.generation,
            "index_state": header.index_state,
            "generated_at": header.generated_at,
            "resolver_version": RESOLVER_VERSION,
            "references": [item["reference"] for item in entries],
            "warnings": header.warnings,
        },
        {item["reference"]["id"]: item["detail"] for item in entries},
    )


def _release_extension(service, s, release):
    # ReadingService verifies the immutable manifest digest at cache fill.
    index = ReadingService(service).index(s, release)
    snapshot = index.reference_snapshot
    if snapshot is None:
        return None, {}, None
    if not isinstance(snapshot, dict):
        fail("VKS_REFERENCE_INDEX_INVALID", "保存版本的引用清单无效", 409)
    if snapshot.get("version") != 1 or snapshot.get("resolver_version") != RESOLVER_VERSION:
        fail("VKS_REFERENCE_INDEX_UNSUPPORTED", "此保存版本的引用索引需要较新的读取器", 409)
    if (
        snapshot.get("scope") != {"project_id": release.project_id, "release_id": release.id}
        or index.reference_maps is None
        or not isinstance(index.reference_details, dict)
    ):
        fail("VKS_REFERENCE_INDEX_INVALID", "保存版本的引用范围与清单不符", 409)
    return (
        dict(snapshot, scope=dict(snapshot["scope"], manifest_sha256=release.manifest_sha256)),
        index.reference_details,
        index.reference_maps,
    )


def _visible_endpoints(service, s, actor, pid, rows, details=(), extra_ids=(), *, load_body=True):
    ids = set(extra_ids)
    for row in rows:
        for endpoint in (row["source"], row["target"]):
            ids.update(endpoint[key] for key in ("document_revision_id", "section_revision_id") if endpoint[key])
    for detail in details:
        for endpoint in detail.get("candidate_endpoints", []):
            ids.update(endpoint[key] for key in ("document_revision_id", "section_revision_id") if endpoint[key])
    reading = ReadingService(service)
    rows = reading.revision_rows(s, ids) if load_body else _revisions_without_body(s, ids).values()
    revisions = [row for row in rows if row.project_id == pid]
    reading.preload(s, revisions)
    return {row.id: row for row in revisions if service._visible_revision(s, actor, pid, row)}


def _endpoint_visible(endpoint, visible):
    return all(
        endpoint[name] is None or endpoint[name] in visible for name in ("document_revision_id", "section_revision_id")
    )


def _unavailable_sidecar(row):
    return (
        row["origin"] == "explicit_binding" and row["source_range"] is None
        and row["resolution_status"] != "resolved"
    )


def project_unavailable_source(row):
    """Keep only source text that an accessible occurrence can substantiate."""
    if not _unavailable_sidecar(row):
        return row
    result = dict(row, raw_href="(unavailable)")
    result.pop("href", None)
    return result


def _visible_reference(row, visible, detail=None):
    if not _endpoint_visible(row["source"], visible):
        return None
    if not _endpoint_visible(row["target"], visible) or any(
        not _endpoint_visible(candidate, visible) for candidate in (detail or {}).get("candidate_endpoints", [])
    ):
        row = dict(
            row,
            target=dict(EMPTY_TARGET),
            resolution_status="unavailable",
            content_status="unknown",
            basis_target_content_sha256=None,
        )
    elif row["resolution_status"] != "resolved":
        # A previously bound target may now lie outside the selected scope.
        row = dict(row, basis_target_content_sha256=None)
    return project_unavailable_source(row)


def reference_extension(service, s, actor, release):
    """Read the frozen export extension with current source and target permissions."""
    extension, details, _ = _release_extension(service, s, release)
    if extension is None:
        return None
    rows = extension["references"]
    visible = _visible_endpoints(
        service,
        s,
        actor,
        release.project_id,
        rows,
        details.values(),
        (
            warning["source_document_revision_id"]
            for warning in extension["warnings"]
            if warning["source_document_revision_id"]
        ),
    )
    warnings = [
        warning
        for warning in extension["warnings"]
        if warning["source_document_revision_id"] is None or warning["source_document_revision_id"] in visible
    ]
    return dict(
        extension,
        references=[
            projected for row in rows if (projected := _visible_reference(row, visible, details.get(row["id"])))
        ],
        warnings=warnings,
    )


def _scope(analysis, release):
    if release:
        return {"project_id": release.project_id, "release_id": release.id, "manifest_sha256": release.manifest_sha256}
    return {
        "project_id": analysis.project_id,
        "analysis_set_id": analysis.id,
        "selection_version": analysis.selection_version,
    }


def _index_data(service, s, analysis, release, *, condition=None, metadata_only=False, saved_filter=None):
    if release:
        extension, details, maps = _release_extension(service, s, release)
        if extension:
            rows = []
            if not metadata_only:
                if saved_filter:
                    direction, documents, sections = saved_filter
                    ends = (
                        ("source", "target")
                        if direction == "both"
                        else ("target" if direction == "incoming" else "source",)
                    )
                    index = "section" if sections else "document"
                    matched = {
                        row["id"]: row
                        for end in ends
                        for rid in sections or documents
                        for row in maps[(end, index)].get(rid, ())
                    }
                    rows = [matched[key] for key in sorted(matched)]
                else:
                    rows = extension["references"]
            return extension["index_state"], extension["generation"], rows, details
        return "not_available", None, [], {}
    if not analysis:
        return "not_available", None, [], {}
    from .models import InputEpoch

    header, token, count = s.execute(
        select(DocumentReferenceGeneration, select(InputEpoch.token).where(InputEpoch.id == 1).scalar_subquery(),
               select(func.count()).select_from(DocumentReferenceIndex)
               .where(DocumentReferenceIndex.analysis_set_id == analysis.id).scalar_subquery())
        .where(DocumentReferenceGeneration.analysis_set_id == analysis.id)
    ).first() or (None, None, 0)
    if header is None:
        state = "building" if _pending_rebuild(s, analysis) else "not_available"
        return state, None, [], {}

    def fingerprint():
        hints = s.info.get("vks_reference_inputs")
        if hints and hints[0] == analysis.id and not release:
            return hints[1]
        return _input_fingerprint(analysis, _selection_facts(s, analysis))

    if metadata_only and token and s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite":
        # Cache the digest, never the decision or the reference generation.
        # Both header and actual row count come from this transaction.
        key = [RESOLVER_VERSION, analysis.project_id, analysis.id, token]
        actual = service.projections.read("reference-input", key, fingerprint)
    else:
        actual = fingerprint()
    if header.scope_fingerprint != actual:
        return "building", None, [], {}
    if count != header.reference_count:
        return "error", None, [], {}
    if metadata_only:
        return header.index_state, header.generation, [], {}
    return header.index_state, header.generation, *_draft_index_rows(s, analysis.id, condition)


def _draft_index_rows(s, analysis_id, condition=None):
    """Read rows after the caller validated this snapshot with _index_data."""
    query = select(DocumentReferenceIndex.payload).where(DocumentReferenceIndex.analysis_set_id == analysis_id)
    if condition is not None:
        query = query.where(condition)
    rows = list(s.scalars(query.order_by(DocumentReferenceIndex.reference_id)))
    return (
        [item["reference"] for item in rows],
        {item["reference"]["id"]: item["detail"] for item in rows},
    )


def _draft_search_occurrences(
    s, analysis_id, document_id, section_id, check, *, direction="outgoing", document_level=False, filters=(),
):
    index = DocumentReferenceIndex
    incoming = direction == "incoming"
    document = index.target_document_revision_id if incoming else index.source_document_revision_id
    section = index.target_section_revision_id if incoming else index.source_section_revision_id
    statement = (
        select(index.reference_id, index.payload)
        .where(
            index.analysis_set_id == analysis_id,
            document == document_id,
            *filters,
        )
        .order_by(index.reference_id)
        .limit(RELATED_SCAN_PAGE)
    )
    if section_id is not None or document_level:
        statement = statement.where(section == section_id)
    yield from _draft_occurrence_pages(s, statement, check)


def _draft_occurrence_pages(s, statement, check):
    cursor = ""
    while True:
        check()
        page = s.execute(statement.where(DocumentReferenceIndex.reference_id > cursor)).all()
        for cursor, item in page:
            yield item["reference"], item["detail"]
        if len(page) < RELATED_SCAN_PAGE:
            return


def _round_robin_occurrences(queues):
    while queues:
        source = queues.popleft()
        item = next(source, None)
        if item is not None:
            queues.append(source)
            yield item


def _description(endpoint, visible):
    document = visible.get(endpoint["document_revision_id"])
    section = visible.get(endpoint["section_revision_id"])
    return {
        "document_id": document.entity_id if document else None,
        "document_revision_id": document.id if document else None,
        "document_title": document.name[:400] if document else None,
        "document_key": endpoint["document_stable_key"] if document else None,
        "document_stable_key": endpoint["document_stable_key"] if document else None,
        "section_revision_id": section.id if section else None,
        "section_title": section.name[:400] if section else None,
        "section_path": [part[:200] for part in section.metadata_json.get("heading_path", [])[:6]] if section else None,
        "section_key": endpoint["section_stable_key"] if section else None,
        "section_stable_key": endpoint["section_stable_key"] if section else None,
        "content_sha256": endpoint["content_sha256"],
    }


def _item(service, scope, row, detail, visible, direction):
    source, target = row["source"], row["target"]
    result = {
        "reference_id": row["id"],
        "direction": direction,
        "kind": row["kind"],
        "resolution_status": row["resolution_status"],
        "content_status": row["content_status"],
        "excluded": row["excluded"],
        "target_kind": row["target_kind"],
        "raw_href": row["raw_href"],
        **({"href": row["href"]} if "href" in row else {}),
        "role": row["role"],
        **({"presentation": "embed"} if embedded_href(row.get("href", row["raw_href"])) else {}),
        "origin": row["origin"],
        "occurrence_key": row["occurrence_key"],
        "source_range": row["source_range"],
        "declaration_sha256": row["declaration_sha256"],
        "source_declaration_sha256": row["declaration_sha256"],
        "basis_target_content_sha256": row["basis_target_content_sha256"],
        "link_text": "" if _unavailable_sidecar(row) else (detail.get("link_text") or "")[:400],
        "diagnostic": {
            "missing_document": "未找到目标文档。",
            "missing_section": "目标文档缺少准确章节。",
            "ambiguous": "存在多个候选，请选择一个准确目标。",
            "out_of_scope": "目标不在当前范围。",
            "unavailable": "当前身份无法读取目标。",
            "unsupported": "此引用无法使用受支持的文档位置解析。",
        }.get(row["resolution_status"]),
        "binding_origin": detail.get("binding_origin"),
        "candidates": [_description(candidate, visible) for candidate in detail.get("candidate_endpoints", [])[:8]]
        if row["resolution_status"] == "ambiguous"
        else [],
    }
    for label, endpoint in (("source", source), ("target", target)):
        result.update({f"{label}_{key}": value for key, value in _description(endpoint, visible).items()})
        rid = scope.get("release_id")
        if rid and endpoint["section_revision_id"]:
            reference = section_reference(
                service.studio_base_url,
                scope["project_id"],
                rid,
                visible[endpoint["document_revision_id"]],
                visible[endpoint["section_revision_id"]],
            )
            result.update({f"{label}_{key}": value for key, value in reference.items()})
        elif endpoint["document_revision_id"] and service.studio_base_url:
            result[f"{label}_studio_url"] = (
                service.studio_base_url
                + "#"
                + urlencode(
                    {
                        "project": scope["project_id"],
                        **({"release": rid} if rid else {"analysis": scope["analysis_set_id"]}),
                        "view": "documents",
                        "doc": endpoint["document_revision_id"],
                        **({"section": endpoint["section_revision_id"]} if endpoint["section_revision_id"] else {}),
                        "reader": "standard",
                    }
                )
            )
    position = row["source_range"]
    if position:
        content = visible[source["document_revision_id"]].content
        start, end = position["start_offset"], position["end_offset"]
        # Normalise only for counting line breaks, keeping Unicode column offsets.
        before = content[:start].replace("\r\n", "\n").replace("\r", "\n")
        line = before.count("\n") + 1
        column = len(before.rsplit("\n", 1)[-1]) + 1
        result["occurrence"] = {
            "occurrence_key": row["occurrence_key"],
            "source_range": position,
            "definition_range": detail.get("definition_range"),
            "start_line": line,
            "start_column": column,
            "end_line": line + content[start:end].replace("\r\n", "\n").replace("\r", "\n").count("\n"),
        }
        line_start = max(content.rfind("\n", 0, start), content.rfind("\r", 0, start)) + 1
        line_end = min((i for i in (content.find("\n", end), content.find("\r", end)) if i >= 0), default=len(content))
        left = max(line_start, start - 110)
        result["excerpt"] = content[left : min(line_end, left + 300)].strip()
    return result


def _cursor_page(cursor, key, items, limit):
    matched = 0
    if cursor:
        try:
            fingerprint, last = json.loads(b64decode(cursor, altchars=b"-_", validate=True))
            if fingerprint != key:
                raise ValueError
            matched = next(i + 1 for i, row in enumerate(items) if row[0]["id"] == last)
        except (ValueError, TypeError, StopIteration, UnicodeDecodeError):
            fail("VKS_REFERENCE_CURSOR_STALE", "引用索引或筛选条件已变化，请从第一页读取", 409)
    page = items[matched : matched + limit]
    truncated = matched + limit < len(items)
    cursor = urlsafe_b64encode(canonical([key, page[-1][0]["id"]]).encode()).decode() if truncated else None
    return page, cursor, truncated


def _filter_matches(row, form, *, checking=False):
    if row["excluded"] and not form.get("include_excluded"):
        return False
    if form.get("resolution_status") and row["resolution_status"] not in form["resolution_status"]:
        return False
    if form.get("content_status") and row["content_status"] not in form["content_status"]:
        return False
    if checking and not (form.get("resolution_status") or form.get("content_status")):
        return row["resolution_status"] != "resolved" or row["content_status"] == "changed" or row["excluded"]
    return True


class DocumentReferenceService:
    def __init__(self, service):
        self.service = service
        self.reading = ReadingService(service)

    def _scope(self, s, actor, pid, form):
        aid, rid = form.get("analysis_set_id"), form.get("release_id")
        if bool(aid) == bool(rid):
            fail("VKS_INVALID_INPUT", "必须明确选择一个工作草稿或保存版本")
        if aid:
            from .reading import prime_read_scope

            if s.info.get("vks_read_only"):
                prime_read_scope(s, actor, pid, aid)
            self.service.require(s, actor, pid)
            if not self.service._can(s, actor, pid, "knowledge:edit"):
                fail("VKS_SAVED_SCOPE_REQUIRED", "当前身份需要选择保存版本", 403)
        analysis, release = self.reading.baseline(s, actor, pid, aid, rid, versioned=True)
        if aid and release:
            fail("VKS_INVALID_INPUT", "此分析集合已经固定，请使用保存版本 ID")
        if not analysis:
            fail("VKS_NOT_FOUND", "未找到引用范围", 404)
        return analysis, release

    def _documents(self, s, actor, pid, analysis, release, ids):
        choices, _ = self.reading.selections(s, analysis, release)
        records = self.reading.revision_rows(s, (choices[eid] for eid in ids if eid in choices))
        self.reading.preload(s, records)
        selected = {}
        for row in records:
            item = s.get(Entity, row.entity_id)
            if item and item.type == "document" and self.service._visible_revision(s, actor, pid, row):
                selected[row.entity_id] = (item, row)
        if set(ids) != set(selected):
            fail("VKS_NOT_FOUND", "未找到当前范围内可读取的文档", 404)
        return selected, choices

    def query(self, actor, project_id, form):
        return self._read(actor, project_id, form)

    def check(self, actor, project_id, form):
        return self._read(actor, project_id, form, checking=True)

    def _read(self, actor, pid, form, *, checking=False, skip_ids=()):
        with self.reading.db() as s:
            analysis, release = self._scope(s, actor, pid, form)
            scope = _scope(analysis, release)
            if checking:
                doc_ids = form.get("document_ids") or []
                documents, _ = self._documents(s, actor, pid, analysis, release, doc_ids) if doc_ids else ({}, {})
                revision_ids = {row.id for _, row in documents.values()}
                condition = DocumentReferenceIndex.source_document_id.in_(doc_ids) if doc_ids else None
                sections = set()
            else:
                documents, choices = self._documents(s, actor, pid, analysis, release, [form["document_id"]])
                doc, revision = documents[form["document_id"]]
                revision_ids = {revision.id}
                if form["revision_id"] != revision.id:
                    fail("VKS_NOT_FOUND", "未找到当前范围内可读取的文档修订", 404)
                sections = set(form.get("section_revision_ids") or ())
                if sections:
                    ids = DocumentService.section_members(s, doc, revision, sections)
                    visible = {
                        row.id
                        for row in self.reading.revision_rows(s, ids)
                        if choices.get(row.entity_id) == row.id and self.service._visible_revision(s, actor, pid, row)
                    }
                    if visible != sections:
                        fail("VKS_NOT_FOUND", "未找到当前文档内可读取的章节修订", 404)
                outgoing = DocumentReferenceIndex.source_document_revision_id == revision.id
                incoming = DocumentReferenceIndex.target_document_revision_id == revision.id
                if sections:
                    outgoing = and_(outgoing, DocumentReferenceIndex.source_section_revision_id.in_(sections))
                    incoming = and_(incoming, DocumentReferenceIndex.target_section_revision_id.in_(sections))
                condition = {"outgoing": outgoing, "incoming": incoming, "both": or_(outgoing, incoming)}[
                    form.get("direction", "both")
                ]
            saved_filter = (
                (
                    ("outgoing" if checking else form.get("direction", "both")),
                    revision_ids,
                    sections,
                )
                if revision_ids
                else None
            )
            state, generation, rows, details = _index_data(
                self.service,
                s,
                analysis,
                release,
                condition=condition,
                saved_filter=saved_filter,
            )
            result = {
                "scope": scope,
                "index_state": state,
                "generation": generation,
                "items": [],
                "next_cursor": None,
                "truncated": False,
            }
            if checking:
                result["summary"] = None
            numbered = "page" in form
            if state not in {"ready", "partial"}:
                if form.get("cursor"):
                    fail("VKS_REFERENCE_CURSOR_STALE", "引用索引已变化，请从第一页读取", 409)
                result["reason"] = "当前范围尚未准备文档引用索引。"
                return result
            if state == "partial":
                result["reason"] = "当前范围的引用索引仅覆盖已处理部分。"
            candidates = []
            for row in rows:
                source, target = row["source"], row["target"]
                if checking:
                    if revision_ids and source["document_revision_id"] not in revision_ids:
                        continue
                    candidates.append((row, "outgoing"))
                    continue
                direction = form.get("direction", "both")
                outgoing = (
                    direction != "incoming"
                    and source["document_revision_id"] in revision_ids
                    and (not sections or source["section_revision_id"] in sections)
                )
                incoming = (
                    direction != "outgoing"
                    and target["document_revision_id"] in revision_ids
                    and (not sections or target["section_revision_id"] in sections)
                )
                if outgoing or incoming:
                    candidates.append(
                        (row, "both" if outgoing and incoming else "outgoing" if outgoing else "incoming")
                    )
            visible = _visible_endpoints(
                self.service,
                s,
                actor,
                pid,
                (row for row, _ in candidates),
                (details.get(row["id"], {}) for row, _ in candidates),
                load_body=False,
            )
            projected = []
            summary = dict.fromkeys(
                [
                    "checked_reference_count",
                    "unresolved_reference_count",
                    "changed_reference_count",
                    "excluded_reference_count",
                ],
                0,
            )
            for row, direction in candidates:
                item = _visible_reference(row, visible, details.get(row["id"]))
                if item is None or (direction == "incoming" and item["target"]["document_revision_id"] not in visible):
                    continue
                summary["checked_reference_count"] += 1
                summary["excluded_reference_count"] += int(item["excluded"])
                if not item["excluded"]:
                    summary["unresolved_reference_count"] += int(item["resolution_status"] != "resolved")
                    summary["changed_reference_count"] += int(item["content_status"] == "changed")
                if item["id"] not in skip_ids and _filter_matches(item, form, checking=checking) and (
                    not form.get("reference_id") or item["id"] == form["reference_id"]
                ):
                    projected.append((item, direction))
            if checking:
                result["summary"] = summary

            def order(entry):
                item, _ = entry
                source = visible[item["source"]["document_revision_id"]]
                position = item["source_range"]
                group = (
                    (2 if item["excluded"] else 0 if item["resolution_status"] != "resolved" else 1) if checking else 0
                )
                return (
                    group,
                    source.name.casefold(),
                    source.id,
                    position["start_offset"] if position else -1,
                    item["id"],
                )

            projected.sort(key=order)
            limit = form.get("limit", 20)
            if numbered:
                total_count = len(projected)
                page_count = (total_count + limit - 1) // limit
                page_number = min(form["page"], max(page_count, 1))
                start = (page_number - 1) * limit
                page = projected[start : start + limit]
                result["pagination"] = {
                    "page": page_number, "page_size": limit, "total_count": total_count, "total_pages": page_count,
                }
                cursor, truncated = None, False
            else:
                cursor_key = signature(
                    [scope, generation, sorted(visible), {k: v for k, v in form.items() if k != "cursor"}]
                )
                page, cursor, truncated = _cursor_page(form.get("cursor"), cursor_key, projected, limit)
            bodies = [
                visible[rid] for rid in {row["source"]["document_revision_id"] for row, _ in page}
            ]
            self.reading.preload_document_bodies(s, bodies)
            for batch in chunks(row.id for row in bodies if "inline_content" in inspect(row).unloaded):
                for rid, body in s.execute(select(Revision.id, Revision.inline_content).where(Revision.id.in_(batch))):
                    set_committed_value(visible[rid], "inline_content", body)
            budget = NUMBERED_PAGE_BUDGET if numbered else RESPONSE_BUDGET
            items, size = [], 0
            for row, direction in page:
                item = _item(self.service, scope, row, details.get(row["id"], {}), visible, direction)
                size += len(canonical(item).encode())
                if size > budget:
                    if numbered or not items:
                        fail("VKS_BUDGET_EXCEEDED", "引用详情超过单次读取预算", 413)
                    cursor = urlsafe_b64encode(canonical([cursor_key, items[-1]["reference_id"]]).encode()).decode()
                    truncated = True
                    break
                items.append(item)
            result.update(items=items, next_cursor=cursor, truncated=truncated)
            return result

    def related_in_scope(
        self, s, actor, project_id, *, analysis, release, seed_documents, existing_ids, limit,
        eligible, check,
    ):
        check()
        if release:
            extension, details, maps = _release_extension(self.service, s, release)
            if extension is None:
                return "not_available", [], False
            state = extension["index_state"]
            outgoing = maps["source", "section"]
            queues = deque(
                ((row, details.get(row["id"], {})) for row in outgoing.get(seed, ())) for seed in seed_documents
            )
        else:
            state, generation, _, _ = _index_data(self.service, s, analysis, None, metadata_only=True)
            if not generation:
                return state, [], False
            queues = deque(
                _draft_search_occurrences(s, analysis.id, document, seed, check)
                for seed, document in seed_documents.items()
            )
        if not queues or limit < 1:
            return state, [], False

        # Count outgoing occurrences from the already authorized source seeds.
        # Whether the budget is exhausted is independent of target visibility.
        rows = list(islice(_round_robin_occurrences(queues), RELATED_SCAN_LIMIT + 1))
        truncated = len(rows) > RELATED_SCAN_LIMIT
        candidates = [
            (row, detail) for row, detail in rows[:RELATED_SCAN_LIMIT]
            if seed_documents.get(row["source"]["section_revision_id"]) == row["source"]["document_revision_id"]
            and row["role"] == "content"
            and not row["excluded"]
            and row["resolution_status"] == "resolved"
        ]
        visible = _visible_endpoints(
            self.service, s, actor, project_id, (row for row, _ in candidates), load_body=False,
        )
        check()
        scope = _scope(analysis, release)
        found, selected = [], set(existing_ids)
        paths = Counter()
        added = attribution = 0
        seen_pairs = set()
        for number, (row, detail) in enumerate(candidates):
            if number % 128 == 0:
                check()
            source_id = row["source"]["section_revision_id"]
            endpoint = row["target"]["section_revision_id"] or row["target"]["document_revision_id"]
            key = source_id, endpoint
            if (
                key in seen_pairs
                or endpoint not in visible
                or not _endpoint_visible(row["source"], visible)
                or not _endpoint_visible(row["target"], visible)
                or not eligible(row["target"], visible[endpoint])
            ):
                continue
            seen_pairs.add(key)
            if endpoint not in selected:
                if added >= limit:
                    continue
                selected.add(endpoint)
                added += 1
            else:
                if attribution >= RELATED_PATH_LIMIT or paths[endpoint] >= 6:
                    continue
                paths[endpoint] += 1
                attribution += 1
            found.append(_item(self.service, scope, row, detail, visible, "outgoing"))
        return state, found, truncated

    def rebuild(self, actor, pid, analysis_set_id):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            analysis = _rebuild_analysis(s, pid, analysis_set_id, write=True)
            facts = _selection_facts(s, analysis)
            if len(facts) > REBUILD_INLINE_LIMIT:
                pending = _pending_rebuild(s, analysis)
                if pending is None:
                    pending = self.service._new_job(
                        s,
                        actor,
                        pid,
                        "document_reference_rebuild",
                        {
                            "analysis_set_id": analysis.id,
                            "selection_version": analysis.selection_version,
                        },
                    )
                return {
                    "scope": _scope(analysis, None),
                    "generation": None,
                    "index_state": "building",
                    "job_id": pending.id,
                    "reason": "引用索引正在后台重建。",
                }
            prepared = _prepare_rebuild(self.service, s, analysis, facts)
            return _install_rebuild(self.service, s, analysis, prepared, actor=actor)


def _rebuild_analysis(s, pid, aid, *, write=False):
    query = select(Analysis).where(Analysis.id == aid, Analysis.project_id == pid)
    analysis = s.scalar(query.with_for_update() if write else query)
    if analysis is None:
        fail("VKS_NOT_FOUND", "未找到工作草稿", 404)
    if analysis.state == "frozen":
        fail("VKS_STATE_CONFLICT", "保存版本使用已冻结的引用索引", 409)
    return analysis


def _pending_rebuild(s, analysis):
    return s.scalar(
        select(Job)
        .where(
            Job.project_id == analysis.project_id,
            Job.kind == "document_reference_rebuild",
            Job.state.in_(("queued", "running", "retry_wait")),
            Job.input_json["analysis_set_id"].as_string() == analysis.id,
            Job.input_json["selection_version"].as_integer() == analysis.selection_version,
        )
        .order_by(Job.created_at)
        .limit(1)
    )


def _prepare_rebuild(service, s, analysis, facts):
    documents, warnings = _load_documents(service, s, analysis, facts)
    _preload_source_bodies(s, documents)
    update_metadata = prepare_imported_documents(service, s, documents)
    for document in documents:
        if extra := update_metadata.get(document.revision.id):
            row = document.revision
            # Project temporary metadata on the exact same document and section
            # bytes. Completion will assign and remap any new document revisions.
            document.revision = SimpleNamespace(
                id=row.id,
                content=row.content,
                semantic_content_sha256=row.semantic_content_sha256,
                artifact_id=row.artifact_id,
                locator=row.locator,
                metadata_json=dict(row.metadata_json, **extra),
            )
    refs, details, warnings, sidecars = _project(documents, warnings)
    for rid, sidecar in sidecars.items():
        update_metadata[rid] = dict(update_metadata.get(rid, {}), **sidecar)
    return (
        _input_fingerprint(analysis, facts),
        update_metadata,
        sorted(refs, key=lambda row: row["id"]),
        details,
        warnings,
    )


def _apply_sidecars(service, s, analysis, update_metadata, refs, details, warnings):
    """Adopt first-time inferred targets using fresh metadata-only source revisions."""
    if not update_metadata:
        return
    remapped = {}
    document_service = DocumentService(service)
    for old_id, extra in sorted(update_metadata.items()):
        old = s.get(Revision, old_id)
        document = s.get(Entity, old.entity_id)
        choice = s.scalar(
            select(Selection)
            .where(
                Selection.analysis_set_id == analysis.id,
                Selection.entity_id == document.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not choice or choice.entity_revision_id != old.id:
            fail("VKS_VERSION_CONFLICT", "保存引用绑定期间源文档选择已变化，请重新读取", 412)
        artifact = s.get(Artifact, old.artifact_id) if old.artifact_id else None
        if artifact is None:
            fail("VKS_REFERENCE_INDEX_INVALID", "无法读取源文档的原始制品", 409)
        metadata = dict(old.metadata_json, **extra, row_version=old.metadata_json.get("row_version", 1) + 1)
        new = document_service._revision(s, document, artifact, old.name, old.content, old.locator, metadata)
        choice.entity_revision_id = new.id
        remapped[old_id] = new.id
    if remapped:
        analysis.selection_version += 1
        query = select(Relation).where(
            Relation.analysis_set_id == analysis.id,
            Relation.relation_type != "references",
        )
        affected_relations = {
            row.id: row
            for batch in chunks(remapped)
            for row in s.scalars(
                query.where(
                    or_(
                        Relation.from_revision_id.in_(batch),
                        Relation.to_revision_id.in_(batch),
                    )
                )
            )
        }
        for row in affected_relations.values():
            before = row.from_revision_id, row.to_revision_id
            after = tuple(remapped.get(rid, rid) for rid in before)
            if after != before:
                row.from_revision_id, row.to_revision_id = after
                row.row_version += 1
        for row in refs:
            for endpoint in (row["source"], row["target"], *details[row["id"]]["candidate_endpoints"]):
                rid = endpoint["document_revision_id"]
                if rid in remapped:
                    endpoint["document_revision_id"] = remapped[rid]
        for warning in warnings:
            rid = warning["source_document_revision_id"]
            if rid in remapped:
                warning["source_document_revision_id"] = remapped[rid]


def _rebuild_repair_summary(service, s, actor, analysis, refs, details):
    state, _, before, previous_details = _index_data(service, s, analysis, None)
    # Compare the same occurrences before assigning any metadata-only revisions.
    # Both the previous and proposed endpoints must be readable by this actor.
    visible = _visible_endpoints(
        service, s, actor, analysis.project_id,
        chain(before, refs), chain(previous_details.values(), details.values()), load_body=False,
    )
    formerly_unresolved = {
        visible_ref["id"]
        for row in before
        if (visible_ref := _visible_reference(row, visible, previous_details.get(row["id"])))
        and not visible_ref["excluded"]
        and visible_ref["resolution_status"] not in {"resolved", "unavailable"}
    }
    repaired = checked = resolved = excluded = 0
    remaining = Counter()
    samples = {"repaired": [], "remaining": []}
    for row in refs:
        detail = details.get(row["id"], {})
        current = _visible_reference(row, visible, detail)
        if not current:
            continue
        checked += 1
        if current["excluded"]:
            excluded += 1
            continue
        status = current["resolution_status"]
        if status == "resolved":
            resolved += 1
            if current["id"] not in formerly_unresolved:
                continue
            repaired += 1
            group = "repaired"
        else:
            remaining[status] += 1
            group = "remaining"
        if len(samples[group]) < 12:
            source = visible[current["source"]["document_revision_id"]]
            target = visible.get(current["target"]["section_revision_id"] or current["target"]["document_revision_id"])
            samples[group].append({
                "label": "文档引用" if _unavailable_sidecar(current) else (detail.get("link_text") or "文档引用")[:160],
                "source_title": source.name[:240], "status": status,
                **({"target_title": target.name[:240]} if target else {}),
            })
    return {
        "repaired_count": repaired if state in {"ready", "partial"} else None,
        "remaining": dict(remaining),
        "checked_count": checked, "resolved_count": resolved, "excluded_count": excluded,
        "items": [*samples["repaired"], *samples["remaining"]],
    }


def _install_rebuild(service, s, analysis, prepared, *, actor):
    fingerprint, update_metadata, refs, details, warnings = prepared
    if fingerprint != _input_fingerprint(analysis, _selection_facts(s, analysis)):
        fail("VKS_VERSION_CONFLICT", "索引准备期间文档选择已变化，请重新重建", 412)
    repair = _rebuild_repair_summary(service, s, actor, analysis, refs, details)
    _apply_sidecars(service, s, analysis, update_metadata, refs, details, warnings)
    header = refresh_index(service, s, analysis, force=True, prepared=(refs, details, warnings))
    return {
        "scope": _scope(analysis, None), "generation": header.generation, "index_state": header.index_state,
        "repair": repair,
    }


def prepare_rebuild_job(service, actor, pid, payload):
    with ReadingService(service).db() as s:
        service.require(s, actor, pid, "knowledge:edit")
        analysis = _rebuild_analysis(s, pid, payload["analysis_set_id"])
        service._version(analysis.selection_version, payload["selection_version"])
        return _prepare_rebuild(service, s, analysis, _selection_facts(s, analysis))


def finish_rebuild_job(service, s, actor, pid, payload, prepared):
    service.require(s, actor, pid, "knowledge:edit")
    analysis = _rebuild_analysis(s, pid, payload["analysis_set_id"], write=True)
    service._version(analysis.selection_version, payload["selection_version"])
    return _install_rebuild(service, s, analysis, prepared, actor=actor)
