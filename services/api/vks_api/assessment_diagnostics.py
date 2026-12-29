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
from .knowledge_workbench_contracts import EvidenceRef
from .models import Revision
from .service import DomainError, canonical, sha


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
    return doc, old, target, chapter, new


def _locate(service, s, actor, pid, candidate, quote):
    doc, old, target, chapter, new = candidate
    if not quote or not quote.strip():
        return "chapter_changed", None
    if quote not in chapter.content:
        return "quote_missing", None
    left, right = unique_passage(doc, old, quote), unique_passage(target, chapter, quote)
    if not left or not right:
        return "quote_ambiguous", None
    ref = dict(new, quote=quote, source_span={"start": right.start, "end": right.end, "unit": "unicode_codepoint"})
    validate_evidence_ref(service, s, actor, pid, ref)
    if not same_citation_context(old, chapter, left, right):
        return "context_changed", None
    return "revalidation_required", right


def _selected_quotes(record):
    """Rebuild save_assessment's quote binding, never infer it from shared chapter IDs."""
    receipt = record["receipt"]
    quotes, refs = receipt.get("quotes"), receipt.get("evidence_refs")
    if record.get("version") != 1 or not isinstance(quotes, list) or not isinstance(refs, list) or len(quotes) != len(refs):
        return None

    def item_id(ref):
        return sha(canonical(EvidenceRef.model_validate(ref).model_dump(mode="json", exclude_none=True)))

    try:
        inputs = [item_id(r) for r in record["used_evidence"]]
        selected = [[] for _ in inputs]
        if len({q["pack_id"] for q in quotes}) > 1 or (receipt["answerability"] == "answerable" and not quotes):
            return None
        for citation, ref in zip(quotes, refs, strict=True):
            key, quote = item_id(ref), citation["quote"]
            if (not citation["pack_id"] or citation["item_id"] != key or inputs.count(key) != 1
                    or not quote.strip() or quote not in ref["quote"]):
                return None
            selected[inputs.index(key)].append(quote)
        return selected
    except (AttributeError, KeyError, ValueError, TypeError):
        return None


def _checks(service, s, actor, pid, record):
    selected = _selected_quotes(record)
    results = []
    for i, ref in enumerate(record["used_evidence"]):
        quotes = selected[i] if selected is not None else []
        check = _check(service, s, actor, pid, i + 1, ref, quotes=quotes)
        if selected is not None:
            check.input_role = "selected" if quotes else "context"
        check.excerpt_status = check.status
        check.chapter_equivalent = check.status in ("current", "migrated")
        if not check.chapter_equivalent:
            check.blocking_reasons = [check.status]
        results.append(check)
    return results


def _check(service, s, actor, pid, index, ref, *, quotes=()):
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
            candidate = _inspect_candidate(service, s, actor, pid, ref, check)
            if candidate:
                check.status, span = _locate(service, s, actor, pid, candidate, ref.get("quote"))
                if span:
                    check.candidate_start, check.candidate_end = span.start, span.end
                check.selected_quote_checks = [
                    _locate(service, s, actor, pid, candidate, quote)[0] for quote in quotes
                ]
        except DomainError as inaccessible:
            if inaccessible.status not in (403, 404, 409, 412, 422):
                raise
        if len(check.selected_quote_checks) != len(quotes):
            check.selected_quote_checks = ["scope_changed" if check.status == "scope_changed" else "unavailable"] * len(quotes)
        return check
    # Exact span and full input validated above, including every contained quotation.
    check.selected_quote_checks = ["migrated" if mapped else "current"] * len(quotes)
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
        loaded = graphs._load_selection(s, actor, pid, selection, graph_key, narrow=True)
        if not loaded:
            return None
        from .graph_gap_materials import project

        tree, root = selection
        record = tree.record(tree.find(pid, root, "graphs", graph_key))
        projection = project(graphs, s, actor, pid, record, loaded[4])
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
        evidence=_checks(service, s, actor, pid, record),
    )


def recovery_reason(graphs, s, actor, pid, form, gap, *, view=None):
    """Explain a disputed recovery only when all competing records can be read."""
    from collections import Counter

    from .business_graph_gap_ai import gap_model_config
    from .graph_gap_review import GapReview, prepare
    from .graph_review_authority import _receipts
    from .graph_review_recovery import historical_decision, recoverable
    from .knowledge_assessments import authorize_history_id

    diagnosis = {}
    archived = gap.review_reason == "proof_changed" and gap.review_history
    service = graphs.links.service
    if not service._can(s, actor, pid, "knowledge:edit"):
        return None

    def prepare_visible(query, config):
        try:
            return prepare(graphs, s, actor, pid, query, config, view=view)
        except DomainError as error:
            if error.code == "VKS_EVIDENCE_STALE":
                gap.recovery_checks = list(dict.fromkeys((*gap.recovery_checks, "evidence_changed")))
            raise

    try:
        selection = graphs._selected_graphs(s, actor, pid, None, str(form.analysis_set_id))
        if not selection:
            return None
        tree, root = selection
        ref = tree.find(pid, root, "graphs", form.graph_key)
        if not ref:
            return None
        record = tree.record(ref)
        if gap.key in record.get("gap_judgments", {}) and record.get("gap_ids", {}).get(gap.key) == gap.gap_id:
            from .graph_review_authority import authority_block
            from .graph_review_comparison import active_checks, visible_judgment

            if not visible_judgment(gap):
                return None
            records = _receipts(s, pid, form.graph_key, gap.key)
            for receipt_id, _ in records:
                authorize_history_id(service, s, actor, pid, receipt_id)
            aid = str(form.analysis_set_id)
            proof = record["gap_judgments"][gap.key]
            if proof.get("members") and proof.get("quotes"):
                config = gap_model_config(service, actor, pid, session=s)
                query = GapReview(analysis_set_id=aid, graph_key=form.graph_key, gap_ids=[form.gap_id])
                prepared = prepare_visible(query, config)
                blocked, reasons, comparisons = active_checks(
                    graphs, s, actor, pid, aid, selection, record, gap.key, ref, prepared, config, diagnosis=diagnosis)
                gap.recovery_diagnosis = diagnosis.get("recovery_diagnosis")
                gap.verdict_comparisons = comparisons
                gap.recovery_checks = list(dict.fromkeys((*reasons, *gap.recovery_checks)))
            else:
                blocked = authority_block(s, tree, root, pid, aid, record, gap.key, ref)
            return blocked
        if not archived or not recoverable(record, gap.key):
            return None
        from .assessment_inheritance import review_index, review_pins

        pin = review_pins(review_index(tree, pid, root), record).get("assessment_pins", {}).get(gap.key)
        if pin:
            authorize_history_id(service, s, actor, pid, pin["assessment_id"])
        config = gap_model_config(service, actor, pid, session=s)
        query = GapReview(analysis_set_id=form.analysis_set_id, graph_key=form.graph_key, gap_ids=[form.gap_id])
        prepared = prepare_visible(query, config)
        if gap.key not in prepared[2]:
            return None
        reasons = Counter()
        comparisons = []
        historical_decision(graphs, s, actor, pid, query, prepared, gap.key, diagnostics=reasons,
                            comparisons=comparisons, diagnosis=diagnosis)
        for result in comparisons:
            authorize_history_id(service, s, actor, pid, str(result.assessment_id))
        gap.verdict_comparisons = comparisons
        gap.recovery_checks = list(reasons)
        gap.recovery_diagnosis = diagnosis.get("recovery_diagnosis")
        if comparisons and ("later_receipt" in reasons or "order_unproven" in reasons):
            return "later_receipt" if "later_receipt" in reasons else "order_unproven"
    except DomainError as exc:
        if exc.status not in (403, 404, 409, 412, 422) and exc.code not in {"VKS_CONTENT_PRUNED", "VKS_MODEL_NOT_CONFIGURED"}:
            raise
    return None
