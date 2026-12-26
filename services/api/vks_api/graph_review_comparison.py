"""Compare authorized receipt inputs with the actual, bound graph proof."""

from .assessment_diagnostics import _selected_quotes
from .business_graph_contracts import VerdictComparison
from .graph_review_authority import _legacy_block, _receipts, authority_block, review_origin
from .knowledge_assessments import (
    EVALUATOR_VERSION,
    _authorize_receipt_inputs,
    _current_refs,
    _input_fingerprint,
    _project_receipt,
    _question_fingerprint,
    _receipt_question,
    _stored_receipt,
)
from .service import DomainError, canonical, sha
from .versioning.graphs import GRAPH_WORKSPACE


def _order(s, tree, pid, aid, prior, key, ref, origin, pair, blocked):
    if origin is None:
        return _legacy_block(s, tree, pid, aid, prior, key, ref, [pair]) or "before"
    if blocked == "order_unproven":
        return "order_unproven"
    if not blocked:
        return "before"
    # A changed set digest alone cannot establish which individual row is new.
    members = origin.get("observed")
    if members is None:
        return "order_unproven"
    return "before" if sha(canonical(pair)) in members else "later_receipt"


def _diagnostic_sources(service, s, actor, pid, sources, reasons):
    """Count provable spans individually, without making a partial receipt usable."""
    effective = []
    for source in sources:
        try:
            _current_refs(service, s, actor, pid, [source], effective=effective)
        except DomainError as exc:
            if exc.code not in {"VKS_EVIDENCE_STALE", "VKS_TARGET_UNAVAILABLE", "VKS_NOT_FOUND", "VKS_INVALID_INPUT"}:
                raise
            if "sources_unproven" not in reasons:
                reasons.append("sources_unproven")
    return effective


def _pins(proof, prepared, key):
    old = {p["key"]: p for p in proof.get("supplements", ())}
    pins = {p["key"]: p for p in prepared.supplements.get(key, ())}
    return old, pins, {k for k in old.keys() | pins.keys() if old.get(k) != pins.get(k)}


def _compare(service, s, actor, pid, aid, item, index, proof, identity, rid, order, context, unproven):
    record = _stored_receipt(service, s, actor, pid, rid)
    _authorize_receipt_inputs(service, s, actor, pid, record)
    original, supporting = _receipt_question(service, s, actor, pid, record)
    receipt = record["receipt"]
    sources = record["used_evidence"]
    failures = {}
    current = _project_receipt(service, s, actor, pid, rid, reasons=failures)
    reasons = list(failures.get(rid, []))
    if (original.gap_id != identity or original.question != item["question"]
            or original.missing_evidence != item["missing"]
            or record["input_scope"].get("analysis_set_id") != aid):
        reasons.append("scope_changed")
    if (not sources or _selected_quotes(record) is None
            or _question_fingerprint(original, supporting) != record["question"]
            or supporting != record["supporting"]
            or receipt.get("input_fingerprint") != _input_fingerprint(
                record["question"], sources, receipt["evaluator_version"], receipt.get("model_config_fingerprint"))):
        reasons.append("binding_unproven")
    effective = _diagnostic_sources(service, s, actor, pid, sources, reasons)
    spans = {}
    for source in effective:
        if source.get("source_scope", {}).get("analysis_set_id") == aid and source.get("scope_relation") == "root":
            pair = source["document_revision_id"], source.get("section_revision_id")
            spans.setdefault(pair, []).append(source.get("quote") or "")
    absent = []
    for i, (member, quote) in enumerate(zip(proof["members"], proof["quotes"], strict=True), 1):
        # A verbatim match in a different chapter, or across split spans, is not coverage.
        if member in unproven or not any(quote in text for text in spans.get(index.revisions.get(member), [])):
            absent.append(i)
    covered = sum(k not in unproven and index.excerpts[pos] in spans.get(index.revisions[k], [])
                  for k, pos in index.inputs.items())
    if absent:
        reasons.append("quotes_missing")
    if unproven or list(index.inputs) != proof["inputs"]:
        reasons.append("graph_inputs_changed")
    if covered != len(index.inputs):
        reasons.append("inputs_incomplete")
    if (receipt["origin"] != "service_model" or receipt["evaluator_version"] != EVALUATOR_VERSION):
        reasons.append("different_evaluator")
    # A complete set of passages is necessary but legacy packs do not attest
    # which target and paths were sent. Never infer equivalence from quote counts.
    if record.get("review_context") != context:
        reasons.append("context_unproven")
    if covered == len(index.inputs):
        expected = [(index.revisions[k], index.excerpts[pos]) for k, pos in index.inputs.items()]
        actual = [((e["document_revision_id"], e.get("section_revision_id")), e.get("quote")) for e in effective]
        if list(dict.fromkeys(expected)) != actual:
            reasons.append("ordered_inputs_changed")
    return VerdictComparison(
        assessment_id=rid, graph_release_id=record["graph_release_id"], order=order,
        answerability=receipt["answerability"], validity=current["validity"],
        comparable=not reasons, reasons=list(dict.fromkeys(reasons)),
        receipt_inputs=len(sources), required_inputs=len(index.inputs), covered_inputs=covered,
        quote_count=len(proof["quotes"]), missing_quotes=absent,
    ), sha(canonical([record["question"], receipt.get("model_config_fingerprint"),
                      [r.get("quote") for r in sources]]))


def context_hash(item, identity, business_scope):
    # A step alone does not identify the page, package, or default scenario.
    # Avoid selection counters and unrelated document IDs in the reuse key.
    title, menu, default_scenario = business_scope
    return sha(canonical(["graph-context-v2", identity, title, menu.model_dump(mode="json"), default_scenario,
                          item["question"], item["missing"], item["target"], item["focus"]]))


def compare_all(graphs, s, actor, pid, aid, selected, prior, key, ref, prepared, *, pairs=None, blocked=None,
                display=None):
    tree, root = selected
    graph = prior["graph_key"]
    marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
    origin = review_origin(marker, graph, key)
    if pairs is None:
        pairs = _receipts(s, pid, graph, key)
        blocked = authority_block(s, tree, root, pid, aid, prior, key, ref, receipts=pairs)
    if display is None:
        index, proof = prepared[3][key], prior["gap_judgments"][key]
        _, _, unproven = _pins(proof, prepared, key)
    else:
        index, proof, unproven = display
    results, groups = [], {}
    context = context_hash(prepared[2][key], prior["gap_ids"][key], prepared[0][key][:3])
    for pair in pairs:
        order = _order(s, tree, pid, aid, prior, key, ref, origin, pair, blocked)
        result, digest = _compare(graphs.links.service, s, actor, pid, aid, prepared[2][key], index,
                                  proof, prior["gap_ids"][key], pair[0], order, context, unproven)
        result.input_group = groups.setdefault(digest, len(groups) + 1)
        results.append(result)
    return results


def exact_confirmations(service, s, actor, pid, comparisons, proof, index):
    """Only strictly identical later confirmations can repeat the same proof.

    Authority must already have proved that the original frontier survives.
    Never discard a partial negative, changed source, or unresolved receipt.
    """
    later = [r for r in comparisons if r.order != "before"]
    if (not later or proof.get("answerability") != "answerable" or not proof.get("members")
            or len(proof["members"]) != len(proof.get("quotes", []))):
        return False
    for result in later:
        if (result.order != "later_receipt" or not result.comparable
                or result.answerability != "answerable" or result.validity != "current"):
            return False
        record = _stored_receipt(service, s, actor, pid, str(result.assessment_id))
        verdict = record["receipt"]
        if (verdict["reason"] != proof["reason"] or [q["quote"] for q in verdict["quotes"]] != proof["quotes"]
                or len(verdict["evidence_refs"]) != len(proof["members"])):
            return False
        for ref, member in zip(verdict["evidence_refs"], proof["members"], strict=True):
            if (ref["document_revision_id"], ref.get("section_revision_id")) != index.revisions[member]:
                return False
    return True


def assess_authority(graphs, s, actor, pid, aid, selected, record, key, ref, prepared, *, comparisons=None):
    """Resolve chronology first, then permit only a verified, identical confirmation."""
    from .business_graph_gap_ai import gap_model_config
    from .knowledge_assessments import model_fingerprint

    tree, root = selected
    pairs = _receipts(s, pid, record["graph_key"], key)
    blocked = authority_block(s, tree, root, pid, aid, record, key, ref, receipts=pairs)
    marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
    origin = review_origin(marker, record["graph_key"], key) or {}
    can_confirm = blocked == "later_receipt" and origin.get("policy") and "observed" in origin
    if comparisons is not None or can_confirm:
        try:
            rows = compare_all(graphs, s, actor, pid, aid, selected, record, key, ref, prepared,
                               pairs=pairs, blocked=blocked)
            if comparisons is not None:
                comparisons.extend(rows)
            service = graphs.links.service
            if (can_confirm and origin["policy"] == model_fingerprint(gap_model_config(service, actor, pid, session=s))
                    and exact_confirmations(service, s, actor, pid, rows,
                                            record["gap_judgments"][key], prepared[3][key])):
                return None
        except DomainError:
            if comparisons is not None:
                raise
    return blocked


def _diagnostic_bindings(graphs, s, actor, pid, aid, record, key, prepared):
    """Compare physical inputs without double-counting a proven historical or current pin."""
    from dataclasses import replace
    from itertools import pairwise

    from .business_graph_contracts import GraphEvidenceInput
    from .graph_review_sources import anchor_key, resolve_review_refs
    from .models import Revision
    from .versioning.graphs import graph_revision

    index, proof = prepared.citation_indexes[key], record["gap_judgments"][key]
    old, pins, unproven = _pins(proof, prepared, key)
    if not old and not pins:
        return index, proof, unproven
    # prepare() always inserts a generated pin directly before its graph key.
    # Never collapse genuine inputs just because they share the same chapter.
    before = proof["inputs"]
    original = set(before)
    previous_pairs = set(pairwise(before))
    current_pairs = set(pairwise(index.inputs))
    candidates = {}
    for name in original & index.inputs.keys():
        alias = anchor_key(key, name)
        if alias not in old and alias not in pins:
            continue
        # The same generated key can denote a different chapter after another move.
        unproven.add(alias)
        if (alias in old) != (alias in original) or (alias in pins) != (alias in index.inputs):
            continue
        if alias in old and (alias, name) not in previous_pairs:
            continue
        if alias in pins and ((alias, name) not in current_pairs or index.inputs[alias] != index.inputs[name]):
            continue
        candidates[alias] = name
    if not candidates:
        return index, proof, unproven
    graph = graph_revision(graphs.links.service, s, pid, record).graph
    refs = {r.key: r for r in graph.evidence}
    analysis, _ = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
    choices, _ = graphs.reading.selections(s, analysis, None)
    needed = [refs[k] for k in candidates.values() if k in refs]
    needed.extend(GraphEvidenceInput.model_validate(old[k]) for k in candidates if k in old)
    aligned = resolve_review_refs(graphs, s, actor, pid, choices, needed)
    proven = {}
    for alias, name in candidates.items():
        current = aligned.get(name)
        prior = aligned.get(alias)
        # An unchanged, authorized pair can remain two separate inputs even
        # when the older graph source cannot be collapsed into the pin.
        if (prior and alias not in refs and old.get(alias) == pins.get(alias)
                and index.revisions.get(alias) == (str(prior.document_revision_id), str(prior.section_revision_id))):
            unproven.discard(alias)
        if not current or alias in refs:
            continue
        pair = str(current.document_revision_id), str(current.section_revision_id)
        if index.revisions.get(name) != pair:
            continue
        if alias in old and (not prior or prior.claim != current.claim
                             or (str(prior.document_revision_id), str(prior.section_revision_id)) != pair):
            continue
        if alias in pins:
            pin = pins[alias]
            section = s.get(Revision, pair[1])
            if (index.revisions.get(alias) != pair or current.claim != pin["claim"]
                    or pair != (pin["document_revision_id"], pin["section_revision_id"])
                    or not section or section.content_sha256 != pin["content_sha256"]):
                continue
        proven[alias] = name
    if not proven:
        return index, proof, unproven
    display = replace(index, inputs={k: i for k, i in index.inputs.items() if k not in proven},
                      selected={ref: proven.get(k, k) for ref, k in index.selected.items()})
    normalized = {**proof, "inputs": [k for k in before if k not in proven],
                  "members": [proven.get(k, k) for k in proof["members"]]}
    return display, normalized, unproven - proven.keys()


def visible_judgment(gap):
    """Only overview can establish visibility of every source of the active judgment."""
    state = gap.assessment_state
    return bool(state and state.origin == "service_model" and state.assessment_id is None)


def active_checks(graphs, s, actor, pid, aid, selection, record, key, ref, prepared, config):
    """Use identical checks for an active question in detail and offline scans."""
    from .graph_gap_rules import rejection
    from .graph_proofs import compact, proof_map
    from .graph_review_citations import ReplyRejected, resolve
    from .knowledge_assessments import model_fingerprint

    if key not in prepared[2]:
        raise DomainError("VKS_INVALID_EVIDENCE", "证据不可用", 422)
    tree, root = selection
    marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
    origin = review_origin(marker, record["graph_key"], key) or {}
    item = prepared.requests_by_key[key]
    index, proof, unproven = _diagnostic_bindings(graphs, s, actor, pid, aid, record, key, prepared)
    reasons, comparisons = [], []
    if key in record.get("gap_invalidations", {}):
        reasons.append("invalidated")
    if origin.get("policy") and origin["policy"] != model_fingerprint(config):
        reasons.append("model_changed")
    if (proof["answerability"] == "answerable" and not proof.get("supplements")
            and compact(proof["members"]) != proof_map(record).get(key)):
        reasons.append("proof_mismatch")
    if unproven or proof["inputs"] != list(index.inputs):
        reasons.append("graph_inputs_changed")
    try:
        if index.members(resolve(item, proof["quotes"])) != proof["members"]:
            reasons.append("quote_binding")
    except ReplyRejected:
        reasons.append("quote_unresolved")
    # Only the original inputs may establish authority. The reduced index is display-only.
    separate = bool(unproven) or index is not prepared.citation_indexes[key]
    blocked = assess_authority(graphs, s, actor, pid, aid, selection, record, key, ref, prepared,
                               comparisons=None if separate else comparisons)
    if separate:
        comparisons = compare_all(graphs, s, actor, pid, aid, selection, record, key, ref, prepared,
                                  display=(index, proof, unproven))
    if blocked:
        reasons.append(blocked)
    if proof["answerability"] == "answerable":
        details = {}
        if issue := rejection(item["question"], proof["quotes"], missing=item["missing"],
                              target={**item["target"], "menu": prepared[0][key][1].label},
                              passages=item["excerpts"], diagnostics=details):
            reasons.append(details.get("coverage_issue", issue))
    return blocked, reasons, comparisons
