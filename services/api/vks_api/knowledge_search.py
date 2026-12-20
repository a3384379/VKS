"""Keyword and optional embedding retrieval over authorized, exact selections."""

import re
import socket
import zlib
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
from threading import Event, Lock, Timer
from time import monotonic
from urllib.parse import urlencode

import anyio

from packages.analyzers.document_references import RANGE_BASIS, SourceLines

from .interactive import InteractiveKnowledgeService
from .interactive_ai import ChapterIndex, tokens
from .knowledge_locator import saved_scope
from .models import Credential, Entity, now
from .reading import chunks
from .service import DomainError, canonical, sha
from .vector_rag import fusion_scores

SEARCH_SECONDS = 15
EMBEDDING_SECONDS = 5
MAX_QUERY = 1000
MAX_RESULTS = 20
MAX_EXCERPT = 1200
MAX_TOTAL = 6000
MAX_DATA_BYTES = 56 * 1024
KEYWORD_LITERAL_BYTES = 16 * 1024 * 1024


def enhanced_request(payload):
    return (
        payload.get("retrieval_mode", "legacy") != "legacy"
        or bool(payload.get("include_references"))
        or any(key in payload for key in ("reference_depth", "reference_direction", "view_id", "view_row_version", "property_filter",
                                          "dependency_scope"))
    )


def reference_depth(payload):
    depth = payload.get("reference_depth")
    old = payload.get("include_references", False)
    if depth is None:
        return int(old)
    if type(depth) is not int or not 0 <= depth <= 3 or (
        "include_references" in payload and depth != int(old)
    ):
        raise DomainError("VKS_INVALID_INPUT", "引用跳数与 include_references 参数不一致")
    return depth


def _uses_filter(payload):
    return payload.get("view_id") is not None or payload.get("property_filter") is not None


class SearchControl:
    def __init__(self, *, reauthenticate=None, background=False):
        self.deadline = monotonic() + (60 if background else SEARCH_SECONDS)
        self.cancelled = Event()
        self.lock = Lock()
        self.provider = None
        self.reauthenticate = reauthenticate

    def check(self):
        if self.cancelled.is_set():
            raise DomainError("VKS_CANCELLED", "知识检索已停止", 499)
        if monotonic() >= self.deadline:
            raise DomainError("VKS_SEARCH_TIMEOUT", "知识检索超过等待上限", 503, retryable=True)

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            if self.provider:
                self.provider.interrupt()

    @contextmanager
    def embedding(self):
        provider = EmbeddingCall(self)
        with self.lock:
            self.check()
            self.provider = provider
        timer = Timer(max(0, provider.deadline - monotonic()), provider.interrupt)
        timer.daemon = True
        timer.start()
        try:
            yield provider
        finally:
            timer.cancel()
            with self.lock:
                self.provider = None


class EmbeddingCall:
    def __init__(self, control):
        self.control = control
        self.deadline = min(control.deadline, monotonic() + EMBEDDING_SECONDS)
        self.lock = Lock()
        self.socket = None
        self.interrupted = False

    def check(self):
        self.control.check()
        if self.interrupted or monotonic() >= self.deadline:
            raise TimeoutError("embedding request timed out")

    def timeout(self):
        self.check()
        return max(0.01, self.deadline - monotonic())

    def attach(self, connection):
        with self.lock:
            self.check()
            self.socket = connection.sock

    def detach(self):
        with self.lock:
            self.socket = None

    def interrupt(self):
        with self.lock:
            self.interrupted = True
            if self.socket is not None:
                try:
                    self.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


async def run_search_request(request, search, *, reauthenticate=None):
    """Pass disconnects to the worker and its pinned embedding connection."""
    control = SearchControl(reauthenticate=reauthenticate)
    error = result = None

    async def watch():
        while (await request.receive())["type"] != "http.disconnect":
            pass
        control.cancel()
        tasks.cancel_scope.cancel()

    with anyio.move_on_after(SEARCH_SECONDS) as timeout:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(watch)
            try:
                result = await anyio.to_thread.run_sync(search, control, abandon_on_cancel=True)
            except DomainError as exc:
                error = exc
            finally:
                control.cancel()
                tasks.cancel_scope.cancel()
    if timeout.cancel_called:
        raise DomainError("VKS_SEARCH_TIMEOUT", "知识检索超过等待上限", 503, retryable=True)
    if error is not None:
        raise error
    if result is None:
        raise DomainError("VKS_CANCELLED", "知识检索已停止", 499)
    return result


@dataclass
class SearchRow:
    entity: dict
    content: str
    direct: str | None
    document: str | None = None
    source_kind: str | None = None
    source_sections: list[str] | None = None
    document_result: bool = False


def _authorized_view(reader, session, actor, pid, payload):
    # A human actor's project grants revalidate membership, while its session
    # credential must also be checked after a potentially slow provider call.
    if actor.human and actor.credential_id and not actor.credential_id.startswith("oauth:"):
        credential = session.get(Credential, actor.credential_id)
        if not credential or credential.revoked or credential.expires_at <= now():
            raise DomainError("VKS_UNAUTHENTICATED", "会话或令牌已失效", 401)
    return reader._search_context(session, actor, pid, payload)


def _filter_scope(reader, s, actor, pid, payload):
    if (payload.get("view_id") is None) != (payload.get("view_row_version") is None):
        raise DomainError("VKS_INVALID_INPUT", "保存视图需要准确的 ID 和版本")
    if not _uses_filter(payload):
        return payload, None, None

    from .knowledge_views import resolve_view_selection

    scope, documents, sections, fingerprint = resolve_view_selection(reader.service, s, actor, pid, payload)
    selected = {*documents, *sections}
    args = {k: v for k, v in payload.items() if k not in {"analysis_set_id", "release_id"}}
    for key in ("analysis_set_id", "release_id"):
        if key in scope:
            args[key] = scope[key]
    return args, selected, fingerprint


def _apply_filter(view, selected):
    if selected is None:
        return view
    analysis, release, choices, index, visible, endpoints = view
    return analysis, release, choices, index, {eid: rid for eid, rid in visible.items() if rid in selected}, endpoints


def _scope_key(reader, session, actor, pid, view):
    analysis, release, choices, _, visible, endpoints = view
    baseline = (
        (release.id, release.manifest_sha256)
        if release
        else (analysis.id, analysis.selection_version) if analysis else None
    )
    return baseline, choices, visible, endpoints, reader.permissions(session, actor, pid)


def _collect(reader, s, actor, pid, payload, query, view, control, *, legacy=False, literals=None):
    from .graph_material import graph_evidence, graph_evidence_fields

    analysis, release, choices, index, visible, endpoints = view
    kinds = payload.get("kinds", ())
    project_documents = not legacy and "document" in kinds and "section" not in kinds
    rows, sections, points = {}, {}, set()
    for item in reader._search_rows(s, pid, visible, payload, query if legacy else None, check=control.check):
        rid, eid, name, content, digest, semantic, schema, metadata, locator, stable, kind, path = item
        if kind in {"document", "section"} and graph_evidence_fields(metadata, locator):
            continue
        if literals is not None:
            literals.add(rid, (name, stable, path, content, *reader._search_metadata(metadata, locator, canonical)))
        if legacy and release and kind == "document":
            content = _visible_document_contents(s, rid, eid, endpoints)
        match = None if literals is not None else reader._search_match(
            query, name, stable, path, content, metadata, locator, canonical,
        )
        if legacy and not match:
            continue
        if kind != "section" and not match and not (kind == "document" and (project_documents or literals is not None)):
            continue
        rows[rid] = SearchRow(
            {
                "entity_id": eid,
                "entity_revision_id": rid,
                "type": kind,
                "name": name,
                "content_sha256": digest,
                "semantic_content_sha256": semantic,
                "schema_version": schema,
            },
            content,
            match,
        )
        if kind == "section":
            sections[rid] = (metadata.get("document_key"), name, digest)
        elif kind == "document":
            rows[rid].source_kind = "authored_knowledge"
            rows[rid].document_result = project_documents
        elif kind == "business_point":
            points.add(rid)
            rows[rid].source_kind = (
                "generated_binding" if metadata.get("origin") == "model" else "authored_knowledge"
            )
    links = InteractiveKnowledgeService(reader.service)
    if points:
        active, citations = set(), defaultdict(set)
        for batch in chunks(points):
            for edge in reader.edge_rows(s, analysis.id, index, frontier=batch):
                control.check()
                start, end = edge["from_revision_id"], edge["to_revision_id"]
                if (
                    edge["excluded"]
                    or edge["validity_status"] != "valid"
                    or start not in endpoints
                    or end not in endpoints
                    or not reader.service._visible_relation(s, actor, pid, edge)
                ):
                    continue
                if edge["relation_type"] == "has_business_point" and end in points:
                    active.add(end)
                elif edge["relation_type"] == "supported_by_section" and start in points:
                    citations[start].add(end)
        source_sections = set().union(*citations.values()) if citations else set()
        sources = links._selected_citation_documents(
            s, actor, pid, choices, reader.revision_rows(s, source_sections)
        )
        for rid in points:
            permitted = citations[rid] & sources.keys()
            if rid not in active or not permitted or permitted != citations[rid]:
                del rows[rid]
            else:
                rows[rid].source_sections = sorted(permitted)[:3]
    if project_documents:
        from .documents import DocumentService

        documents = reader.revision_rows(s, [rid for rid, row in rows.items() if row.entity["type"] == "document"])
        for document in documents:
            control.check()
            try:
                chapters = DocumentService._sections(s, s.get(Entity, document.entity_id), document)
            except DomainError as exc:
                if exc.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                    raise
                continue
            for chapter in chapters:
                if chapter.id not in endpoints:
                    continue
                sections[chapter.id] = (
                    chapter.metadata_json.get("document_key"), chapter.name, chapter.content_sha256,
                )
                match = query in chapter.content.casefold() or query in chapter.name.casefold()
                rows[chapter.id] = SearchRow(
                    rows[document.id].entity, chapter.content, "fulltext" if match else None, document_result=True
                )
    if not sections:
        return rows, []
    documents = links._selected_citation_documents_for_keys(
        s, actor, pid, choices, {rid: document_key for rid, (document_key, _, _) in sections.items()}
    )
    corpus = []
    for rid, (_, name, digest) in sorted(sections.items()):
        control.check()
        if rid not in documents or graph_evidence(documents[rid][1]):
            del rows[rid]
            continue
        document = documents[rid][1]
        rows[rid].document = document.id
        rows[rid].source_kind = "original_section"
        corpus.append({
            "revision_id": rid,
            "revision_sha256": digest,
            "name": name,
            "content": rows[rid].content,
            "document_revision_id": document.id,
            "document_name": document.name,
        })
    return rows, corpus


class KeywordLiterals:
    """Keep the exact folded fields by revision, including long external bodies."""

    def __init__(self):
        self.fields = {}
        self.unindexed = set()
        self.size = 0
        self.rows = {}

    def add(self, rid, fields):
        name, stable, path, content, *metadata = fields
        direct = tuple(value.casefold() for value in (name, stable, path))
        other = tuple(value.casefold().encode("utf-8") for value in metadata)
        body = zlib.compress(content.casefold().encode("utf-8"), level=1)
        size = len(body) + 4 * sum(map(len, direct)) + sum(map(len, other))
        if self.size + size > KEYWORD_LITERAL_BYTES:
            self.unindexed.add(rid)
        else:
            self.fields[rid] = (direct, other, body)
            self.size += size

    def matches(self, query, check):
        needle = query.encode("utf-8")
        matches = {}
        for rid, (direct, other, body) in self.fields.items():
            check()
            if any(query in value for value in direct):
                matches[rid] = "exact"
            elif any(needle in value for value in other) or needle in zlib.decompress(body):
                matches[rid] = "fulltext"
        return matches


def _keyword_collect(reader, s, actor, pid, payload, query, terms, view, baseline, assistant, control):
    kinds = set(payload.get("kinds") or ())
    # Keep document-only projection, business point citations and mutable
    # source-service filters on their existing selection path.
    if not assistant or payload.get("service_key") or "section" not in kinds or kinds - {"section", "document"}:
        return None
    visible = view[4]
    key = "keyword:" + sha(canonical([pid, actor.id, baseline[0], sorted(visible.values()), sorted(view[5]),
                                      baseline[-1], sorted(kinds)]))
    folded = query.casefold()

    def build():
        literals = KeywordLiterals()
        rows, chapters = _collect(reader, s, actor, pid, payload, folded, view, control, literals=literals)
        literals.rows = {rid: replace(row, content="", direct=None) for rid, row in rows.items()}
        return literals, ChapterIndex(chapters, check=control.check, retain_content=False)

    literals, index = assistant._cached_index(assistant.keyword_indexes, key, build, control.check)
    lexical = [row["revision_id"] for row in index.rank(terms, label=query, check=control.check)]
    matches = literals.matches(folded, control.check)
    candidates = set(matches).union(lexical)
    rows = {rid: replace(literals.rows[rid], direct=matches.get(rid))
            for rid in candidates - literals.unindexed if rid in literals.rows}
    if literals.unindexed:
        # Only revisions that did not fit the budget need a new literal scan.
        unindexed = {eid: rid for eid, rid in visible.items() if rid in literals.unindexed}
        scoped = (*view[:4], unindexed, view[5])
        overflow, _ = _collect(reader, s, actor, pid, payload, folded, scoped, control)
        rows.update(overflow)
    return rows, lexical


def _term_positions(content, terms):
    # Match the word and CJK bigram boundaries of the chapter index while
    # preserving character offsets into the unchanged source.
    for match in re.finditer(r"[A-Za-z0-9_]{2,}|[\u3400-\u9fff]+", content):
        word = match.group()
        if word[0] < "\u3400":
            if (term := word.lower()) in terms:
                yield match.start(), term
            continue
        for index in range(len(word) - 1):
            if (term := word[index:index + 2]) in terms:
                yield match.start() + index, term


def _excerpt(content, query, terms, semantic_start, limit):
    if not content:
        return "", False
    if not limit:
        return "", True
    if semantic_start is not None:
        end = semantic_start + min(limit, 900)
        return content[semantic_start:end], semantic_start > 0 or end < len(content)
    literal = re.search(re.escape(query), content, flags=re.IGNORECASE)
    if literal:
        offset = literal.start()
    elif not terms:
        return "", True
    else:
        window, counts = deque(), Counter()
        span = limit - min(100, limit // 4)
        best_count, offset = 0, None
        for position, term in _term_positions(content, terms):
            end = position + min(len(term), span)
            while window and end - window[0][0] > span:
                _, expired = window.popleft()
                counts[expired] -= 1
                if counts[expired] == 0:
                    del counts[expired]
            window.append((position, term))
            counts[term] += 1
            if len(counts) > best_count:
                best_count, offset = len(counts), window[0][0]
                if best_count == len(terms):
                    break
        if offset is None:
            return "", True
    leading = min(100, limit // 4)
    if literal:
        leading = min(leading, max(0, limit - len(literal.group())))
    start = max(0, offset - leading)
    return content[start : start + limit], start > 0 or start + limit < len(content)


def _ranked_hits(rows, ranked, limit):
    found, documents, collapsed = [], Counter(), set()
    truncated = False
    for rid, match in ranked:
        row = rows[rid]
        if row.document_result and row.entity["entity_revision_id"] in collapsed:
            continue
        if len(found) >= limit:
            truncated = True
            break
        if row.document and documents[row.document] >= 3:
            truncated = True
            continue
        hit = {"entity": row.entity, "evidence_ids": [], "match_kind": match}
        if row.source_kind:
            hit["source_kind"] = row.source_kind
        if row.source_sections:
            hit["source_section_revision_ids"] = row.source_sections
        if row.document:
            hit["document_revision_id"] = row.document
            documents[row.document] += 1
        if row.entity["type"] == "document":
            collapsed.add(row.entity["entity_revision_id"])
        found.append((rid, hit))
    return found, truncated


def _budget(rows, ranked, query, terms, semantic, payload, load_contents=None):
    limit = payload.get("limit", 8)
    per_hit = payload.get("max_excerpt_chars", MAX_EXCERPT)
    remaining = payload.get("max_total_chars", MAX_TOTAL)
    found, truncated = _ranked_hits(rows, ranked, limit)
    contents = load_contents(found) if load_contents is not None else None
    for rid, hit in found:
        match = hit["match_kind"]
        excerpt, partial = _excerpt(
            contents[rid] if contents is not None else rows[rid].content,
            query, terms, semantic.get(rid) if match in {"hybrid", "semantic"} else None,
            min(per_hit, remaining),
        )
        hit["excerpt"], hit["excerpt_truncated"] = excerpt, partial
        remaining -= len(excerpt)
        truncated |= partial
    return found, truncated


def _visible_document_contents(s, rid, eid, endpoints):
    from .documents import DocumentService
    from .models import Revision

    document = s.get(Revision, rid)
    try:
        sections = DocumentService._sections(s, s.get(Entity, eid), document)
    except DomainError as exc:
        if exc.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
            raise
        return ""
    if any(section.id not in endpoints for section in sections):
        return "\n\n".join(section.content for section in sections if section.id in endpoints)
    return document.content


def _related_candidates(reader, s, actor, pid, view, seeds, existing_ids, payload, control):
    from .document_references import DocumentReferenceService
    from .knowledge import SourceSnapshot
    from .models import Artifact

    analysis, release, choices, _, visible, endpoints = view
    if analysis is None and release is None:
        return "not_available", [], {}, False
    allowed_ids = set(visible.values())
    kinds = set(payload.get("kinds") or ("section", "document"))
    service_key = payload.get("service_key")

    def eligible(endpoint, revision):
        kind = "section" if endpoint["section_revision_id"] else "document"
        if kind not in kinds or revision.id not in allowed_ids or endpoint["document_revision_id"] not in endpoints:
            return False
        if not service_key:
            return True
        source = revision.metadata_json.get("service_key")
        if not source and revision.artifact_id:
            artifact = s.get(Artifact, revision.artifact_id)
            snapshot = s.get(SourceSnapshot, artifact.snapshot_id) if artifact and artifact.snapshot_id else None
            source = snapshot.service_key if snapshot and snapshot.project_id == pid else None
        return source == service_key

    state, edges, truncated = DocumentReferenceService(reader.service).related_in_scope(
        s, actor, pid, analysis=analysis, release=release, seed_documents=seeds,
        existing_ids=existing_ids, limit=payload.get("limit", 8) + payload.get("max_related", 6),
        eligible=eligible, check=control.check,
    )
    target_ids = {
        edge.get("target_section_revision_id") or edge.get("target_document_revision_id")
        for edge in edges
    }
    selected = {eid: rid for eid, rid in visible.items() if rid in target_ids}
    targets = {
        row[0]: row
        for row in reader._search_rows(s, pid, selected, payload, check=control.check)
        if row[10] in {"document", "section"} and row[0] in endpoints and choices.get(row[1]) == row[0]
    }
    return state, edges, targets, truncated


def _reference_hit(rid, target, edge, pid, analysis, release, base_url):
    _, eid, name, content, digest, semantic, schema, _, _, _, kind, _ = target
    incoming = edge.get("direction") == "incoming"
    document_rid = edge["source_document_revision_id" if incoming else "target_document_revision_id"]
    hit = {
        "entity": {
            "entity_id": eid, "entity_revision_id": rid, "type": kind, "name": name,
            "content_sha256": digest, "semantic_content_sha256": semantic, "schema_version": schema,
        },
        "document_revision_id": document_rid,
        "match_kind": "reference",
        "retrieval_origin": "reference",
        "target_kind": kind,
        "target_section_revision_id": rid if kind == "section" else None,
        "content_status": edge["content_status"],
        "resolution_status": edge["resolution_status"],
        "source_kind": "original_section" if kind == "section" else "authored_knowledge",
        "evidence_ids": [],
    }
    if not incoming:
        hit["reference_path"] = {
            "seed_section_revision_id": edge["source_section_revision_id"],
            "reference_id": edge["reference_id"],
            "target_kind": kind,
            "target_document_revision_id": document_rid,
            "target_section_revision_id": rid if kind == "section" else None,
            "depth": 1,
        }
    if edge["content_status"] == "changed":
        hit["reference_notice"] = "目标内容已变化，引用含义待复核"
    if edge.get("excerpt") or edge.get("link_text"):
        hit["reference_excerpt"] = (edge.get("excerpt") or edge["link_text"])[:240]
    if base_url and (kind == "document" or (incoming and not release)):
        key, scope_id = ("release", release.id) if release else ("analysis", analysis.id)
        hit["studio_url"] = base_url + "#" + urlencode({
            "project": pid, key: scope_id, "view": "documents", "doc": document_rid,
            **({"section": rid} if kind == "section" else {}),
        })
    return hit, content


def _reference_quote(content, start, end, allowance):
    leading = min(80, allowance // 4, max(0, allowance - (end - start)))
    offset = max(0, min(start - leading, len(content) - allowance))
    return content[offset : offset + allowance], offset


def _fit_reference_excerpts(found, rows, related_content, query, terms, semantic, payload, *, citations=None):
    if not found:
        return [], False
    total = payload.get("max_total_chars", MAX_TOTAL)
    per_hit = payload.get("max_excerpt_chars", MAX_EXCERPT)
    limited = found[:total]
    truncated = len(limited) != len(found)
    minimum = min(per_hit, total // len(limited))

    def excerpt(rid, hit, allowance):
        match = hit["match_kind"]
        if citations and (citation := citations.get(rid)):
            content, start, end = citation
            preview, offset = _reference_quote(content, start, end, allowance)
            return preview, offset > 0 or offset + allowance < len(content), offset
        if match == "reference":
            content = related_content[rid]
            return content[:allowance], len(content) > allowance, None
        preview, partial = _excerpt(
            rows[rid].content, query, terms, semantic.get(rid) if match in {"hybrid", "semantic"} else None, allowance,
        )
        return preview, partial, None

    def save_excerpt(hit, preview, partial, offset):
        hit["excerpt"], hit["excerpt_truncated"] = preview, partial
        if offset is not None:
            hit["excerpt_start"] = offset

    for rid, hit in limited:
        save_excerpt(hit, *excerpt(rid, hit, minimum))
    remaining = total - sum(len(hit["excerpt"]) for _, hit in limited)
    # Short previews return capacity to ranked direct results first.
    for rid, hit in sorted(limited, key=lambda pair: pair[1]["match_kind"] == "reference"):
        if remaining and hit["excerpt_truncated"]:
            before = len(hit["excerpt"])
            preview, partial, offset = excerpt(rid, hit, min(per_hit, before + remaining))
            if len(preview) >= before:
                save_excerpt(hit, preview, partial, offset)
                remaining -= len(preview) - before
        truncated |= hit["excerpt_truncated"]
    return limited, truncated


def _expand_references(reader, s, actor, pid, view, rows, ranked, query, terms, semantic, payload, control):
    limit = payload.get("limit", 8)
    slots = min(payload.get("max_related", 6), limit // 2)
    direct, truncated = _ranked_hits(rows, ranked, limit)
    analysis, release, _, _, _, endpoints = view
    primary = direct[:limit - slots]
    seeds = {
        rid: hit["document_revision_id"]
        for rid, hit in primary if slots and hit.get("source_kind") == "original_section"
    }
    seen = {hit["entity"]["entity_revision_id"]: hit for _, hit in primary}
    state, edges, targets, scan_truncated = _related_candidates(reader, s, actor, pid, view, seeds, seen, payload, control)
    queues = {seed: deque() for seed in seeds}
    for edge in sorted(edges, key=lambda edge: edge["reference_id"]):
        source = edge.get("source_section_revision_id")
        rid = edge.get("target_section_revision_id") or edge.get("target_document_revision_id")
        if (
            source in queues and rid in targets and edge.get("role") == "content"
            and edge.get("resolution_status") == "resolved" and not edge.get("excluded")
            and edge["target_document_revision_id"] in endpoints
        ):
            queues[source].append((rid, edge))
    additions, related_content = [], {}
    while queues:
        for seed, queue in list(queues.items()):
            while queue:
                control.check()
                rid, edge = queue.popleft()
                hit, content = _reference_hit(rid, targets[rid], edge, pid, analysis, release,
                                              reader.service.studio_base_url)
                if rid in seen:
                    paths = seen[rid].setdefault("reference_paths", [])
                    if len(paths) < 6 and hit["reference_path"] not in paths:
                        paths.append(hit["reference_path"])
                    continue
                if len(additions) == slots:
                    continue
                if hit["target_kind"] == "document":
                    # A document-level reference never acts as a chapter.
                    from .documents import DocumentService
                    from .models import Revision

                    try:
                        sections = DocumentService._sections(s, s.get(Entity, targets[rid][1]), s.get(Revision, rid))
                        content = "\n".join(section.name for section in sections if section.id in endpoints)
                    except DomainError as exc:
                        if exc.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                            raise
                        content = ""
                seen[rid] = hit
                related_content[rid] = content
                additions.append((rid, hit))
                break
            if not queue:
                del queues[seed]
    final = primary + additions
    final.extend((rid, hit) for rid, hit in direct[len(primary):] if hit["entity"]["entity_revision_id"] not in seen)
    limited, partial = _fit_reference_excerpts(final[:limit], rows, related_content, query, terms, semantic, payload)
    return limited, truncated or partial or scan_truncated, state


def _citation_offsets(document, section_locator, content, position):
    if position is None or position["basis"] != RANGE_BASIS:
        return None
    start, end = position["start_offset"], position["end_offset"]
    if not 0 <= start < end <= len(document):
        return None
    if section_locator is None:
        return (start, end) if content == document else None
    first_line = section_locator.get("startLine") or section_locator.get("line_start")
    lines = SourceLines(document)
    if not first_line or not 1 <= first_line <= len(lines.offsets):
        return None
    first = lines.offsets[first_line - 1]
    if first > start:
        return None
    before = document[first:start].replace("\r\n", "\n").replace("\r", "\n")
    excerpt = document[start:end].replace("\r\n", "\n").replace("\r", "\n")
    if content.startswith(before + excerpt):
        return len(before), len(before) + len(excerpt)
    return None


def _expand_traversal(
    reader, s, actor, pid, view, selected, rows, ranked, query, terms, semantic, payload, control, *, evidence_spans=None,
):
    from .knowledge_locator import section_reference
    from .knowledge_reference_traversal import related_paths
    from .models import Release, Revision

    analysis, release, choices, _, visible, endpoints = view
    limit = payload.get("limit", 8)
    depth = reference_depth(payload)
    slots = min(payload.get("max_related", 6), limit // 2)
    direct, ranked_truncated = _ranked_hits(rows, ranked, limit)
    primary = direct[:limit - slots]
    direct_by_node = {}
    for rid, hit in primary:
        if hit.get("source_kind") == "original_section":
            direct_by_node[(hit["document_revision_id"], rid)] = (rid, hit)
        elif hit["entity"]["type"] == "document":
            direct_by_node[(hit["entity"]["entity_revision_id"], None)] = (rid, hit)
    scope_limited = selected if payload.get("dependency_scope") == "within_view" else None
    extra = {
        "requested_depth": depth,
        "reached_depth": 0,
        "scope_limited": "current_access",
        "stop_reasons": [],
    }
    if not analysis or not direct_by_node or not slots:
        found, truncated = _budget(rows, ranked, query, terms, semantic, payload)
        return found, truncated, "not_available" if not analysis else None, None, extra

    allowed = endpoints if selected is not None else set(visible.values())
    kinds = set(payload.get("kinds") or ("section", "document"))

    def eligible(endpoint, revision, *, pinned):
        # Document-level targets keep their identity and can contribute actual
        # outgoing section edges on a subsequent hop.
        kind = "section" if endpoint.get("section_revision_id") else "document"
        return (
            kind in kinds and (pinned or revision.id in allowed and endpoint["document_revision_id"] in endpoints)
        )

    state, generation, graph = related_paths(
        reader.service, s, actor, pid, analysis, release, seeds=direct_by_node, existing=direct_by_node,
        depth=depth, direction=payload.get("reference_direction", "outgoing"),
        slots=slots, eligible=eligible, check=control.check, within_view=scope_limited,
        selected_revisions=choices.values(), readable_revisions=endpoints,
    )
    if graph is None:
        extra["stop_reasons"].append("index_unavailable")
        found, truncated = _budget(rows, ranked, query, terms, semantic, payload)
        return found, truncated, state, generation, extra

    revision_ids, pinned_revisions, reached_nodes = set(), {}, []
    for node in graph.added:
        paths = graph.paths[node]
        last = paths[0].edges[-1]
        if last.leaf:
            did, sid = last.step["target_document_revision_id"], last.step["target_section_revision_id"]
            rid = sid or did
            pinned_revisions[rid] = rid
        else:
            did, sid = node
            revision_ids.add(sid or did)
        reached_nodes.append((node, did, sid, paths))
    matching_revisions = {eid: rid for eid, rid in choices.items() if rid in revision_ids}

    def search_targets(revisions):
        return {row[0]: row for row in reader._search_rows(s, pid, revisions, payload, check=control.check)}

    targets = {rid: row for rid, row in search_targets(matching_revisions).items() if rid in endpoints}
    targets.update(search_targets(pinned_revisions))
    additions, related_content, citations = [], {}, {}

    def attach_paths(hit, paths):
        if not paths:
            return
        hit["traversal"] = paths[0].dto()
        if len(paths) > 1:
            hit["traversal_paths"] = [item.dto() for item in paths[1:]]

    def incoming_citation(path, did, content, locator):
        final = path.edges[-1]
        if final.step["direction"] == "incoming" and final.source_range:
            document = s.get(Revision, did)
            if offsets := _citation_offsets(document.content, locator, content, final.source_range):
                return content, *offsets
        return None

    for node, (rid, hit) in direct_by_node.items():
        hit["retrieval_origin"] = "direct"
        paths = graph.paths.get(node, ())
        did, sid = node
        for index, path in enumerate(paths):
            if path.edges[-1].step["direction"] != "incoming" or not path.edges[-1].source_range:
                continue
            if sid:
                content, locator = rows[rid].content, s.get(Revision, sid).locator
            else:
                content, locator = _visible_document_contents(s, did, hit["entity"]["entity_id"], endpoints), None
            if citation := incoming_citation(path, did, content, locator):
                citations[rid] = citation
                paths = [path, *paths[:index], *paths[index + 1:]]
                break
        attach_paths(hit, paths)
    for node, did, sid, paths in reached_nodes:
        rid = sid or did
        if rid not in targets:
            continue
        first = paths[0]
        edge = {**first.edges[-1].step, "resolution_status": "resolved"}
        pinned = edge.get("source_scope")
        excerpt_key = node if pinned else rid
        origin = s.get(Release, pinned["release_id"]) if pinned else release
        hit, content = _reference_hit(rid, targets[rid], edge, pid, analysis, origin, reader.service.studio_base_url)
        if len(first.edges) != 1:
            hit.pop("reference_path", None)
        if pinned:
            hit["target_scope"] = pinned
            if sid is None:
                content = s.get(Revision, did).content
            else:
                hit.update(section_reference(
                    reader.service.studio_base_url, pid, origin.id, s.get(Revision, did), s.get(Revision, sid),
                ))
        elif sid is None:
            content = _visible_document_contents(s, did, targets[rid][1], endpoints)
        if citation := incoming_citation(first, did, content, targets[rid][8] if sid else None):
            citations[excerpt_key] = citation
        if selected is not None and (pinned or rid not in selected):
            hit["outside_view"] = True
        attach_paths(hit, paths)
        related_content[excerpt_key] = content
        additions.append((excerpt_key, hit))

    emitted = {hit["entity"]["entity_revision_id"] for _, hit in primary + additions if "target_scope" not in hit}
    combined = primary + additions
    combined.extend((rid, hit) for rid, hit in direct[len(primary):] if hit["entity"]["entity_revision_id"] not in emitted)
    found, partial = _fit_reference_excerpts(
        combined[:limit], rows, related_content, query, terms, semantic, payload, citations=citations,
    )
    if evidence_spans is not None:
        for key, hit in found:
            if citation := citations.get(key):
                reference = hit["traversal"]["steps"][-1]["reference_id"]
                evidence_spans[reference] = citation[1:]
    extra["reached_depth"] = graph.reached_depth
    extra["stop_reasons"] = graph.stop_reasons
    if partial:
        extra["stop_reasons"].append("response_budget")
    return found, ranked_truncated or partial or bool(graph.stop_reasons), state, generation, extra


def _cap_serialized_hits(hits):
    """Enforce a second budget on the JSON actually returned to the caller."""
    result, size, truncated = [], 2, False
    for hit in hits:
        remaining = MAX_DATA_BYTES - size - 1
        encoded = canonical(hit).encode()
        if len(encoded) > remaining and hit["evidence_ids"]:
            # Keep the immutable chapter locator when a highly connected node
            # would otherwise exhaust the whole response with evidence IDs.
            hit["evidence_ids"] = []
            truncated = True
            encoded = canonical(hit).encode()
        size += len(encoded) + 1
        if size > MAX_DATA_BYTES:
            break
        result.append(hit)
    return result, truncated or len(result) < len(hits)


def search(reader, actor, pid, payload, *, metadata=None, control=None):
    mode = payload.get("retrieval_mode", "legacy")
    legacy = mode == "legacy"
    query = payload["query"].strip()
    limit = payload.get("limit", 8)
    if (
        mode not in {"legacy", "keyword", "hybrid", "auto"}
        or not query
        or len(payload["query"]) > MAX_QUERY
        or not 1 <= limit <= MAX_RESULTS
        or not 1 <= payload.get("max_excerpt_chars", MAX_EXCERPT) <= MAX_EXCERPT
        or not 1 <= payload.get("max_total_chars", MAX_TOTAL) <= MAX_TOTAL
    ):
        raise DomainError("VKS_INVALID_INPUT", "请输入 1–1000 字符的检索词并使用有效的结果和摘要预算", 422)
    depth = reference_depth(payload)
    direction = payload.get("reference_direction", "outgoing")
    if direction not in ("outgoing", "incoming", "both"):
        raise DomainError("VKS_INVALID_INPUT", "请选择有效的引用追踪方向", 422)
    workbench = (
        "reference_depth" in payload or "reference_direction" in payload
        or _uses_filter(payload) or "dependency_scope" in payload
    )
    control = control or SearchControl()
    # Keep the literal query for direct matches and embeddings. Question
    # connectors otherwise produce spurious cross-word CJK bigrams.
    focused = re.sub(r"请问|请帮我|(?:之后|后)?(?:如何|怎么|怎样)|是否|已经|可以吗|为什么|能否|应该", " ", query)
    terms = (tokens(focused) if not legacy else None) or tokens(query)
    service = reader.service
    assistant = getattr(service, "_search_assistant", None)
    with reader.db() as s:
        args, selected, filter_fingerprint = _filter_scope(reader, s, actor, pid, payload)
        view = _authorized_view(reader, s, actor, pid, args)
        baseline = _scope_key(reader, s, actor, pid, view)
        scoped = _apply_filter(view, selected)
        keyword = _keyword_collect(
            reader, s, actor, pid, args, query, terms, scoped, baseline, assistant, control,
        ) if mode == "keyword" else None
        if keyword is None:
            rows, chapters = _collect(reader, s, actor, pid, args, query.casefold(), scoped, control, legacy=legacy)
            corpus = sha(canonical([pid, [
                (c["revision_id"], c["document_revision_id"], c["document_name"], c["revision_sha256"])
                for c in chapters
            ]]))
        else:
            rows, lexical = keyword

    def check_baseline(s, fresh):
        control.check()
        if _scope_key(reader, s, actor, pid, fresh) != baseline:
            raise DomainError("VKS_VERSION_CONFLICT", "知识检索期间资料范围或权限已变化，请重新检索", 412)

    def fresh_scope(s):
        args, newest_selected, newest_fingerprint = _filter_scope(reader, s, actor, pid, payload)
        fresh = _authorized_view(reader, s, actor, pid, args)
        check_baseline(s, fresh)
        if selected != newest_selected or filter_fingerprint != newest_fingerprint:
            raise DomainError("VKS_VERSION_CONFLICT", "检索视图已变化，请重新检索", 412)
        return fresh

    def check_authentication():
        control.check()
        if control.reauthenticate and control.reauthenticate() != actor:
            raise DomainError("VKS_VERSION_CONFLICT", "知识检索期间认证身份或权限已变化，请重新检索", 412)

    def validate_scope():
        check_authentication()
        with reader.db() as s:
            fresh_scope(s)

    if keyword is None:
        lexical = []
        if not legacy:
            index = assistant._index(corpus, chapters, check=control.check) if assistant else ChapterIndex(
                chapters, check=control.check
            )
            lexical = [row["revision_id"] for row in index.rank(terms, label=query, check=control.check)]
    exact = [(rid, "exact") for rid, row in rows.items() if row.direct == "exact"]
    exact.sort(key=lambda pair: (rows[pair[0]].entity["name"], pair[0]))
    semantic, degraded, used = {}, None, "legacy" if legacy else "keyword"
    if mode in {"hybrid", "auto"}:
        if assistant:
            semantic, degraded, embedded = assistant.rag.search_cached(
                actor, pid, query, chapters, control, validate_scope
            )
            if embedded:
                used = "hybrid"
        else:
            degraded = "embedding_disabled"
    if not legacy and focused != query:
        # Only reorder a bounded lexical shortlist. Preserve exact matches,
        # then prefer titles containing the recurring subject of the question.
        repeated = {term for term, count in terms.items() if count > 1}
        if repeated:
            def title_score(rid):
                title = tokens(rows[rid].entity["name"])
                return bool(repeated.intersection(title)), len(terms.keys() & title.keys())

            lexical[:40] = sorted(lexical[:40], key=title_score, reverse=True)
    scores = fusion_scores(lexical, semantic)
    lexical_ids = set(lexical)
    ranked = exact + [
        (rid, "hybrid" if rid in semantic and rid in lexical_ids else "semantic" if rid in semantic else "fulltext")
        for rid in sorted(scores, key=lambda rid: (-scores[rid], rid))
        if rows[rid].direct != "exact"
    ]
    ranked.extend(
        (rid, "fulltext")
        for rid, row in sorted(rows.items(), key=lambda pair: (pair[1].entity["name"], pair[0]))
        if row.direct == "fulltext" and rid not in scores
    )
    if legacy:
        ranked.sort(key=lambda pair: (
            pair[1] != "exact", rows[pair[0]].entity["name"], rows[pair[0]].entity["entity_id"],
        ))
    check_authentication()
    with reader.db() as s:
        fresh = fresh_scope(s)
        analysis, release, choices, index, _, endpoints = fresh
        reference_state = generation = None
        traversal = {}

        def load_contents(found):
            scope = {rows[rid].entity["entity_id"]: rid for rid, _ in found}
            return {rid: content for rid, _, _, content, *_ in
                    reader._search_rows(s, pid, scope, args, None, check=control.check)}

        if depth and keyword is not None:
            # Only ranked direct hits can seed a reference walk or supply an excerpt.
            direct, _ = _ranked_hits(rows, ranked, payload.get("limit", 8))
            for rid, content in load_contents(direct).items():
                rows[rid] = replace(rows[rid], content=content)
        if workbench and depth:
            found, truncated, reference_state, generation, traversal = _expand_traversal(
                reader, s, actor, pid, fresh, selected, rows, ranked, query, terms, semantic, payload, control,
                evidence_spans=metadata.get("_evidence_spans") if metadata is not None else None,
            )
        elif depth:
            found, truncated, reference_state = _expand_references(
                reader, s, actor, pid, fresh, rows, ranked, query, terms, semantic, payload, control
            )
        else:
            found, truncated = _budget(rows, ranked, query, terms, semantic, payload,
                                       load_contents if keyword is not None else None)
        root_hits = [(rid, hit) for rid, hit in found if "target_scope" not in hit]
        reader._search_references(s, actor, pid, analysis, release, choices, index, endpoints, root_hits)
        hits = [hit for _, hit in found]
        hits, capped = _cap_serialized_hits(hits)
        control.check()
        if metadata is not None:
            retrieval = {"requested_mode": mode, "used_mode": used, "truncated": truncated or capped}
            if workbench:
                retrieval.update({
                    "requested_depth": depth, "requested_direction": direction, "reached_depth": 0,
                    "scope_limited": "current_access",
                    "stop_reasons": [], **traversal,
                })
                if capped and "response_budget" not in retrieval["stop_reasons"]:
                    retrieval["stop_reasons"].append("response_budget")
            if depth:
                retrieval["reference_index_state"] = reference_state
                retrieval["reference_result_count"] = sum(hit["match_kind"] == "reference" for hit in hits)
            if degraded:
                retrieval["degraded_reason"] = degraded
            metadata["retrieval"] = retrieval
            if filter_fingerprint is not None:
                metadata["view_fingerprint"] = filter_fingerprint
            if workbench and analysis:
                from .knowledge_workbench_scope import build_scope

                metadata["scope"] = build_scope(service, s, analysis, release, generation=generation)
            elif release:
                metadata["scope"] = saved_scope(service.release_dto(release))
            elif depth and analysis:
                metadata["scope"] = {
                    "project_id": pid, "analysis_set_id": analysis.id, "selection_version": analysis.selection_version,
                }
    return hits
