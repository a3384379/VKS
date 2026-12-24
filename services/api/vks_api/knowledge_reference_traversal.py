"""Authorized online adapter for exact, bounded reference traversal."""

import json
from collections import defaultdict, deque
from dataclasses import dataclass, field

from sqlalchemy import JSON, and_, func, literal, or_, select, text, union_all

from .connector_source import ROOT  # noqa: F401 - register connector source tree
from .document_embeds import EMBED_VERSION, TraversalEmbeds
from .document_references import (
    RELATED_SCAN_PAGE,
    _draft_occurrence_pages,
    _draft_search_occurrences,
    _endpoint_visible,
    _index_data,
    _release_extension,
    _round_robin_occurrences,
    body_hash,
)
from .models import DocumentReferenceIndex, Entity, Revision, Selection
from .reading import ReadingService

# isort: split
from vks_connect.reference_traversal import Edge, traverse


@dataclass(slots=True)
class _Endpoint:
    id: str
    metadata_json: dict = field(default_factory=dict)


def _embed_query(s, pid, analysis_id):
    statement = select(Revision.id, Revision.metadata_json["document_embeds"]["items"]).where(
        Revision.metadata_json["document_embeds"]["version"].as_integer() == EMBED_VERSION
    )
    if s.bind.dialect.name == "sqlite":
        from .query_indexes import EMBED_CANDIDATE

        # Start at the sparse set of revisions with embed declarations. A
        # regular join lets SQLite visit every selected chapter's JSON first.
        member = select(1).select_from(Selection).where(
            Selection.analysis_set_id == analysis_id, Selection.entity_revision_id == Revision.id
        ).exists()
        return statement.where(Revision.project_id == pid, text(EMBED_CANDIDATE), member)
    return statement.join(Selection, Selection.entity_revision_id == Revision.id).where(
        Selection.analysis_set_id == analysis_id
    )


def _draft_embed_selectors(s, pid, analysis_id, readable_revisions, check):
    by_target = defaultdict(set)
    statement = _embed_query(s, pid, analysis_id)
    check()
    for revision, declarations in s.execute(statement).yield_per(RELATED_SCAN_PAGE):
        check()
        if revision not in readable_revisions:
            continue
        for declaration in declarations or ():
            target = declaration["target"]
            if declaration["mode"] == "follow_scope" and target and "document_key" in target:
                key = target["document_key"], target["section_key"]
                by_target[key].add(declaration["reference_id"])
                by_target[key[0], ""].add(declaration["reference_id"])
    return by_target


def _draft_embed_occurrences(s, analysis_id, did, sid, check, filters, selectors):
    """Find explicit follow-scope overrides whose effective target differs from the reference index."""
    if not selectors:
        return
    check()
    keys = dict(s.execute(
        select(Revision.id, Entity.stable_key)
        .join(Entity, Entity.id == Revision.entity_id)
        .where(Revision.id.in_([did, sid] if sid else [did]))
    ).all())
    if did not in keys or (sid and sid not in keys):
        return
    # Document node selectors include every target in that document. For a
    # section node, include the exact chapter and the file-level declarations.
    ids = selectors.get((keys[did], keys[sid] if sid else ""), set())
    if sid:
        ids = ids | selectors.get((keys[did], None), set())
    if not ids:
        return
    expand = func.json_array_elements_text if s.bind.dialect.name == "postgresql" else func.json_each
    candidates = expand(literal(sorted(ids), type_=JSON)).table_valued("value")
    index = DocumentReferenceIndex
    different_target = index.target_document_revision_id.is_distinct_from(did)
    if sid:
        indexed_section = index.target_section_revision_id
        different_target = or_(different_target, and_(indexed_section.is_not(None), indexed_section != sid))
    statement = (
        select(index.reference_id, index.payload)
        .where(
            index.analysis_set_id == analysis_id,
            index.reference_id.in_(select(candidates.c.value)),
            index.excluded.is_(False),
            different_target,
            *filters,
        )
        .order_by(index.reference_id)
        .limit(RELATED_SCAN_PAGE)
    )
    yield from _draft_occurrence_pages(s, statement, check)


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
    direction,
    slots,
    eligible,
    check,
    selected_revisions,
    readable_revisions,
    within_view=None,
):
    """Return paths using one index generation and one global budget."""
    # Request-local only. A missing or denied endpoint is cached as well.
    visible = {}
    checked = set()
    hints = s.info.get("vks_reference_inputs")
    plain = hints[2] if hints and not release and hints[0] == analysis.id else set()

    def preload_edges(rows, *, speculative=False):
        ids = {key for row in rows for endpoint in (row["source"], row["target"])
               for key in (endpoint["document_revision_id"], endpoint["section_revision_id"])
               if key and key not in checked}
        if speculative and len(ids) > 4096:
            return
        if ids:
            check()
            reader = ReadingService(service)
            if s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite" and all(reader.permissions(s, actor, pid)):
                # Same ownership predicate as visible_ids. Full source and trace
                # visibility still requires project, entity and artifact ownership.
                from .reading import lookup_batches

                # Ordinary edges consume only the owned endpoint ID. Keep full
                # ORM rows for declared embeds, including legacy body checks.
                projection = reader._owned_revisions(pid).with_only_columns(
                    Revision.id, func.json_type(Revision.metadata_json, "$.document_embeds"),
                )
                declared = []
                for rid in ids & plain:
                    visible[rid] = _Endpoint(rid)
                for batch in lookup_batches(s, ids - plain):
                    for rid, kind in s.execute(projection.where(Revision.id.in_(batch))):
                        if kind is None:
                            visible[rid] = _Endpoint(rid)
                        else:
                            declared.append(rid)
                for batch in lookup_batches(s, declared):
                    visible.update((row.id, row) for row in s.scalars(
                        select(Revision).where(Revision.id.in_(batch))
                    ))
            else:
                rows = reader.revision_rows(s, ids, metadata_only=True, joined=True)
                visible.update((row.id, row) for row in rows
                               if row.project_id == pid and service._visible_revision(s, actor, pid, row))
            checked.update(ids)

    prepare_layer = None
    if release:
        extension, _, maps = _release_extension(service, s, release)
        if extension is None:
            return "not_available", None, None
        state, generation = extension["index_state"], extension["generation"]

        embed_incoming = ReadingService(service).index(s, release).embed_incoming

        def rows(node, travel):
            did, sid = node
            keys = [("section", sid)] if sid else [("document", did)]
            endpoint = "source" if travel == "outgoing" else "target"
            if travel == "incoming" and sid:
                keys.append(("document_level", did))
            streams = deque(iter(maps[endpoint, kind].get(key, ())) for kind, key in keys)
            if travel == "incoming":
                streams.extend(iter(embed_incoming[key]) for key in keys if key in embed_incoming)
            yield from _round_robin_occurrences(streams)
    else:
        state, generation, _, _ = _index_data(service, s, analysis, None, metadata_only=True)
        if not generation:
            return state, None, None
        incoming_filters = ()
        if direction != "outgoing" and (hidden := set(selected_revisions) - readable_revisions):
            index = DocumentReferenceIndex
            expand = func.json_array_elements_text if s.bind.dialect.name == "postgresql" else func.json_each
            rows_to_filter = expand(literal(sorted(hidden), type_=JSON)).table_valued("value")
            hidden_ids = select(rows_to_filter.c.value).cte("hidden_reference_endpoints")
            hidden_selection = select(hidden_ids.c.value)
            incoming_filters = (
                index.source_document_revision_id.not_in(hidden_selection),
                or_(index.source_section_revision_id.is_(None),
                    index.source_section_revision_id.not_in(hidden_selection)),
            )
        selectors = None
        if direction != "outgoing":
            selectors = {} if readable_revisions <= plain else _draft_embed_selectors(
                s, pid, analysis.id, readable_revisions, check
            )

        prepared = {}
        layer = 0
        from .read_projections import owner

        # A page of raw occurrences is not a path. Resolve every edge,
        # including embedded and pinned targets, with this request's grants.
        cache = service.projections
        version = None
        if (cache.enabled and s.info.get("vks_read_only") and owner(service, actor)
                and not incoming_filters and all(ReadingService(service).permissions(s, actor, pid))):
            version = s.scalar(text("SELECT token FROM read_generation WHERE project='@reference-rows'"))


        def prepare_layer(nodes):
            # Keep the original round robin and permission checks. Only cache
            # complete, bounded sets of raw occurrences for the current layer.
            nonlocal layer
            layer += 1
            prepared.clear()
            if not nodes:
                return
            index = DocumentReferenceIndex
            queries, groups = [], {}
            for travel in (("incoming", "outgoing") if direction == "both" else (direction,)):
                incoming = travel == "incoming"
                doc = index.target_document_revision_id if incoming else index.source_document_revision_id
                section = index.target_section_revision_id if incoming else index.source_section_revision_id
                # A document seed includes every section. Keep it distinct
                # from the exact NULL-section stream used for incoming links.
                whole = {did for did, sid in nodes if not sid}
                keys = {(did, sid) for did, sid in nodes if sid}
                if incoming:
                    keys.update((did, None) for did, sid in nodes if sid)
                if not keys and not whole:
                    continue
                check()
                filters = incoming_filters if incoming else ()
                condition = section.in_({sid for _, sid in keys if sid})
                if incoming:
                    condition = or_(condition, section.is_(None))
                if whole:
                    condition = or_(condition, doc.in_(whole))
                # This path uses only the reference. Avoid materializing every occurrence detail.
                # SQLite can otherwise scan every reference in ID order for
                # a handful of documents. Sort the exact text keys after the
                # endpoint seek. Keep the same direction-specific limit.
                order = index.reference_id
                if s.bind.dialect.name == "sqlite":
                    order = order + literal("")
                reference = index.payload["reference"]
                if version:
                    # JSON_EXTRACT validates the source JSON in SQLite. Keep
                    # its exact JSON object text through sorting and packing.
                    reference = func.json_array(literal(travel), doc, section,
                                                func.json_extract(index.payload, "$.reference"))
                stmt = select(literal(travel).label("travel"), doc, section, reference, index.reference_id).where(
                    index.analysis_set_id == analysis.id, order > "", doc.in_({did for did, _ in keys} | whole), condition, *filters,
                ).order_by(order).limit(2049)
                # Limit each direction independently. SQLite needs the ordered
                # limits inside subqueries for a compound select.
                queries.append(select(stmt.subquery()))
                groups[travel] = (keys, [])
            if not queries:
                return
            # Bound the number of page slots so browsing many different
            # documents cannot evict every corpus shard. Validate the exact
            # endpoint set even when two readers choose the same slot.
            page = None
            if version:
                from .service import canonical, sha

                identity = sha(canonical([pid, analysis.id, generation, version, direction, sorted(whole),
                                          sorted((did, sid) for did, sid in nodes if sid)]))
                import zstandard

                slot = [pid, layer, int(identity[:2], 16) % 4]
                entry = cache.get("reference-page-v2", slot, binary=True)
                if entry and entry[:64] == identity.encode():
                    try:
                        page = json.loads(zstandard.decompress(entry[64:], max_output_size=8 * 1024 * 1024))
                    except (ValueError, zstandard.ZstdError):
                        page = None
            if page is None:
                combined = union_all(*queries).subquery()
                rows = s.execute(select(combined).order_by(combined.c.reference_id))
                if version:
                    # A single ordered JSON array avoids thousands of separate
                    # decoders. Recheck all roles, exclusions and endpoints below.
                    raw = bytearray(b"[")
                    page = []
                    for _, _, _, record, _ in rows:
                        page.append(json.loads(record))
                        if len(raw) <= 8 * 1024 * 1024:
                            if len(page) > 1:
                                raw.extend(b",")
                            raw.extend(record.encode())
                    raw.extend(b"]")
                    if len(raw) <= 8 * 1024 * 1024:
                        cache.put("reference-page-v2", slot, identity.encode() + zstandard.compress(raw, 1))
                else:
                    page = [(travel, did, sid, payload) for travel, did, sid, payload, _ in rows]
            for travel, did, sid, payload in page:
                groups[travel][1].append((did, sid, payload))
            for travel, (keys, batch) in groups.items():
                if len(batch) > 2048:
                    continue
                for did in whole:
                    prepared[travel, did, "*"] = []
                for key in keys:
                    prepared[travel, *key] = []
                for did, sid, payload in batch:
                    if did in whole:
                        prepared[travel, did, "*"].append(payload)
                    if (did, sid) in keys:
                        prepared[travel, did, sid].append(payload)

            # Only warm metadata for the current frontier. All projection,
            # visibility, deduplication and traversal budgets remain downstream.
            preload_edges((row for group in prepared.values() for row in group
                          if row["role"] == "content" and not row["excluded"]), speculative=True)

        def indexed_rows(did, sid, travel, document_level=False):
            key = travel, did, sid if sid or document_level else "*"
            if key in prepared:
                yield from prepared[key]
                return
            for row, _ in _draft_search_occurrences(
                s, analysis.id, did, sid, check, direction=travel, document_level=document_level,
                filters=incoming_filters if travel == "incoming" else (),
            ):
                yield row

        def rows(node, travel):
            did, sid = node
            indexed = indexed_rows(did, sid, travel)
            if travel == "outgoing":
                yield from indexed
            else:
                streams = deque([indexed])
                if sid:
                    streams.append(indexed_rows(did, None, travel, document_level=True))
                streams.append(row for row, _ in _draft_embed_occurrences(
                    s, analysis.id, did, sid, check, incoming_filters, selectors,
                ))
                yield from _round_robin_occurrences(streams)

    embeds = TraversalEmbeds(service, s, actor, analysis, release)

    def occurrences(node):
        directions = ("outgoing", "incoming") if direction == "both" else (direction,)

        def stream(travel):
            seen = set()
            for index, row in enumerate(rows(node, travel)):
                if travel == "incoming":
                    if index % RELATED_SCAN_PAGE == 0:
                        check()
                    if row["id"] in seen or not _endpoint_visible(row["source"], readable_revisions):
                        continue
                    seen.add(row["id"])
                yield row, node, travel

        yield from _round_robin_occurrences(deque(stream(travel) for travel in directions))

    def visible_edges(page):
        check()
        valid = [row for row, _, _ in page if row["role"] == "content" and not row["excluded"]]
        preload_edges(valid)
        endpoints = visible
        for row, node, travel in page:
            source = row["source"]
            if row["role"] != "content" or row["excluded"] or not _endpoint_visible(source, endpoints):
                yield None
                continue
            embed = embeds.edge(row, endpoints[source["document_revision_id"]])
            origin = None
            if embed is not None:
                if embed.status != "resolved":
                    yield None
                    continue
                document, section = embed.document.revision, embed.section
                target = {"document_revision_id": document.id, "section_revision_id": section.id if section else None}
                if embed.selection is not embeds.catalogue.root or embed.declaration["mode"] == "pinned":
                    origin = embed.selection.scope
                basis = row.get("basis_target_content_sha256")
                revision = section or document
                content_state = ("unchanged" if basis == body_hash(revision) else "changed") if basis else "unknown"
            else:
                target = row["target"]
                if row["resolution_status"] != "resolved" or not _endpoint_visible(target, endpoints):
                    yield None
                    continue
                revision = endpoints[target["section_revision_id"] or target["document_revision_id"]]
                content_state = row["content_status"]
            did, sid = target["document_revision_id"], target["section_revision_id"]
            reached = target
            if travel == "incoming":
                # A pin is scoped to its saved release, even when its revision
                # IDs also occur in the release or draft being searched.
                if origin is not None or did != node[0] or (node[1] is not None and sid not in (None, node[1])):
                    yield None
                    continue
                reached = source
                revision = endpoints[source["section_revision_id"] or source["document_revision_id"]]
            reached_node = reached["document_revision_id"], reached["section_revision_id"]
            if (
                not eligible(reached, revision, pinned=origin is not None)
                or (within_view is not None and (origin is not None or revision.id not in within_view))
            ):
                yield None
                continue
            step = {
                "edge_kind": "embed" if embed is not None else "explicit_reference",
                "direction": travel,
                "reference_id": row["id"],
                "source_document_revision_id": source["document_revision_id"],
                "source_section_revision_id": source["section_revision_id"],
                "target_document_revision_id": did,
                "target_section_revision_id": sid,
                "content_status": content_state,
            }
            if origin is not None:
                step["source_scope"] = origin
                reached_node = ("@" + origin["scope_fingerprint"] + ":" + did, sid)
            yield Edge(reached_node, step, leaf=origin is not None, source_range=row["source_range"])

    result = traverse(seeds, existing, depth, slots, occurrences, visible_edges, checkpoint=check, prepare_layer=prepare_layer)
    return state, generation, result
