"""Collect and read exact, permission-checked passages without a model call."""

import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from hmac import compare_digest
from hmac import digest as hmac_digest
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import Depends, Query, Request
from pydantic import BaseModel, Field

from .connector_source import ROOT as _CONNECTOR_ROOT  # noqa: F401 - add connector sources
from .document_reference_contracts import ContentStatus, Digest, Direction, ReferenceBaseline, ReferenceId
from .documents import DocumentService
from .knowledge_workbench_contracts import EvidenceRef, Scope
from .knowledge_workbench_scope import resolve_scope
from .models import Entity, KnowledgeEvidencePack
from .prototype_contracts import PrototypeEnvelope
from .prototype_read import selected_id
from .reading import ReadingService
from .service import Actor, DomainError, canonical, sha

# isort: split
from vks_connect.reference_traversal import evidence_attribution

MAX_PAGE_BYTES = 56 * 1024
EVIDENCE_VERSION = "vks.evidence-pack/1"


class EvidenceCollect(ReferenceBaseline):
    question: str = Field(min_length=1, max_length=1000)
    view_id: UUID | None = None
    view_row_version: int | None = Field(default=None, ge=1, strict=True)
    reference_depth: int = Field(default=2, ge=0, le=3, strict=True)
    reference_direction: Direction = "outgoing"
    dependency_scope: Literal["within_view", "within_release"] = "within_release"
    max_items: int = Field(default=40, ge=1, le=40, strict=True)
    max_total_chars: int = Field(default=24000, ge=1, le=24000, strict=True)
    page_size: int = Field(default=8, ge=1, le=40, strict=True)
    max_page_chars: int = Field(default=6000, ge=1, le=6000, strict=True)


class ReferenceTraversalStep(BaseModel):
    edge_kind: Literal["explicit_reference", "embed"]
    direction: Literal["outgoing", "incoming"] | None = None
    reference_id: ReferenceId
    source_document_revision_id: UUID
    source_section_revision_id: UUID | None
    target_document_revision_id: UUID
    target_section_revision_id: UUID | None
    content_status: ContentStatus
    source_scope: Scope | None = None


class ReferenceTraversalPath(BaseModel):
    root_section_revision_id: UUID | None
    depth: int = Field(ge=1, le=3)
    steps: list[ReferenceTraversalStep] = Field(min_length=1, max_length=3)


class EvidenceItem(BaseModel):
    item_id: str
    source: EvidenceRef
    quote: str
    quote_range: dict
    retrieval_origin: Literal["direct", "reference"]
    reference_ids: list[str]
    traversal: ReferenceTraversalPath | None = None
    traversal_paths: list[ReferenceTraversalPath] | None = None
    outside_view: bool | None = None


class EvidencePage(BaseModel):
    pack_id: UUID
    schema_version: Literal["vks.evidence-pack/1"]
    question: str
    scope: Scope
    fingerprint: Digest
    items: list[EvidenceItem]
    assessment: None = None
    gaps: list[dict]
    next_cursor: str | None = None
    truncated: bool
    stop_reasons: list[str]
    scope_limited: Literal["current_access"] = "current_access"


def _stale():
    return DomainError("VKS_EVIDENCE_STALE", "证据依据已变化，请重新收集", 412)


def _missing():
    return DomainError("VKS_TARGET_UNAVAILABLE", "当前范围内无法读取此证据", 404)


def _selected_scope(service, s, actor, pid, baseline, scopes=None):
    if baseline["project_id"] != pid:
        raise _missing()
    if scopes is None:
        scopes = s.info.setdefault("vks_evidence_scope", {}) if s.info.get("vks_read_only") else {}
    cache_key = actor, pid, canonical(baseline)
    if cache_key in scopes:
        return scopes[cache_key]
    analysis, release, actual = resolve_scope(service, s, actor, pid, baseline)
    if {key: value for key, value in baseline.items() if key != "generation"} != actual:
        raise _stale()
    choices, _ = ReadingService(service).selections(s, analysis, release)
    result = analysis, release, choices
    scopes[cache_key] = result
    return result


def _entire_document_visible(service, s, actor, pid, choices, entity, document):
    sections = DocumentService._sections(s, entity, document)
    return bool(sections) and all(
        choices.get(row.entity_id) == row.id and service._visible_revision(s, actor, pid, row) for row in sections
    )


def _embed_fingerprint(service, s, actor, analysis, release, entity, document, section):
    from .document_embeds import document_embeds, may_have_embeds

    if not may_have_embeds(document):
        return None

    return document_embeds(
        service,
        s,
        actor,
        analysis,
        release,
        document.id,
        section_revision_id=section.id if section else None,
        include_content=False,
    )["composite_content_fingerprint"]


def validate_evidence_ref(service, s, actor, pid, ref, *, scopes=None):
    """Check identity, authorization, original quotation, and current inputs."""
    source = EvidenceRef.model_validate(ref).model_dump(mode="json", exclude_none=True)
    analysis, release, choices = _selected_scope(service, s, actor, pid, source["source_scope"], scopes)
    entity, doc = selected_id(s, service, actor, pid, choices, source["document_revision_id"], "document")
    if entity.id != source["document_id"] or source.get("document_key", entity.stable_key) != entity.stable_key:
        raise _missing()
    section = None
    if sid := source.get("section_revision_id"):
        child, section = selected_id(s, service, actor, pid, choices, sid, "section")
        if child.stable_key != source["section_key"] or sid not in DocumentService.section_members(
            s, entity, doc, {sid}
        ):
            raise _missing()
    original = section or doc
    if original.semantic_content_sha256 != source["content_sha256"]:
        raise _stale()
    span = source.get("source_span")
    if span:
        if section is None and not _entire_document_visible(service, s, actor, pid, choices, entity, doc):
            raise _missing()
        if span["end"] > len(original.content) or (
            "quote" in source and original.content[span["start"] : span["end"]] != source["quote"]
        ):
            raise _stale()
    if _embed_fingerprint(service, s, actor, analysis, release, entity, doc, section) != source.get(
        "composite_content_fingerprint"
    ):
        raise _stale()
    return doc, section


def _pack_payload(service, s, actor, pid, pack_id):
    service.require(s, actor, pid)
    row = s.get(KnowledgeEvidencePack, pack_id)
    if not row or row.project_id != pid or row.actor_id != actor.id:
        raise _missing()
    try:
        raw = service.objects.read(row.object_key)
        if sha(raw) != row.object_key:
            raise ValueError("hash")
        return json.loads(raw)
    except (OSError, ValueError) as exc:
        raise DomainError("VKS_INTEGRITY_ERROR", "证据包校验失败", 409) from exc


def _path_endpoints(item):
    paths = (item.get("traversal") or {}, *(item.get("traversal_paths") or ()))
    for step in (step for path in paths for step in path.get("steps", ())):
        for prefix in ("source", "target"):
            scope = step.get("source_scope") if prefix == "target" else None
            yield scope, step[prefix + "_document_revision_id"], step.get(prefix + "_section_revision_id")


def _prefetch_evidence(s, sources, items):
    """Fetch only cited revisions and path endpoints before the per-endpoint checks."""
    from .document_references import _revisions_without_body

    documents, quoted, intermediates = set(), set(), set()
    for did, sid in sources:
        documents.add(did)
        quoted.add(did)
        if sid:
            quoted.add(sid)
    for item in items:
        for _, did, sid in _path_endpoints(item):
            documents.add(did)
            intermediates.add(did)
            if sid:
                intermediates.add(sid)
    reader = ReadingService(None)
    revisions = reader.revision_rows(s, quoted)
    paths = _revisions_without_body(s, intermediates - quoted)
    reader.preload(s, paths.values())
    revisions.extend(paths.values())
    DocumentService.prefetch_section_members(
        s, [(s.get(Entity, row.entity_id), row) for row in revisions if row.id in documents]
    )


def _check_paths(service, s, actor, pid, choices, item, checked, scopes):
    for scope, did, sid in _path_endpoints(item):
        key = (scope["scope_fingerprint"] if scope else None, did, sid)
        if key in checked:
            continue
        selected = _selected_scope(service, s, actor, pid, scope, scopes)[2] if scope else choices
        entity, doc = selected_id(s, service, actor, pid, selected, did, "document")
        if sid:
            selected_id(s, service, actor, pid, selected, sid, "section")
            if sid not in DocumentService.section_members(s, entity, doc, {sid}):
                raise _missing()
        checked.add(key)


def _check_generation(service, s, analysis, release, scope):
    if generation := scope.get("generation"):
        from .document_references import _index_data

        _, actual, _, _ = _index_data(service, s, analysis, release, metadata_only=True)
        if actual != generation:
            raise _stale()


def _check_view(service, s, actor, pid, guard):
    if not guard:
        return
    from .knowledge_views import resolve_view_selection

    try:
        _, _, _, current = resolve_view_selection(service, s, actor, pid, guard["request"])
    except DomainError as error:
        if error.code in {"VKS_VERSION_CONFLICT", "VKS_VIEW_INCOMPATIBLE", "VKS_TARGET_UNAVAILABLE"}:
            raise _stale() from error
        raise
    if current != guard["fingerprint"]:
        raise _stale()


def require_current_evidence_pack(service, s, actor, pid, pack_id):
    pack = _pack_payload(service, s, actor, pid, pack_id)
    scopes = {}
    analysis, release, choices = _selected_scope(service, s, actor, pid, pack["scope"], scopes)
    _check_generation(service, s, analysis, release, pack["scope"])
    _check_view(service, s, actor, pid, pack.get("_view_guard"))
    sources = (item["source"] for item in pack["items"])
    _prefetch_evidence(
        s, ((ref["document_revision_id"], ref.get("section_revision_id")) for ref in sources), pack["items"]
    )
    checked = set()
    for item in pack["items"]:
        validate_evidence_ref(service, s, actor, pid, item["source"], scopes=scopes)
        _check_paths(service, s, actor, pid, choices, item, checked, scopes)
    return pack


def _cursor(service, pack, offset):
    payload = canonical([EVIDENCE_VERSION, pack["pack_id"], pack["fingerprint"], offset]).encode()
    signature = hmac_digest(service.bootstrap_token.encode(), payload, "sha256")
    return urlsafe_b64encode(signature + payload).decode().rstrip("=")


def _cursor_offset(service, pack, cursor):
    if not cursor:
        return 0
    try:
        raw = urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        version, pack_id, fingerprint, offset = json.loads(raw[32:])
        if (
            (version, pack_id, fingerprint) != (EVIDENCE_VERSION, pack["pack_id"], pack["fingerprint"])
            or type(offset) is not int
            or not 0 < offset < len(pack["items"])
            or not compare_digest(cursor, _cursor(service, pack, offset))
        ):
            raise ValueError
        return offset
    except (ValueError, TypeError, UnicodeError) as exc:
        raise DomainError("VKS_CURSOR_STALE", "证据续读位置已失效，请重新打开证据包", 409) from exc


def _page(service, pack, cursor=None):
    index = _cursor_offset(service, pack, cursor)
    data = {
        key: value for key, value in pack.items() if key not in {"items", "page_size", "max_page_chars", "_view_guard"}
    }
    data.update(items=[], next_cursor=None)
    chars = 0
    for item in pack["items"][index : index + pack["page_size"]]:
        quote_chars = len(item["quote"])
        if chars + quote_chars > pack["max_page_chars"]:
            break
        data["items"].append(item)
        if len(canonical(data).encode()) > MAX_PAGE_BYTES - 1024:
            data["items"].pop()
            break
        chars += quote_chars
    end = index + len(data["items"])
    if end < len(pack["items"]):
        if end == index:
            raise DomainError("VKS_BUDGET_EXCEEDED", "证据条目超过单页大小", 413)
        data["next_cursor"] = _cursor(service, pack, end)
    return data


def _collect_items(service, s, actor, pid, hits, scope, question, max_items, max_chars, max_page_chars, evidence_spans):
    from .interactive_ai import tokens
    from .knowledge_search import MAX_EXCERPT, _excerpt, _reference_quote

    scopes = {}
    root = _selected_scope(service, s, actor, pid, scope, scopes)
    _check_generation(service, s, root[0], root[1], scope)
    terms = tokens(question)
    items, used, reasons, checked = [], 0, [], set()
    omitted_incoming = False
    candidates = []
    for hit in hits:
        row = hit["entity"]
        did = hit.get("document_revision_id") or (row["entity_revision_id"] if row["type"] == "document" else None)
        sid = hit.get("target_section_revision_id") or (row["entity_revision_id"] if row["type"] == "section" else None)
        if not did or row["type"] not in {"document", "section"}:
            continue
        if hit.get("excerpt", "").strip() or hit.get("excerpt_truncated"):
            candidates.append((did, sid, hit))
    _prefetch_evidence(s, ((did, sid) for did, sid, _ in candidates), (hit for _, _, hit in candidates))
    for did, sid, hit in candidates:
        pinned_scope = hit.get("target_scope")
        analysis, release, choices = _selected_scope(service, s, actor, pid, pinned_scope, scopes) if pinned_scope else root
        entity, document = selected_id(s, service, actor, pid, choices, did, "document")
        section = section_key = None
        if sid:
            subject, section = selected_id(s, service, actor, pid, choices, sid, "section")
            if sid not in DocumentService.section_members(s, entity, document, {sid}):
                continue
            section_key = subject.stable_key
        elif not _entire_document_visible(service, s, actor, pid, choices, entity, document):
            continue
        original = section or document
        excerpt = hit.get("excerpt", "")
        allowance = min(max_page_chars, max_chars - used)
        steps = (hit.get("traversal") or {}).get("steps", ())
        occurrence = evidence_spans.get(steps[-1]["reference_id"]) if steps and steps[-1].get("direction") == "incoming" else None
        if occurrence:
            begin, end = occurrence
            if end - begin > allowance:
                omitted_incoming = True
                reasons.append("response_budget")
                if not allowance:
                    break
                continue
            quote, start = _reference_quote(
                original.content, begin, end, min(allowance, max(len(excerpt), end - begin)),
            )
            if len(quote) < len(excerpt):
                reasons.append("response_budget")
        else:
            if not excerpt.strip():
                # A ranked hit with no search preview can still use the evidence pack's own budget.
                if hit["match_kind"] == "reference":
                    excerpt = original.content[:MAX_EXCERPT]
                else:
                    excerpt, _ = _excerpt(original.content, question, terms, None, MAX_EXCERPT)
                if not excerpt.strip():
                    continue
            start = hit.get("excerpt_start")
            if start is None:
                start = original.content.find(excerpt)
            elif original.content[start : start + len(excerpt)] != excerpt:
                continue
            if start < 0:
                continue
            quote = excerpt[:allowance]
            if len(quote) < len(excerpt):
                reasons.append("response_budget")
                if not allowance:
                    break
                if not quote.strip():
                    stripped = excerpt.lstrip()
                    start += len(excerpt) - len(stripped)
                    quote = stripped[:allowance]
        if len(items) == max_items:
            reasons.append("result_limit")
            break
        span = {"start": start, "end": start + len(quote)}
        source = EvidenceRef(
            document_id=entity.id,
            document_revision_id=did,
            document_key=entity.stable_key,
            section_revision_id=sid,
            section_key=section_key,
            content_sha256=original.semantic_content_sha256,
            composite_content_fingerprint=_embed_fingerprint(
                service, s, actor, analysis, release, entity, document, section
            ),
            source_scope=pinned_scope or scope,
            scope_relation="pinned_dependency" if pinned_scope else "root",
            source_span={**span, "unit": "unicode_codepoint"},
            quote=quote,
        ).model_dump(mode="json", exclude_none=True)
        attribution = evidence_attribution(hit)
        _check_paths(service, s, actor, pid, root[2], attribution, checked, scopes)
        item = {
            "item_id": sha(canonical(source)),
            "source": source,
            "quote": quote,
            "quote_range": {
                "basis": "section_unicode_codepoints" if sid else "document_unicode_codepoints",
                **span,
            },
            "retrieval_origin": hit.get("retrieval_origin", "direct"),
            **attribution,
        }
        items.append(item)
        used += len(quote)
    return items, reasons, omitted_incoming


def _pinned_pack(service, actor, pid, request, pins, control):
    """A full, server-selected comparison needs no additional search hits."""
    from .knowledge_search import _authorized_view

    question = request["question"].strip()
    with service.db() as s:
        control.check()
        _authorized_view(ReadingService(service), s, actor, pid, request)
        _, _, scope = resolve_scope(service, s, actor, pid, request)
        items, limits, omitted = _collect_items(
            service, s, actor, pid, pins, scope, question, request["max_items"],
            request["max_total_chars"], request["max_page_chars"], {},
        )
        if limits or omitted or len(items) != len(pins) or any(
            item["source"].get("document_revision_id") != pin["document_revision_id"]
            or item["source"].get("section_revision_id") != pin["entity"]["entity_revision_id"]
            or item["quote"] != pin["excerpt"]
            for item, pin in zip(items, pins, strict=True)
        ):
            return None
        pack = dict(schema_version=EVIDENCE_VERSION, question=question, scope=scope, items=items,
                    assessment=None, gaps=[], truncated=False, stop_reasons=[], scope_limited="current_access",
                    page_size=request["page_size"], max_page_chars=request["max_page_chars"])
        control.check()
        persist_pack(service, s, actor, pid, pack)
        return _page(service, pack)


def collect_evidence(service, actor, pid, request, *, control=None, edit_hits=()):
    question = request["question"].strip()
    if not question:
        raise DomainError("VKS_INVALID_INPUT", "请输入需要检索的问题")
    from .knowledge_search import MAX_EXCERPT, SearchControl

    control = control or SearchControl()
    output, meta = {}, {"_evidence_spans": {}}
    output.update(
        {
            key: request[key]
            for key in (
                "release_id",
                "analysis_set_id",
                "view_id",
                "view_row_version",
                "reference_depth",
                "reference_direction",
                "dependency_scope",
            )
            if key in request
        }
    )
    output.update(query=question, retrieval_mode="keyword", kinds=["section", "document"], limit=20)
    if request.get("reference_direction") in ("incoming", "both"):
        output["max_excerpt_chars"] = min(request["max_page_chars"], MAX_EXCERPT)
    if (edit_hits and len(edit_hits) == request["max_items"] and request.get("analysis_set_id")
            and not request.get("view_id") and not request.get("view_row_version")
            and not request.get("release_id") and not control.reauthenticate):
        direct = _pinned_pack(service, actor, pid, request, edit_hits, control)
        if direct is not None:
            return direct
    hits = service.search(actor, pid, output, metadata=meta, control=control)
    # Preserve the strongest direct matches while reserving up to a third
    # of a short pack for linked sources. Unused slots fall back to direct hits.
    if request.get("reference_direction") == "both" and len(hits) > request["max_items"]:
        direct = [hit for hit in hits if hit.get("retrieval_origin") != "reference"]
        linked = [hit for hit in hits if hit.get("retrieval_origin") == "reference"]
        count = min(len(linked), request["max_items"] // 3)
        split = request["max_items"] - count
        hits = direct[:split] + linked[:count] + direct[split:] + linked[count:]
    # Only the server-side draft job can supply pinned target passages. They
    # still go through selected_id, visibility and exact source-span validation.
    if edit_hits:
        hits = [*edit_hits, *hits]
    scope = meta["scope"]
    guard = None
    if meta.get("view_fingerprint"):
        guard = {
            "request": {
                key: output[key]
                for key in ("analysis_set_id", "release_id", "view_id", "view_row_version")
                if key in output
            },
            "fingerprint": meta["view_fingerprint"],
        }
    with service.db() as s:
        _check_view(service, s, actor, pid, guard)
        items, limits, omitted_incoming = _collect_items(
            service,
            s,
            actor,
            pid,
            hits,
            scope,
            question,
            request["max_items"],
            request["max_total_chars"],
            request["max_page_chars"],
            meta["_evidence_spans"],
        )
        reasons = list(dict.fromkeys([*meta["retrieval"].get("stop_reasons", []), *limits]))
        gaps = []
        if not items:
            gaps.append(
                {"kind": "missing_evidence", "message": "当前范围没有匹配的准确原文，可调整问题或接入缺少的来源。"}
            )
        if "index_unavailable" in reasons:
            gaps.append(
                {"kind": "reference_index_unavailable", "message": "引用索引暂不可用，当前结果只包含可读取的原文。"}
            )
        if omitted_incoming:
            gaps.append(
                {"kind": "reference_quote_budget", "message": "证据字符预算不足，已省略无法完整引用的引用方原文。"}
            )
        pack = {
            "schema_version": EVIDENCE_VERSION,
            "question": question,
            "scope": scope,
            "items": items,
            "assessment": None,
            "gaps": gaps,
            "truncated": meta["retrieval"]["truncated"] or bool(limits),
            "stop_reasons": reasons,
            "scope_limited": "current_access",
            "page_size": request["page_size"],
            "max_page_chars": request["max_page_chars"],
        }
        if guard:
            pack["_view_guard"] = guard
        control.check()
        persist_pack(service, s, actor, pid, pack)
        return _page(service, pack)


def persist_pack(service, s, actor, pid, pack):
    """Store a fresh, validated set of ordered items and its original view guard."""
    pack.pop("fingerprint", None)
    pack.pop("pack_id", None)
    fingerprint = sha(canonical(pack))
    pack_id = str(uuid5(NAMESPACE_URL, f"vks-evidence:{pid}:{actor.id}:{fingerprint}"))
    pack.update(pack_id=pack_id, fingerprint=fingerprint)
    # Validate every real page before storage and any paid evaluation. A
    # character budget alone cannot bound the UTF-8 payload with nested quotes.
    if "page_size" in pack:
        cursor = None
        while True:
            page = _page(service, pack, cursor)
            if not (cursor := page["next_cursor"]):
                break
    service._idempotency_lock(s, actor, pid, "evidence.collect", pack_id)
    if not s.get(KnowledgeEvidencePack, pack_id):
        key = service._put_object(canonical(pack).encode())
        s.add(
            KnowledgeEvidencePack(
                id=pack_id,
                project_id=pid,
                actor_id=actor.id,
                fingerprint=fingerprint,
                object_key=key,
            )
        )


def install_knowledge_evidence_routes(app, service, actor, envelope):
    prefix = "/api/v4/projects/{pid}/knowledge/evidence-packs"
    actor_dep = Depends(actor)

    @app.post(prefix, response_model=PrototypeEnvelope[EvidencePage], response_model_exclude_unset=True)
    def collect(pid: str, form: EvidenceCollect, request: Request, a: Annotated[Actor, actor_dep]):
        return envelope(request, collect_evidence(service, a, pid, form.model_dump(mode="json", exclude_none=True)))

    @app.get(prefix + "/{pack_id}", response_model=PrototypeEnvelope[EvidencePage], response_model_exclude_unset=True)
    def read(
        pid: str,
        pack_id: UUID,
        request: Request,
        a: Annotated[Actor, actor_dep],
        cursor: str | None = Query(default=None, min_length=1, max_length=512),
        release_id: UUID | None = None,
    ):
        with ReadingService(service).db() as s:
            data = require_current_evidence_pack(service, s, a, pid, str(pack_id))
            if release_id and data["scope"].get("release_id") != str(release_id):
                raise _missing()
            return envelope(request, _page(service, data, cursor))
