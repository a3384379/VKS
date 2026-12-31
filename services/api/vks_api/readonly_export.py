"""A fixed, permission-scoped library and its credential-free single-file reader.

Imported prototypes execute only inside the recipient's isolated browser frame.
Markdown, relationships and vectors are projected from VKS, never from a source
handbook's UI, scripts, storage or proprietary search index.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import tempfile
import zlib
from collections import defaultdict
from hashlib import sha256
from html import escape
from pathlib import Path

from markdown_it import MarkdownIt
from sqlalchemy import case, select

from packages.analyzers.document_references import SOURCE_PARSER_VERSION, SourceOccurrences

from .association_recovery import citation_groups
from .connector_source import ROOT
from .diagram_statistics import count_diagrams
from .documents import DocumentService
from .exports import allow_artifact, canonical, digest, document_export_choices, read_original
from .interactive import InteractiveKnowledgeService
from .models import Analysis, Artifact, Entity, Evidence, Job, Project, Release, Revision
from .prototype_edit import ordered_citation_edges
from .service import DomainError, future

# isort: split
from vks_connect.library import MAX_DATA_BYTES, MAX_FILE_BYTES, decode_envelope
from vks_connect.library_vectors import LibraryVectors
from vks_connect.local_embeddings import DIMENSIONS, MODEL, PROFILE, LocalModelError, build_local_index, encoder
from vks_connect.reference_definitions import chapter_definitions, definition_context, definition_parser

from .versioning.library_exports import DOWNLOAD_SECONDS, FIXED
from .versioning.service import VersionService


def document_images(service, s, actor, pid, revision, sections, caps, mounted_attachments=None, markdown=None,
                    *, historical=False):
    """Resolve the same exact, permission-scoped image assets as Studio."""
    from bs4 import BeautifulSoup

    from .attachments import find_attachment, raster_media

    refs = set()
    source = markdown if markdown is not None else "\n\n".join(c["content"] for c in sections)
    parser = definition_parser() if historical else MarkdownIt("commonmark")
    for token in parser.parse(source):
        for child in [token, *(token.children or [])]:
            if child.type == "image":
                refs.add(child.attrGet("src") or "")
            elif child.type in {"html_inline", "html_block"}:
                for image in BeautifulSoup(child.content, "html.parser").find_all("img", src=True):
                    refs.add(image["src"])
    images, dependencies, missing = {}, set(), 0
    for reference in sorted(refs):
        if reference.startswith("data:"):
            continue
        try:
            attachment, _ = find_attachment(s, revision, reference, mounted_attachments)
        except DomainError:
            missing += 1
            continue
        if not attachment or not allow_artifact(attachment, caps, s):
            missing += 1
            continue
        raw = read_original(service, attachment)
        try:
            media = raster_media(raw)
        except DomainError:
            missing += 1
            continue
        images[reference] = "data:" + media + ";base64," + base64.b64encode(raw).decode()
        dependencies.add(attachment.id)
    return images, dependencies, missing


def capabilities(service, s, actor, job):
    service.require(s, actor, job.project_id, "knowledge:export")
    return {
        "allowed_source": bool(job.input_json.get("include_source"))
        and service._can(s, actor, job.project_id, "source:read"),
        "allowed_confidential": service._can(s, actor, job.project_id, "source:read"),
        "allowed_trace": service._can(s, actor, job.project_id, "trace:read"),
    }


def project_references(extension, documents, rows):
    """Reduce an actor-visible frozen index to the exact material in this export."""
    from .document_references import project_unavailable_source

    documents = {doc["id"]: doc for doc in documents}
    sections = {section["id"]: section for doc in documents.values() for section in doc["sections"]}
    warnings = {
        (warning["code"], warning["source_document_revision_id"]): warning
        for warning in extension["warnings"]
        if warning["source_document_revision_id"] in documents or warning["source_document_revision_id"] is None
    }
    hashes, offsets, source_links = {}, {}, {}

    def content_hash(rid, content):
        if rid not in hashes:
            hashes[rid] = digest(content.encode())
        return hashes[rid]

    def line_offset(rid, original, content, line):
        key = rid, original
        if key not in offsets:
            offsets[key] = [0, *(match.end() for match in re.finditer(r"\r\n?|\n", content))]
        return offsets[key][line - 1] if 0 < line <= len(offsets[key]) else None

    def remap(did, doc, sid, position):
        start, end = position["start_offset"], position["end_offset"]
        if not doc["partial"]:
            return position if 0 <= start < end <= len(doc["markdown"]) else None
        original = rows[did][1].content
        for section in ([sections[sid]] if sid else doc["sections"]):
            revision = rows[section["id"]][1]
            line = revision.locator.get("startLine") or revision.locator.get("line_start") or 1
            source_start = line_offset(did, True, original, line)
            if source_start is None or start < source_start:
                continue
            relative_start = len(original[source_start:start].replace("\r\n", "\n").replace("\r", "\n"))
            selected = original[start:end].replace("\r\n", "\n").replace("\r", "\n")
            relative_end = relative_start + len(selected)
            if not 0 <= relative_start < relative_end <= len(section["content"]):
                continue
            projected_start = line_offset(did, False, doc["markdown"], section["start_line"])
            if projected_start is None:
                continue
            new_start, new_end = projected_start + relative_start, projected_start + relative_end
            if selected == doc["markdown"][new_start:new_end]:
                return {**position, "start_offset": new_start, "end_offset": new_end}
        return None

    def mark_partial(did):
        code = "SOURCE_LOCATOR_UNAVAILABLE"
        warnings.setdefault((code, did), {
            "code": code, "source_document_revision_id": did,
            "message": "引用在本次导出的正文中没有可核对的准确位置。",
        })

    references = []
    for row in extension["references"]:
        source, target = row["source"], row["target"]
        did, sid = source["document_revision_id"], source["section_revision_id"]
        doc = documents.get(did)
        if not doc or sid is not None and sid not in sections:
            continue
        original_range = row["source_range"]
        position = remap(did, doc, sid, original_range) if original_range is not None else None
        if doc["partial"] and original_range is not None and position is not None:
            if did not in source_links:
                source_links[did] = SourceOccurrences(doc["markdown"], doc.get("path") or "")
            if not source_links[did].take(row, position):
                # A reference definition or other parsing context may be outside the visible sections.
                position = None
        if doc["partial"] and position is None and (sid is None or original_range is not None):
            mark_partial(did)
            continue  # No proof the declaration was included in the projection.
        if position is None and row["origin"] != "explicit_binding":
            mark_partial(did)
        row = {**row, "source": {**source, "content_sha256": content_hash(did, doc["markdown"])}, "source_range": position}
        tid, tsid = target["document_revision_id"], target["section_revision_id"]
        if (tid is not None and tid not in documents) or (tsid is not None and tsid not in sections):
            row.update(
                target=dict.fromkeys(target), resolution_status="out_of_scope", content_status="unknown",
                basis_target_content_sha256=None,
            )
        elif row["resolution_status"] == "resolved" and tsid is None and documents[tid]["partial"]:
            row.update(target={**target, "content_sha256": content_hash(tid, documents[tid]["markdown"])},
                       content_status="unknown", basis_target_content_sha256=None)
        elif row["resolution_status"] != "resolved":
            row["basis_target_content_sha256"] = None
        references.append(project_unavailable_source(row))

    if len(references) > 200000:
        raise DomainError("VKS_BUDGET_EXCEEDED", "成品库引用数量超出限制，请缩小导出范围", 422)
    if len(warnings) > 1000:
        warnings = {key: value for key, value in warnings.items() if key[0] != "SOURCE_LOCATOR_UNAVAILABLE"}
        warnings = dict(list(warnings.items())[:999])
        mark_partial(None)
    if extension["index_state"] == "partial" and not warnings:
        code = "REFERENCE_INDEX_PARTIAL"
        warnings[code, None] = {"code": code, "message": "保存版本的引用索引只覆盖已处理内容。", "source_document_revision_id": None}
    # A new export can represent an old immutable revision. Mark the syntax
    # only when every included source was indexed with the current parser.
    source_ids = {row["source"]["document_revision_id"] for row in references}
    if all(
        did in rows and getattr(rows[did][1], "metadata_json", {}).get("reference_sidecar", {}).get("parser_version")
        == SOURCE_PARSER_VERSION
        for did in source_ids
    ):
        extension = dict(extension, source_parser_version=SOURCE_PARSER_VERSION)
    return {**extension, "index_state": "partial" if warnings else "ready", "references": references, "warnings": list(warnings.values())}


def _reference_bindings(
    service, s, actor, pid, caps, rows, choices, section_ids, package_ids, source_edges,
    visible_edge, cutoff, revisions, artifacts, relation_ids, evidence_ids,
):
    """Keep review-only module notes out of current bindings, graph inputs and model context."""
    from .explanation_batches import saved_explanations
    from .reading import ReadingService, chunks

    anchors = []
    citations = defaultdict(list)
    for edge in source_edges:
        if edge["excluded"]:
            continue
        if edge["relation_type"] == "supported_by_section":
            citations[edge["from_revision_id"]].append(edge)
        if edge["relation_type"] != "has_business_point" or edge["validity_status"] != "stale":
            continue
        if edge["from_revision_id"] not in rows or edge["to_revision_id"] not in rows:
            continue
        action = rows[edge["from_revision_id"]][1]
        anchor = action.metadata_json.get("interactive_anchor", {})
        if (anchor.get("package_id") in package_ids and anchor["target"].get("selector") == "body"
                and visible_edge(edge)):
            anchors.append((edge, action, anchor, rows[edge["to_revision_id"]][1]))
    if not anchors:
        return []

    # Follow immutable entity identities only. Never use title search to repair citations.
    ids = {e["to_revision_id"] for _, _, _, point in anchors for e in citations[point.id]}
    ids.update(rid for _, _, _, point in anchors for rid in point.metadata_json.get("citation_revision_ids", []))
    old = {r.id: r for r in ReadingService(service).revision_rows(s, ids, metadata_only=True)}
    history = defaultdict(list)
    for batch in chunks({action.entity_id for _, action, _, _ in anchors}):
        query = select(Revision).where(Revision.project_id == pid, Revision.entity_id.in_(batch))
        if cutoff:
            query = query.where(Revision.created_at <= cutoff)
        for revision in s.scalars(query.order_by(Revision.created_at.desc(), Revision.id.desc())):
            history[revision.entity_id].append(revision)

    result, candidates, sources = [], [], {}
    for edge, action, anchor, point in anchors:
        links = ordered_citation_edges(point, citations[point.id])
        original = point.metadata_json.get("citation_revision_ids")
        if not original or len(original) != len(links):
            continue
        # A document edit can repoint an edge without rewriting the immutable text.
        # Preserve numbering from the point, and require an authorized bijection.
        by_entity = {}
        for item in links:
            linked = old.get(item["to_revision_id"])
            if (not linked or linked.project_id != pid or linked.entity_id in by_entity
                    or item["validity_status"] not in {"valid", "stale"} or not visible_edge(item)
                    or not service._visible_revision(s, actor, pid, linked)
                    or not allow_artifact(s.get(Artifact, linked.artifact_id), caps, s)):
                break
            by_entity[linked.entity_id] = linked
        if len(by_entity) != len(original):
            continue
        mapped = {}
        for rid in original:
            prior = old.get(rid)
            if not prior or prior.project_id != pid or prior.entity_id not in by_entity:
                break
            linked = by_entity[prior.entity_id]
            if linked.name != prior.name or linked.metadata_json.get("document_key") != prior.metadata_json.get("document_key"):
                break
            current_id = choices.get(prior.entity_id)
            if current_id not in section_ids or current_id not in rows:
                break
            current = rows[current_id][1]
            if (not prior.metadata_json.get("document_key") or prior.name != current.name
                    or prior.metadata_json["document_key"] != current.metadata_json.get("document_key")
                    or not service._visible_revision(s, actor, pid, prior)
                    or not allow_artifact(s.get(Artifact, prior.artifact_id), caps, s)):
                break
            mapped[prior.id] = current_id
        if len(set(mapped.values())) != len(original):
            continue
        note = {
            "id": edge["id"], "package_id": anchor["package_id"], "target": anchor["target"],
            "scope": "module", "title": point.name, "summary": point.content,
            "section_ids": list(mapped.values()), "validity_status": "stale",
        }
        if "citation_groups" in point.metadata_json:
            groups = citation_groups(point, original)
            if not groups:
                continue
            note["citation_groups"] = [[mapped[rid] for rid in group] for group in groups]
            note["recovery"] = bool(point.metadata_json.get("citation_recovery"))
        result.append(note)
        revisions.update([action.id, point.id, *original])
        for item in [edge, *links]:
            relation_ids.add(item["id"])
            evidence_ids.update(item.get("evidence_ids", []))
        # The package can have changed. Require the same logical action, exact original
        # target, point and ordered source revisions before reading a historical answer.
        for rev in history[action.entity_id]:
            previous = rev.metadata_json.get("interactive_anchor", {})
            if (not rev.artifact_id or previous.get("package_id") != rev.artifact_id
                    or previous.get("target") != anchor["target"]
                    or not service._visible_revision(s, actor, pid, rev)
                    or not allow_artifact(s.get(Artifact, rev.artifact_id), caps, s)):
                continue
            key = (edge["id"], rev.id)
            candidates.append({"id": key, "point_revision_id": point.id, "section_ids": original,
                               "package_id": rev.artifact_id, "target": previous["target"]})
            sources[key] = note, mapped
    for key, (artifact_id, answer) in saved_explanations(service, s, pid, candidates, caps, cutoff=cutoff, historical=True).items():
        note, mapped = sources[key]
        if "historical_explanation" in note:
            continue
        note["historical_explanation"] = {
            "explanation": answer["explanation"], "section_ids": [mapped[rid] for rid in answer["section_ids"]],
        }
        artifacts.add(artifact_id)
        revisions.add(key[1])
    return result


def projection(
    service, s, actor, pid, release_id, caps, document_mode="project", document_ids=None, *,
    explanation_cutoff=None, include_linked_graphs=False, snapshot_override=None, frozen_graphs=None,
    modules=None, linked_graphs=None, coverage_only=False,
):
    """Read an immutable release using the same closure as Studio, before names."""
    from .attachments import mounted_attachments
    from .business_graph_export import project_business_graphs
    from .explanation_batches import saved_explanations
    from .materials import ROOT, roots
    from .reading import artifact_policy
    from .versioning.export import export_evidence, export_relation
    from .versioning.graphs import graph_workspace

    include_documents = modules is None or "documents" in modules
    include_prototype = modules is None or "prototype" in modules
    include_graphs = modules is None or "graphs" in modules
    graph_context = include_graphs and (frozen_graphs != {} or linked_graphs)
    links = InteractiveKnowledgeService(service)
    state_release = s.get(Release, release_id) if snapshot_override is None else None
    if state_release is not None and state_release.project_id == pid and state_release.storage_format == "state_root":
        from .versioning.export import release_projection

        release, choices, frozen_graphs = release_projection(
            service, s, actor, pid, state_release, saved_views=True, include_graphs=include_graphs,
        )
    elif snapshot_override is None:
        _, release, choices, _ = links.reader.scope(s, actor, pid, None, release_id)
    else:
        release, choices = snapshot_override
    # Queuing a later export cannot move an immutable release to a newer lecture.
    explanation_cutoff = min(explanation_cutoff or release.created_at, release.created_at)
    choices = document_export_choices(s, choices, document_ids)
    if document_mode not in {"project", "standard", "handbook", "original"}:
        raise DomainError("VKS_INVALID_INPUT", "文档导出方式无效", 422)
    from .document_presentation import presentation_for_release

    mode = presentation_for_release(s, release)["mode"] if document_mode == "project" else document_mode
    original_requested = include_documents and mode == "original"
    original = include_documents and mode in {"original", "auto"}
    rows = {
        row.id: (entity, row)
        for entity, row in links._rows(
            s, actor, pid, choices, metadata_only=coverage_only,
            types={"document", "section", "page"} if coverage_only else None,
        )
        if allow_artifact(s.get(Artifact, row.artifact_id) if row.artifact_id else None, caps, s)
    }
    mounted_documents = {
        r.entity_id: r.metadata_json[ROOT]
        for r in roots(s, pid, choices)
        if r.metadata_json[ROOT]["kind"] == "documents"
    }
    packages, artifacts, revisions = [], set(), set()
    candidate_packages = links._packages(s, actor, pid, choices) if include_prototype or graph_context else ()
    for package in candidate_packages:
        if package["kind"] != "prototype":
            continue
        art = s.get(Artifact, package["id"])
        if not allow_artifact(art, caps, s):
            continue
        root = s.get(Revision, package.get("revision_id")) if package.get("revision_id") else None
        members = root.metadata_json.get(ROOT, {}).get("members", []) if root else []
        if root and (
            root.id not in rows
            or any(
                not (member := s.get(Revision, rid))
                or not allow_artifact(s.get(Artifact, member.artifact_id) if member.artifact_id else None, caps, s)
                for rid in members
            )
        ):
            continue
        packages.append((package, art, root))
        artifacts.add(art.id)
        if root:
            revisions.update([root.id, *members])
    from .graph_material import graph_evidence

    documents = []
    supplement_sections = {}
    missing_images = 0
    section_ids = set()
    model_section_ids = set()
    model_artifacts = {}

    def model_eligible(artifact_id):
        if not artifact_id:
            return False
        if artifact_id not in model_artifacts:
            artifact = s.get(Artifact, artifact_id)
            policy = artifact_policy(s, artifact)
            model_artifacts[artifact_id] = bool(
                artifact and artifact.sensitivity != "confidential" and artifact.kind not in {"source", "trace", "capture"}
                and not policy.get("requires_source_read") and not policy.get("requires_trace_read")
            )
        return model_artifacts[artifact_id]

    selected_documents = [(entity, row) for entity, row in rows.values() if entity.type == "document"] if (
        include_documents or graph_context
    ) else []
    if coverage_only:
        DocumentService.prefetch_section_members(s, selected_documents)
    for entity, row in selected_documents:
        # Preserve exact, permission-filtered graph membership without putting
        # supplement files in the reader, directory, search or vector index.
        if graph_evidence(row):
            if graph_context:
                supplement_sections[row.id] = DocumentService.section_members(s, entity, row, rows.keys())
            continue
        if coverage_only:
            chapters = DocumentService.section_members(s, entity, row, rows.keys())
            if chapters:
                documents.append({"id": row.id, "title": row.name, "sections": [{"id": sid} for sid in chapters]})
            continue
        from .document_projection import readable_document

        projected = readable_document(row, DocumentService._sections(s, entity, row), set(rows))
        sections = [{**c, "id": c["revision_id"], "title": c["name"]} for c in projected["sections"]]
        if not sections:
            continue
        images = {}
        if include_documents:
            if model_eligible(row.artifact_id):
                model_section_ids.update(
                    section["id"] for section in sections if model_eligible(rows[section["id"]][1].artifact_id)
                )
            material = mounted_documents.get(row.metadata_json.get("material_package_id"), {})
            images, image_dependencies, absent = document_images(
                service, s, actor, pid, row, sections, caps, material.get("attachment_artifact_ids"),
                markdown=projected["content"],
            )
            artifacts.update(image_dependencies)
            missing_images += absent
            revisions.add(row.id)
        # Do not leak unselected/hidden chapter text through document.content.
        documents.append(
            {
                "id": row.id,
                "title": row.name,
                "package_id": row.metadata_json.get("material_package_id"),
                "namespace": row.metadata_json.get("material_package_id")
                or row.metadata_json.get("logical_source_key")
                or s.get(Artifact, row.artifact_id).snapshot_id,
                "path": row.metadata_json.get("material_path") or s.get(Artifact, row.artifact_id).relative_path,
                "images": images,
                "markdown": projected["content"],
                "diagram_count": count_diagrams(projected["content"]),
                "partial": projected["partial"],
                "sections": sections,
            }
        )
        section_ids.update(c["id"] for c in sections)
    if include_documents:
        revisions.update(section_ids)

    historical_sections, historical_definitions = {}, {}
    graph_dependencies, graph_origins = set(), set()
    managed_graphs = bool(getattr(release, "state_tree", None) and graph_workspace(
        release.state_tree, pid, release.state_root_hash,
    ))

    def remember_graph_section(saved, selected, did, sid):
        nonlocal missing_images
        if (did, sid) in historical_sections:
            return
        if coverage_only:
            historical_sections[did, sid] = None
            return
        doc, section = s.get(Revision, did), s.get(Revision, sid)
        key = saved.id, did
        if key not in historical_definitions:
            chapters = DocumentService._sections(s, s.get(Entity, doc.entity_id), doc)
            chapter_choices = (
                saved.selections_for(saved.state_tree, [part.entity_id for part in chapters])
                if getattr(saved, "graph_read", False) else selected
            )
            historical_definitions[key] = chapter_definitions(
                (part.id, part.content) for part in chapters
                if chapter_choices.get(part.entity_id) == part.id
                and part.metadata_json.get("status") != "removed"
                and service._visible_revision(s, actor, pid, part)
                and allow_artifact(s.get(Artifact, part.artifact_id), caps, s)
            )
        reference_source, reference_dependencies, _ = definition_context(
            section.id, section.content, historical_definitions[key],
        )
        graph_dependencies.update(reference_dependencies)
        images, image_dependencies, absent = document_images(
            service, s, actor, pid, doc, (), caps, mounted_attachments(s, pid, doc, selected),
            markdown=f"{section.content}\n\n{reference_source}", historical=True,
        )
        artifacts.update(image_dependencies)
        missing_images += absent
        historical_sections[did, sid] = {
            "document_revision_id": did, "section_revision_id": sid,
            "document_title": doc.name, "title": section.name, "content": section.content,
            "source_release": saved.release_no, "images": images,
            "body_sha256": sha256(section.content.encode("utf-8")).hexdigest(),
        }
        if reference_source:
            historical_sections[did, sid]["reference_source"] = reference_source

    def project_graphs(bindings):
        if not include_graphs:
            return []
        return project_business_graphs(
            service, s, actor, pid, release, choices, documents, [{"id": art.id} for _, art, _ in packages], bindings,
            include_linked_graphs=include_linked_graphs, frozen_graphs=frozen_graphs, linked_graphs=linked_graphs,
            dependencies=graph_dependencies, origins=graph_origins, caps=caps,
            include_documents=include_documents, include_prototype=include_prototype, versioned_graphs=managed_graphs,
            allow_historical=not document_ids, historical_section=remember_graph_section,
            supplement_sections=supplement_sections,
        )

    def project_native_documents():
        if not original:
            return [], []
        from .native_export import project_originals

        native, warnings, native_revisions, native_artifacts = project_originals(
            service, s, actor, pid, choices, links, rows, documents, caps, warn_missing=original_requested,
        )
        revisions.update(native_revisions)
        artifacts.update(native_artifacts)
        return native, warnings

    def reader_mode(native):
        return "original" if native else ("handbook" if mode == "handbook" else "standard")

    if coverage_only:
        graphs = project_graphs([])
        historical_count = sum(did not in supplement_sections for did, _ in historical_sections)
        preview = {"graphs": len(graphs), "historical_sections": historical_count, "warnings": []}
        if include_documents:
            native, _ = project_native_documents()
            fallback = sorted(doc["title"] for doc in documents if not doc.get("native")) if original else []
            preview["documents"] = {
                "mode": reader_mode(native),
                "original_documents": sum(len(bundle["document_ids"]) for bundle in native),
                "fallback_documents": len(fallback) if native or original_requested else 0,
                "fallback_titles": fallback[:5] if native or original_requested else [],
            }
        return preview, {}, []

    package_ids = {p["id"] for p, _, _ in packages}
    source_edges = (
        service._relations(s, s.get(Analysis, release.analysis_set_id), release)
        if include_documents and include_prototype else ()
    )
    def visible_edge(edge):
        return service._visible_relation(s, actor, pid, export_relation(release, edge)) and all(
            (ev := export_evidence(s, release, eid))
            and service._visible_evidence(s, actor, pid, ev)
            and allow_artifact(s.get(Artifact, ev.artifact_id), caps, s)
            for eid in edge.get("evidence_ids", [])
        )

    edges = [
        edge for edge in source_edges
        if edge["from_revision_id"] in rows and edge["to_revision_id"] in rows
        and not edge["excluded"] and edge["validity_status"] == "valid" and visible_edge(edge)
    ]
    citation_edges = {}
    for edge in edges:
        if edge["relation_type"] == "supported_by_section" and edge["to_revision_id"] in section_ids:
            citation_edges.setdefault(edge["from_revision_id"], []).append(edge)
    bindings, explanation_refs, relation_ids, evidence_ids = [], [], set(), set()
    for edge in edges:
        if edge["relation_type"] != "has_business_point":
            continue
        action = rows[edge["from_revision_id"]][1]
        anchor = action.metadata_json.get("interactive_anchor", {})
        if anchor.get("package_id") not in package_ids:
            continue
        point = rows[edge["to_revision_id"]][1]
        citations = ordered_citation_edges(point, citation_edges.get(point.id, []))
        if not citations:
            continue
        ordered_ids = [c["to_revision_id"] for c in citations]
        groups = None
        if "citation_groups" in point.metadata_json:
            groups = citation_groups(point, ordered_ids)
            if not groups:
                continue
        bindings.append(
            {
                "id": edge["id"],
                "package_id": anchor["package_id"],
                "target": anchor["target"],
                "scope": "module" if anchor["target"].get("selector") == "body" else "control",
                "title": point.name,
                "summary": point.content,
                "section_ids": ordered_ids,
                **({"citation_groups": groups, "recovery": bool(point.metadata_json.get("citation_recovery"))}
                   if groups else {}),
                "origin": point.metadata_json.get("origin", "manual"),
            }
        )
        explanation_refs.append({
            **bindings[-1], "point_revision_id": point.id,
        })
        revisions.update([action.id, point.id])
        for dep in [edge, *citations]:
            relation_ids.add(dep["id"])
            evidence_ids.update(dep.get("evidence_ids", []))
    # Snapshot relation order can differ from the order at generation.
    # Keep the answer's own citation order and require the complete source set.
    explanations = saved_explanations(
        service, s, pid, explanation_refs, caps, cutoff=explanation_cutoff, unordered=True, historical=True,
    )
    for binding in bindings:
        if saved := explanations.get(binding["id"]):
            artifact_id, answer = saved
            artifacts.add(artifact_id)
            binding["saved_explanation"] = answer
    references = _reference_bindings(
        service, s, actor, pid, caps, rows, choices, section_ids, package_ids, source_edges,
        visible_edge, explanation_cutoff, revisions, artifacts, relation_ids, evidence_ids,
    )
    for eid in evidence_ids:
        ev = s.get(Evidence, eid)
        if (
            not ev
            or not service._visible_evidence(s, actor, pid, ev)
            or not allow_artifact(s.get(Artifact, ev.artifact_id), caps, s)
        ):
            raise DomainError("VKS_FORBIDDEN", "关联出处不能用于本次导出", 403)
        artifacts.add(ev.artifact_id)
    from .document_navigation import build_navigation

    navigation_dependencies = {"revision_ids": set(), "artifact_ids": set()}
    navigation = build_navigation(
        service,
        s,
        actor,
        pid,
        choices,
        [document["id"] for document in documents],
        capabilities=caps,
        dependencies=navigation_dependencies,
    ) if include_documents else {"packages": []}
    revisions.update(navigation_dependencies["revision_ids"])
    artifacts.update(navigation_dependencies["artifact_ids"])
    native_documents, native_warnings = project_native_documents()
    for rid in revisions:
        row = s.get(Revision, rid)
        if row.artifact_id:
            artifacts.add(row.artifact_id)
    project = s.get(Project, pid)

    graphs = project_graphs(bindings)
    payload = {
        "schema_version": 1,
        "project": {"id": pid, "name": project.name},
        "snapshot": {
            "id": release.id,
            "name": release.release_no,
            "created_at": str(release.created_at),
            "sha256": release.manifest_sha256,
        },
        "prototypes": [
            {
                "id": p["id"],
                "name": p["name"],
                "format": p.get("format", "html"),
                "html": read_original(service, art).decode("utf-8-sig"),
                "targets": root.metadata_json.get(ROOT, {}).get("targets", []) if root else [],
            }
            for p, art, root in packages
        ] if include_prototype else [],
        "documents": sorted(documents, key=lambda d: d["title"]) if include_documents else [],
        "document_mode": document_mode,
        "original_requested": original_requested,
        "reader_mode": reader_mode(native_documents),
        "native_documents": native_documents,
        "bindings": bindings,
        "navigation": navigation,
        "warnings": ([f"{missing_images} 张文档引用图片未包含在可用资料中，保留原文说明。"] if missing_images else [])
        + native_warnings,
        # Recipient chooses their own connection. Never serialize publisher settings.
        "ai": {"base_url": "https://api.openai.com/v1", "protocol": "responses", "model": ""},
        "chatgpt_plan": {"section_ids": sorted(model_section_ids)},
    }
    if references:
        payload["reference_bindings"] = references
    from .document_references import reference_extension

    extension = reference_extension(service, s, actor, release) if include_documents else None
    if extension is not None:
        payload["capabilities"] = {"document_references": True, "document_references_version": 1}
        payload["document_references"] = project_references(extension, documents, rows)
    from .knowledge_workbench_export import project_workbench_extensions

    if include_documents:
        workbench, dependency_revisions = project_workbench_extensions(
            service, s, actor, release, rows, documents, caps, payload.get("document_references"),
        )
        payload.update(workbench)
        revisions.update(dependency_revisions)
        for rid in dependency_revisions:
            if artifact_id := s.get(Revision, rid).artifact_id:
                artifacts.add(artifact_id)

    if graphs:
        payload["business_graphs"] = graphs
        payload.setdefault("capabilities", {})["business_graphs_version"] = 1
        revisions.update(graph_dependencies)
        artifacts.update(row.artifact_id for rid in graph_dependencies
                         if (row := s.get(Revision, rid)) and row.artifact_id)
        if historical_sections:
            payload["graph_evidence_sections"] = list(historical_sections.values())
    deps = {
        "_export_revision_ids": sorted(revisions),
        "_export_relation_ids": sorted(relation_ids),
        "_export_evidence_ids": sorted(evidence_ids),
        "_export_artifact_ids": sorted(artifacts),
        "_export_source_snapshot_ids": [],
        "_export_navigation_scope_version": 1,
    }
    if graph_origins:
        deps["_export_graph_origin_ids"] = sorted(graph_origins)
    if state_release is not None and state_release.storage_format == "state_root":
        payload["schema_version"] = 2
        payload["snapshot"].update(
            storage_format="state_root", root_hash=state_release.root_hash, commit_id=state_release.commit_id,
        )
        payload["capabilities"] = {**payload.get("capabilities", {}), "state_root": True}
    return payload, deps, sorted(section_ids) if include_documents else []


def projection_digest(payload, dependencies):
    from hashlib import sha256

    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    result = sha256()
    for part in encoder.iterencode([payload, dependencies]):
        result.update(part.encode())
    return result.hexdigest()


def html_library(payload, *, encoded=None):
    """Embed data as inert gzip/base64 and platform-owned runtime as inline code."""
    assets = Path(__file__).with_name("reader_assets")
    assistant_assets = Path(__file__).resolve().parents[3] / "packages/assistant-runtime/src"
    from .document_assistant import embedded_assistant
    from .interactive_ai import EXPLANATION_GUIDANCE

    template = (assets / "template.html").read_text()
    if encoded is None:
        if any("diagram_count" not in doc for doc in payload.get("documents", ())):
            payload = {
                **payload,
                "documents": [
                    doc if "diagram_count" in doc else {
                        **doc,
                        "diagram_count": count_diagrams(doc.get("markdown") or "\n\n".join(
                            section.get("content", "") for section in doc.get("sections", ())
                        )),
                    }
                    for doc in payload["documents"]
                ],
            }
        data = canonical(payload)
        if len(data) > MAX_DATA_BYTES:
            raise DomainError("VKS_BUDGET_EXCEEDED", "成品库数据超出读取限制，请缩小导出范围", 422)
        encoded = base64.b64encode(gzip.compress(data, compresslevel=9, mtime=0)).decode()
    # Replacement markers occur only in platform-owned template, never in data.
    return (
        template.replace(
            "/* VKS_BUSINESS_GRAPH_CSS */",
            (assets / "business-graph.css").read_text() if payload.get("business_graphs") else "",
        )
        .replace(
            "/* VKS_BUSINESS_GRAPH_JS */",
            (assets / "business-graph.js").read_text() if payload.get("business_graphs") else "",
        )
        .replace(
            "<title>VKS 成品知识库</title>", "<title>" + escape(payload["project"]["name"]) + " · 成品知识库</title>"
        )
        .replace(
            "/* VKS_READER_CSS */",
            (assets / "reader.css").read_text() + (assets / "assistant-composer.css").read_text()
            + (assistant_assets / "source-preview.css").read_text(),
        )
        .replace("/* VKS_HANDBOOK_CSS */", (assets / "handbook.css").read_text())
        .replace("/* VKS_MARKDOWN_CSS */", (assets / "markdown-vendor.css").read_text())
        .replace("VKS_EXPLANATION_GUIDANCE", json.dumps(EXPLANATION_GUIDANCE, ensure_ascii=False).replace("<", "\\u003c"))
        .replace("VKS_READER_PAYLOAD", encoded)
        .replace("VKS_DOCUMENT_AI_SOURCE", embedded_assistant())
        .replace("/* VKS_WORKBENCH_JS */", (assets / "knowledge-workbench.js").read_text())
        .replace("/* VKS_READER_JS */", (assets / "reader.js").read_text())
        .replace("/* VKS_ASSISTANT_JS */", (assets / "assistant-runtime.js").read_text())
        .replace("/* VKS_HANDBOOK_JS */", (assets / "handbook.js").read_text())
        .replace("/* VKS_MARKDOWN_JS */", (assets / "markdown-vendor.js").read_text())
        .replace(
            "VKS_MARKDOWN_LICENSES",
            json.dumps((assets / "markdown-licenses.txt").read_text(), ensure_ascii=False).replace("<", "\\u003c"),
        )
    ).encode()


def recent_local_exports(s, job):
    return local_export_objects(
        s, job.project_id, job.created_by, job.input_json.get("release_id") or job.input_json["commit_id"],
    )


def local_export_objects(s, project_id, actor_id, release_id, *, exact=False):
    from .models import now

    version = (
        (Job.input_json["release_id"].as_string() == release_id)
        | (Job.input_json["commit_id"].as_string() == release_id)
    )
    valid_product = (
        Job.input_json[FIXED]["exporter"].as_string().is_(None)
        | (Job.result_json["download_until"].as_string() >= now())
    )
    # Use this actor's server-generated products as inputs to the newly authorized projection.
    return s.execute(
        select(Job.input_json, Job.result_json["object_key"].as_string())
        .where(
            Job.project_id == project_id,
            Job.created_by == actor_id,
            Job.kind == "export",
            Job.state == "succeeded",
            Job.input_json["format"].as_string() == "readonly_html",
            Job.input_json["local_vectors"].as_boolean().is_(True),
            Job.result_json["object_key"].as_string().is_not(None),
            valid_product,
            *([version] if exact else []),
        )
        .order_by(case((version, 1), else_=0).desc(), Job.created_at.desc(), Job.id.desc())
        .limit(8)
    ).all()


def section_inputs(payload):
    return {
        section["id"]: (doc["title"], section["title"], section["content"])
        for doc in payload["documents"]
        for section in doc["sections"]
    }


def reuse_local_export(service, candidates, payload, deps, caps):
    if not candidates:
        return None, {}
    inputs = section_inputs(payload)
    reusable, seen = {}, set()
    for arguments, key in candidates:
        identity = arguments.get("release_id") or arguments.get("commit_id")
        if len(reusable) == len(inputs) and identity != payload["snapshot"]["id"]:
            break
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key) or key in seen:
            continue
        seen.add(key)
        try:
            raw = service.objects.read(key, limit=MAX_FILE_BYTES)
            (start, end), saved = decode_envelope(raw)
            index = saved.pop("local_rag")
            if (index.get("profile"), index.get("model"), index.get("dimensions"), index.get("encoding")) != (
                PROFILE, MODEL, DIMENSIONS, "float32-le-base64"
            ):
                continue
            old_inputs = section_inputs(saved)
            if old_inputs or index["chunks"] != []:
                rows = LibraryVectors.read(index, old_inputs)
                if (
                    not rows or len(rows.chunks) != len(index["chunks"])
                    or {sid for sid, _, _ in rows.chunks} != set(old_inputs)
                ):
                    continue
        except (OSError, ValueError, TypeError, AttributeError, KeyError, EOFError, RecursionError, zlib.error):
            continue
        if (
            saved == payload
            and all(arguments.get(name) == value for name, value in {**caps, **deps}.items())
            and raw[:start] + raw[end:] == html_library(payload, encoded="")
        ):
            return key, {}
        matching = defaultdict(list)
        for row in index["chunks"]:
            matching[row["section_id"]].append(row["vector"])
        by_text = {old_inputs[sid]: vectors for sid, vectors in matching.items()}
        for sid, text in inputs.items():
            if sid not in reusable and text in by_text:
                reusable[sid] = matching[sid] if text == old_inputs.get(sid) else by_text[text]
        if identity != payload["snapshot"]["id"]:
            break
    return None, reusable


def studio_local_index(payload, validate_scope, reusable, report):
    model_dir = Path(os.getenv("VKS_LOCAL_EMBEDDING_MODEL_DIR") or ROOT / "output/vks-connect/local-model")
    try:
        documents = payload["documents"]
        model = encoder(model_dir.resolve()) if any(document["sections"] for document in documents) else None
        return build_local_index(
            documents,
            model,
            checkpoint=validate_scope,
            reusable=reusable,
            progress=lambda done, total: report("EXPORT_VECTORS", 15 + (70 * done // max(total, 1))),
        )
    except LocalModelError as error:
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", str(error), 503) from error


def project_job(service, s, actor, job, caps, *, coverage_only=False):
    from .versioning.export import commit_projection, graphs_at_root
    from .versioning.graphs import load_linked_graphs
    from .versioning.library_exports import validate
    from .versioning.state_tree import StateTree

    pid = job.project_id
    options = job.input_json
    release_id = options.get("release_id")
    source = validate(VersionService(service), s, actor, job) if FIXED in options else None
    mode = options.get("document_mode", "project")
    document_ids = options.get("document_ids")
    modules = options.get("modules")
    include_graphs = modules is None or "graphs" in modules
    if source is None:
        return projection(
            service, s, actor, pid, release_id, caps, mode, document_ids, explanation_cutoff=job.created_at,
            include_linked_graphs=options.get("include_linked_graphs", False),
        )
    if source["storage_format"] == "state_root":
        compiled, choices, graphs = commit_projection(
            service, s, actor, pid, source, include_graphs=include_graphs, graph_coverage_only=coverage_only,
        )
        result = projection(
            service, s, actor, pid, compiled.id, caps, mode, document_ids,
            explanation_cutoff=source["created_at"], snapshot_override=(compiled, choices), frozen_graphs=graphs,
            modules=modules, linked_graphs=load_linked_graphs(service, s, pid, source),
            coverage_only=coverage_only,
        )
        if not coverage_only:
            result[0]["schema_version"] = 2
            result[0].setdefault("capabilities", {})["state_root"] = True
            result[0]["snapshot"].update(storage_format="state_root", root_hash=source["root_hash"],
                                         commit_id=source["commit_id"])
    else:
        root = source.get("root_hash")
        graphs = graphs_at_root(service, s, StateTree(service.objects, s), pid, root) if root and include_graphs else {}
        result = projection(
            service, s, actor, pid, release_id, caps, mode, document_ids,
            explanation_cutoff=source["created_at"], frozen_graphs=graphs, modules=modules,
            coverage_only=coverage_only,
        )
    payload = result[0]
    if include_graphs:
        payload["warnings"].extend(source["warnings"])
        graph_count = payload["graphs"] if coverage_only else len(payload.get("business_graphs", ()))
        if not graph_count:
            payload["warnings"].append("所选版本中没有与可读证据和原型匹配的固定关联图谱。")
        elif modules is not None and "documents" not in modules:
            payload["warnings"].append("未选择文档，图谱中的原文入口将省略。")
    if coverage_only:
        return result
    if modules is not None:
        payload["modules"] = modules
    payload["provenance"] = {
        "source": source,
        "options": {key: options[key] for key in ("document_mode", "include_source", "local_vectors", "modules") if key in options},
        "included": sorted(key for key in ("prototypes", "documents", "native_documents", "bindings",
                                          "business_graphs", "knowledge_views", "document_references")
                           if payload.get(key)),
    }
    return result


def _write_library(target, payload, *, verify=None):
    marker = b"VKS_STREAM_PAYLOAD"
    head, separator, tail = html_library(payload, encoded=marker.decode()).partition(marker)
    if not separator or marker in tail:
        raise DomainError("VKS_INTERNAL_ERROR", "成品库模板缺少唯一的写入位置", 500)

    def write(data):
        if target.tell() + len(data) > MAX_FILE_BYTES:
            raise DomainError("VKS_BUDGET_EXCEEDED", "成品库文件超出插件读取限制，请缩小导出范围", 422)
        return target.write(data)

    class Base64Writer:
        remainder = b""

        def write(self, data):
            packet = self.remainder + data
            end = len(packet) - len(packet) % 3
            write(base64.b64encode(memoryview(packet)[:end]))
            self.remainder = packet[end:]
            return len(data)

        def finish(self):
            write(base64.b64encode(self.remainder))

    write(head)
    basis = Base64Writer()
    size, checkpoint = 0, 0
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with gzip.GzipFile(fileobj=basis, mode="wb", compresslevel=9, mtime=0) as stream:
        for token in encoder.iterencode(payload):
            # UTF-8 and compressed output are bounded even for large string values.
            for start in range(0, len(token), 262144):
                raw = token[start:start + 262144].encode()
                size += len(raw)
                if size > MAX_DATA_BYTES:
                    raise DomainError("VKS_BUDGET_EXCEEDED", "成品库数据超出读取限制，请缩小导出范围", 422)
                if verify and size - checkpoint >= 8 * 1024 * 1024:
                    verify()
                    checkpoint = size
                stream.write(raw)
    basis.finish()
    write(tail)


def prepare_job(service, jid, validate_scope=None, report=lambda *_: None, staging=None):
    """Network and compression run outside the knowledge transaction/worker lock."""
    from .interactive_ai import InteractiveAssistant
    from .jobs import current_actor
    from .reading import ReadingService

    report("EXPORT_PREPARE", 5)
    with ReadingService(service).db() as s:
        job = s.get(Job, jid)
        actor = current_actor(service, job.created_by, job.project_id, session=s, job=job)
        caps = capabilities(service, s, actor, job)
        pid, release_id = job.project_id, job.input_json.get("release_id")
        fixed = FIXED in job.input_json
        local_vectors = job.input_json.get("local_vectors", False)
        payload, deps, section_ids = project_job(service, s, actor, job, caps)
        before = projection_digest(payload, deps) if not fixed else None
        candidates = recent_local_exports(s, job) if local_vectors else []
    prepared = {"caps": caps, "projection_hash": before}
    if fixed:
        fields = {"prototype": "prototypes", "documents": "documents", "graphs": "business_graphs"}
        composition = {
            module: len(payload.get(fields[module], ()))
            for module in job.input_json.get("modules", fields)
        }
        prepared.update(deps=deps, snapshot=payload["snapshot"], warnings=payload["warnings"], composition=composition)
    if validate_scope:
        validate_scope()
    index = None
    if local_vectors and section_ids:
        report("EXPORT_CACHE", 12)
        object_key, reusable = reuse_local_export(service, candidates, payload, deps, caps)
        if object_key:
            report("EXPORT_VERIFY", 95)
            return {**prepared, "object_key": object_key}
        report("EXPORT_VECTORS", 15)
        index = studio_local_index(payload, validate_scope, reusable, report)
    elif not fixed:
        index = InteractiveAssistant(service).rag.export_index(
            actor, pid, release_id=release_id, section_revision_ids=section_ids, ensure=True, validate_scope=validate_scope
        )
    report("EXPORT_PACK", 88)
    if not fixed:
        with ReadingService(service).db() as s:
            job = s.get(Job, jid)
            actor = current_actor(service, job.created_by, pid, session=s, job=job)
            caps_now = capabilities(service, s, actor, job)
            latest, current_deps, _ = project_job(service, s, actor, job, caps_now)
            if caps != caps_now or before != projection_digest(latest, current_deps):
                raise DomainError("VKS_VERSION_CONFLICT", "导出期间资料或权限发生变化，请重新导出", 409)
    if validate_scope:
        validate_scope()
    if index is not None:
        payload["local_rag" if local_vectors else "rag"] = index
    if fixed and staging is not None:
        from .service import storage_full_error

        try:
            with tempfile.TemporaryFile(dir=service.data_dir) as stream:
                _write_library(stream, payload, verify=validate_scope)
                stream.seek(0)
                staged = staging.enter_context(service.objects.prepare(stream, limit=MAX_FILE_BYTES))
        except OSError as exc:
            if failure := storage_full_error(exc):
                raise failure from exc
            raise
        if validate_scope:
            validate_scope()
        report("EXPORT_VERIFY", 95)
        return {**prepared, "staged_object": staged}
    html = html_library(payload)
    if len(html) > MAX_FILE_BYTES:
        raise DomainError("VKS_BUDGET_EXCEEDED", "成品库文件超出插件读取限制，请缩小导出范围", 422)
    if validate_scope:
        validate_scope()
    report("EXPORT_VERIFY", 95)
    return {**prepared, "object_key": service._put_object(html)}


def finalize(service, s, job, prepared):
    from .jobs import current_actor

    if not prepared:
        raise DomainError("VKS_STATE_CONFLICT", "成品库未完成预构建", 409)
    actor = current_actor(service, job.created_by, job.project_id, session=s, job=job)
    caps = capabilities(service, s, actor, job)
    fixed = job.input_json.get(FIXED)
    object_key = prepared.get("object_key")
    if caps != prepared["caps"]:
        raise DomainError("VKS_VERSION_CONFLICT", "导出期间权限发生变化，请重新导出", 409)
    if fixed:
        from .object_store import ObjectCatalog
        from .versioning.library_exports import validate, validate_dependencies
        from .versioning.storage import write_fence

        write_fence(s)
        validate(VersionService(service), s, actor, job)
        deps = prepared["deps"]
        validate_dependencies(service, s, actor, job.project_id, {**job.input_json, **caps}, deps, fixed)
        release_no = prepared["snapshot"]["name"]
        if staged := prepared.get("staged_object"):
            object_key = service.objects.install(s, staged).hash
        elif not (item := s.get(ObjectCatalog, object_key)) or item.state != "available":
            raise DomainError("VKS_EXPORT_EXPIRED", "缓存成品库已失效，请重试导出", 409, retryable=True)
    else:
        payload, deps, _ = project_job(service, s, actor, job, caps)
        if projection_digest(payload, deps) != prepared["projection_hash"]:
            raise DomainError("VKS_VERSION_CONFLICT", "导出期间资料或权限发生变化，请重新导出", 409)
        release_no = payload["snapshot"]["name"]
    job.input_json = dict(job.input_json, **caps, **deps)
    result = {
        "result_refs": [{"kind": "export", "id": job.id}],
        "download_url": f"/api/v1/projects/{job.project_id}/exports/{job.id}/download",
        "object_key": object_key,
        "filename": f"vks-{release_no}-readonly.html",
        "format": "readonly_html",
    }
    if fixed:
        result.update(
            source=fixed, warnings=prepared["warnings"], download_until=future(DOWNLOAD_SECONDS),
            composition=prepared["composition"],
        )
    return result
