"""Read-only receipt comparisons. Suggested spans never authorize an assessment."""

from uuid import UUID

from .business_graph_contracts import ReceiptComparison, ReceiptEvidenceCheck
from .graph_evolution_repairs import same_citation_context, unique_passage
from .graph_material import graph_evidence
from .graph_review_sources import same_scope
from .knowledge_assessments import (
    _authorize_receipt_inputs,
    _current_refs,
    _question_fingerprint,
    _receipt_question,
    _stored_receipt,
)
from .knowledge_evidence import _selected_scope, resolve_scope, validate_evidence_ref
from .models import Revision
from .service import DomainError


def _inspect_candidate(service, s, actor, pid, ref, check):
    """Only disclose accessible current revisions belonging to the same document."""
    aid = ref["source_scope"].get("analysis_set_id")
    if not aid or ref["scope_relation"] != "root" or not ref.get("section_revision_id"):
        return
    _, _, scope = resolve_scope(service, s, actor, pid, {"analysis_set_id": aid})
    _, _, choices = _selected_scope(service, s, actor, pid, scope)
    doc = s.get(Revision, ref["document_revision_id"])
    old = s.get(Revision, ref["section_revision_id"])
    if doc.entity_id not in choices or old.entity_id not in choices:
        return
    target, chapter = (s.get(Revision, choices[r.entity_id]) for r in (doc, old))
    if not all(r and r.project_id == pid and service._visible_revision(s, actor, pid, r) for r in (target, chapter)):
        return
    # Recheck membership, stable keys and embeds before inspecting or exposing a replacement.
    new = dict(
        ref,
        source_scope=scope,
        document_revision_id=target.id,
        section_revision_id=chapter.id,
        content_sha256=chapter.semantic_content_sha256,
    )
    new.pop("quote", None)
    new.pop("source_span", None)
    validate_evidence_ref(service, s, actor, pid, new)
    check.current_document_revision_id = UUID(target.id)
    check.current_section_revision_id = UUID(chapter.id)
    if not same_scope(doc, target, old, chapter) or graph_evidence(doc) or graph_evidence(target):
        check.status = "scope_changed"
        return
    quote = ref.get("quote")
    if not quote or not quote.strip():
        check.status = "chapter_changed"
        return
    if quote not in chapter.content:
        check.status = "quote_missing"
        return
    left, right = unique_passage(doc, old, quote), unique_passage(target, chapter, quote)
    if not left or not right:
        check.status = "quote_ambiguous"
        return
    if not same_citation_context(old, chapter, left, right):
        check.status = "context_changed"
        return
    new.update(quote=quote, source_span=dict(start=right.start, end=right.end, unit="unicode_codepoint"))
    validate_evidence_ref(service, s, actor, pid, new)
    check.status = "revalidation_required"
    check.candidate_start, check.candidate_end = right.start, right.end


def _check(service, s, actor, pid, index, ref):
    check = ReceiptEvidenceCheck(
        index=index,
        status="unavailable",
        original_document_revision_id=ref["document_revision_id"],
        original_section_revision_id=ref.get("section_revision_id"),
    )
    effective = []
    try:
        mapped = _current_refs(service, s, actor, pid, [ref], effective=effective)
    except DomainError as error:
        if error.status not in (403, 404, 409, 412, 422):
            raise
        try:
            _inspect_candidate(service, s, actor, pid, ref, check)
        except DomainError as inaccessible:
            if inaccessible.status not in (403, 404, 409, 412, 422):
                raise
        return check
    return ReceiptEvidenceCheck(
        **check.model_dump(exclude={"status", "current_document_revision_id", "current_section_revision_id"}),
        status="migrated" if mapped else "current",
        current_document_revision_id=effective[0]["document_revision_id"],
        current_section_revision_id=effective[0].get("section_revision_id"),
    )


def _contexts(service, s, actor, pid, graph_key, key, aid, release):
    """Compare only fully visible graph scopes, including the exact parent when available."""
    from .business_graph_generation import review_contexts
    from .business_graphs import BusinessGraphService
    from .versioning.service import VersionService

    graphs = BusinessGraphService(service)

    def scope(selection):
        if not selection:
            return None
        loaded = graphs._load_selection(s, actor, pid, selection, graph_key)
        if not loaded:
            return None
        projection = loaded[4]
        pair = review_contexts(projection.graph).get(key)
        if pair and set(pair[1]) <= projection.evidence.keys():
            return pair
        return None

    result = {}
    try:
        live = graphs._selected_graphs(s, actor, pid, None, aid)
        current = scope(live)
        if not current:
            return result
        result["current_context_count"] = len(current[1])
        original = scope(graphs._selected_graphs(s, actor, pid, release, None))
        if original:
            result.update(original_context_count=len(original[1]), context_changed=original != current)
        tree, root = live
        record = tree.record(tree.find(pid, root, "graphs", graph_key))
        if record.get("previous_graph_ref") and record.get("release_id"):
            versions = VersionService(service)
            versions.authorize_read_scope(s, actor, pid, record["release_id"])
            versions._named(s, pid, record["release_id"])
            parent = graphs._selected_graphs(s, actor, pid, record["release_id"], None)
            if parent and parent[0].find(pid, parent[1], "graphs", graph_key) == record["previous_graph_ref"]:
                previous = scope(parent)
                if previous:
                    result.update(
                        parent_context_count=len(previous[1]), parent_inputs_extended=set(previous[1]) < set(current[1])
                    )
    except DomainError as error:
        if error.status not in (403, 404) and error.code != "VKS_CONTENT_PRUNED":
            raise
    return result


def compare_receipt(service, s, actor, pid, graph_key, gap, aid):
    state = gap.assessment_state
    if not state or not state.assessment_id:
        return None
    try:
        record = _stored_receipt(service, s, actor, pid, str(state.assessment_id))
        if record["receipt"]["subject"] != {"graph_key": graph_key, "gap_key": gap.key}:
            return None
        _authorize_receipt_inputs(service, s, actor, pid, record)
        original, supporting = _receipt_question(service, s, actor, pid, record)
    except DomainError as error:
        if error.status in (403, 404) or error.code == "VKS_CONTENT_PRUNED":
            return None
        raise
    return ReceiptComparison(
        assessment_id=state.assessment_id,
        graph_release_id=record["graph_release_id"],
        original_question=original.question,
        original_missing_evidence=original.missing_evidence,
        question_changed=original.question != gap.question,
        missing_evidence_changed=original.missing_evidence != gap.missing_evidence,
        original_fingerprint_matches=_question_fingerprint(original, supporting) == record["question"],
        **_contexts(service, s, actor, pid, graph_key, gap.key, aid, record["graph_release_id"]),
        original_support_count=len(supporting),
        current_support_count=len(gap.evidence),
        evidence=[_check(service, s, actor, pid, i, ref) for i, ref in enumerate(record["used_evidence"], 1)],
    )
