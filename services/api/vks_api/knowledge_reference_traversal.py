"""Authorized online adapter for exact, bounded reference traversal."""

from sqlalchemy import select

from .connector_source import ROOT  # noqa: F401 - register connector source tree
from .document_embeds import document_embeds
from .document_references import (
    _draft_search_occurrences,
    _endpoint_visible,
    _index_data,
    _release_extension,
    _visible_endpoints,
)
from .models import Revision
from .reading import ReadingService
from .service import DomainError

# isort: split
from vks_connect.reference_traversal import Edge, traverse


def related_paths(
    service,
    s,
    actor,
    pid,
    analysis,
    release,
    *,
    seeds,
    existing,
    depth,
    slots,
    eligible,
    check,
    within_view=None,
):
    """Return paths using one index generation and one global budget."""
    if release:
        extension, details, maps = _release_extension(service, s, release)
        if extension is None:
            return "not_available", None, None
        state, generation = extension["index_state"], extension["generation"]

        embedded_docs = ReadingService(service).index(s, release).embed_by_document or {}

        def occurrences(node):
            did, sid = node
            kind, key = ("section", sid) if sid else ("document", did)
            for row in maps[("source", kind)].get(key, ()):
                yield row, details.get(row["id"], {})
    else:
        state, generation, _, _ = _index_data(service, s, analysis, None, metadata_only=True)
        if not generation:
            return state, None, None

        embedded_docs = None

        def occurrences(node):
            did, sid = node
            yield from _draft_search_occurrences(s, analysis.id, did, sid, check)

    projections = {}

    def embed_items(did):
        if did in projections:
            return projections[did]
        has_embeds = (
            did in embedded_docs
            if embedded_docs is not None
            else s.scalar(
                select(Revision.id).where(
                    Revision.id == did,
                    Revision.metadata_json["document_embeds"]["version"].as_integer() == 1,
                )
            )
        )
        result = {}
        if has_embeds:
            try:
                projection = document_embeds(service, s, actor, analysis, release, did, include_content=False)
            except DomainError as exc:
                if exc.code != "VKS_NOT_FOUND":
                    raise
            else:
                result = {entry["reference_id"]: entry for entry in projection["items"]}
        projections[did] = result
        return result

    def outgoing(node):
        did, sid = node
        projected = embed_items(did)
        for row, detail in occurrences(node):
            if row["id"] not in projected:
                yield row, detail, None
        for entry in projected.values():
            if sid is None or sid == entry["source"].get("section_revision_id"):
                yield None, None, entry

    def visible_edges(page):
        check()
        valid = tuple(
            (row, detail)
            for row, detail, _ in page
            if row is not None
            and row["role"] == "content"
            and row["resolution_status"] == "resolved"
            and not row["excluded"]
        )
        endpoints = _visible_endpoints(service, s, actor, pid, (row for row, _ in valid), load_body=False)
        edges = {}
        for row, detail in valid:
            source, target = row["source"], row["target"]
            did, sid = target["document_revision_id"], target["section_revision_id"]
            if (
                not _endpoint_visible(source, endpoints)
                or not _endpoint_visible(target, endpoints)
                or not eligible(target, endpoints[sid or did], pinned=False)
                or (within_view is not None and (sid or did) not in within_view)
            ):
                continue
            step = {
                "edge_kind": "embed" if row.get("presentation") == "embed" else "explicit_reference",
                "reference_id": row["id"],
                "source_document_revision_id": source["document_revision_id"],
                "source_section_revision_id": source["section_revision_id"],
                "target_document_revision_id": did,
                "target_section_revision_id": sid,
                "content_status": row["content_status"],
            }
            edges[row["id"]] = Edge((did, sid), step)

        def embed_edge(entry):
            if entry["resolution_status"] != "resolved" or not (target := entry.get("target")):
                return None
            source = entry["source"]
            did, sid = target["document_revision_id"], target.get("section_revision_id")
            pinned = target["scope_relation"] == "pinned_dependency"
            if within_view is not None and (pinned or (sid or did) not in within_view):
                return None
            revision = s.get(Revision, sid or did)
            if revision is None or not eligible(target, revision, pinned=pinned):
                return None
            step = {
                "edge_kind": "embed",
                "reference_id": entry["reference_id"],
                "source_document_revision_id": source["document_revision_id"],
                "source_section_revision_id": source.get("section_revision_id"),
                "target_document_revision_id": did,
                "target_section_revision_id": sid,
                "content_status": entry["content_status"],
            }
            if pinned:
                step["source_scope"] = target["source_scope"]
            return Edge((did, sid), step, leaf=pinned)

        return (embed_edge(entry) if entry is not None else edges.get(row["id"]) for row, _, entry in page)

    result = traverse(seeds, existing, depth, slots, outgoing, visible_edges, checkpoint=check)
    return state, generation, result
