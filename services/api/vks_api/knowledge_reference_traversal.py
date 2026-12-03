"""Authorized online adapter for exact, bounded reference traversal."""

from .connector_source import ROOT  # noqa: F401 - register connector source tree
from .document_embeds import TraversalEmbeds
from .document_references import (
    _draft_search_occurrences,
    _endpoint_visible,
    _index_data,
    _release_extension,
    _visible_endpoints,
    body_hash,
)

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

        def occurrences(node):
            did, sid = node
            kind, key = ("section", sid) if sid else ("document", did)
            for row in maps[("source", kind)].get(key, ()):
                yield row, details.get(row["id"], {})
    else:
        state, generation, _, _ = _index_data(service, s, analysis, None, metadata_only=True)
        if not generation:
            return state, None, None

        def occurrences(node):
            did, sid = node
            yield from _draft_search_occurrences(s, analysis.id, did, sid, check)

    embeds = TraversalEmbeds(service, s, actor, analysis, release)

    def visible_edges(page):
        check()
        valid = [row for row, _ in page if row["role"] == "content" and not row["excluded"]]
        endpoints = _visible_endpoints(service, s, actor, pid, valid, load_body=False)
        for row, _ in page:
            source = row["source"]
            if row["role"] != "content" or row["excluded"] or not _endpoint_visible(source, endpoints):
                yield None
                continue
            embed = embeds.edge(row)
            origin = None
            if embed is not None:
                if embed.status != "resolved":
                    yield None
                    continue
                document, section = embed.document.revision, embed.section
                target = {"document_revision_id": document.id, "section_revision_id": section.id if section else None}
                revision = section or document
                if embed.selection is not embeds.catalogue.root or embed.declaration["mode"] == "pinned":
                    origin = embed.selection.scope
                basis = row.get("basis_target_content_sha256")
                state = ("unchanged" if basis == body_hash(revision) else "changed") if basis else "unknown"
            else:
                target = row["target"]
                if row["resolution_status"] != "resolved" or not _endpoint_visible(target, endpoints):
                    yield None
                    continue
                revision = endpoints[target["section_revision_id"] or target["document_revision_id"]]
                state = row["content_status"]
            did, sid = target["document_revision_id"], target["section_revision_id"]
            if (
                not eligible(target, revision, pinned=origin is not None)
                or (within_view is not None and (origin is not None or (sid or did) not in within_view))
            ):
                yield None
                continue
            step = {
                "edge_kind": "embed" if embed is not None else "explicit_reference",
                "reference_id": row["id"],
                "source_document_revision_id": source["document_revision_id"],
                "source_section_revision_id": source["section_revision_id"],
                "target_document_revision_id": did,
                "target_section_revision_id": sid,
                "content_status": state,
            }
            if origin is not None:
                step["source_scope"] = origin
            yield Edge((did, sid), step, leaf=origin is not None)

    result = traverse(seeds, existing, depth, slots, occurrences, visible_edges, checkpoint=check)
    return state, generation, result
