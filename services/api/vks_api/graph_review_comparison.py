"""Compare authorized receipt inputs with the actual, bound graph proof."""

from collections import Counter

from .assessment_diagnostics import _selected_quotes
from .business_graph_contracts import ChapterCoverage, RecoveryDiagnosis, VerdictComparison
from .graph_review_authority import _receipts, authority_block, review_origin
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


def _order(origin, pair, blocked, legacy_orders):
    if origin is None:
        return legacy_orders.get(pair[0], "order_unproven")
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


def _current_child(s, pin, index):
    """Check the prepared chapter independently of its absence from the old proof."""
    from uuid import UUID

    from .business_graph_supplements import GraphSupplements
    from .models import Revision

    name = pin["key"]
    pair = index.revisions.get(name)
    if not pair or pair != (pin["document_revision_id"], pin["section_revision_id"]):
        return False
    pos = index.inputs.get(name)
    if pos is None or index.chapters.get(pair[1]) != pos or name != "supp_" + UUID(pair[1]).hex:
        return False
    chapter = s.get(Revision, pair[1])
    if not chapter or chapter.content_sha256 != pin["content_sha256"]:
        return False
    # A direct citation may already have registered the complete original chapter.
    excerpt = GraphSupplements._model_excerpt(chapter)
    return bool(excerpt) and index.excerpts[pos] in (excerpt, chapter.content)


def _pins(s, proof, prepared, key):
    old = {p["key"]: p for p in proof.get("supplements", ())}
    pins = {p["key"]: p for p in prepared.supplements.get(key, ())}
    unproven = {k for k in old.keys() | pins.keys() if old.get(k) != pins.get(k)}
    # Only count newly bound chapters for physical coverage. The added key
    # still fails the ordered input comparison and can never confirm the old proof.
    for name in pins.keys() - old.keys() - set(proof["inputs"]) - set(proof["members"]):
        if name.startswith("supp_") and _current_child(s, pins[name], prepared.citation_indexes[key]):
            unproven.discard(name)
    return old, pins, unproven


def _retrieval_limits(service, s, actor, pid, aid, record):
    """Explain missing inputs only from the exact authorized maintenance checkpoint."""
    from .knowledge_evidence import _pack_payload
    from .knowledge_maintenance_models import KnowledgeMaintenanceRun

    receipt = record["receipt"]
    if (receipt["origin"] != "service_model" or receipt.get("actor_id") != actor.id
            or not receipt.get("run_id")):
        return []
    run = s.get(KnowledgeMaintenanceRun, receipt["run_id"])
    if not run or (run.project_id, run.owner_id, run.analysis_set_id) != (pid, actor.id, aid):
        return []
    matches = [step.get("pack_id") for step in run.checkpoint_json.get("steps", ())
               if step.get("assessment_id") == receipt["assessment_id"] and step.get("action") == "reevaluate"
               and step.get("state") == "completed"]
    if len(matches) != 1 or not matches[0]:
        return []
    try:
        pack = _pack_payload(service, s, actor, pid, matches[0])
    except DomainError as exc:
        # An inaccessible auxiliary record cannot describe historical limits.
        if exc.status not in (403, 404):
            raise
        return []
    items = pack.get("items", [])
    if (pack.get("pack_id") != matches[0] or pack.get("scope") != record["input_scope"]
            or pack.get("truncated") is not True or [i.get("source") for i in items] != record["used_evidence"]
            or any(i.get("quote") != i["source"].get("quote") for i in items)):
        return []
    # Never pass through arbitrary text from an archived pack.
    limits = ("result_limit", "response_budget", "scan_budget", "index_unavailable")
    return ["retrieval_truncated", *(k for k in limits if k in pack.get("stop_reasons", ()))]


def _same_verdict(verdict, proof, index):
    if (verdict["answerability"] != proof["answerability"] or verdict["reason"] != proof["reason"]
            or [q["quote"] for q in verdict["quotes"]] != proof["quotes"]
            or len(verdict["evidence_refs"]) != len(proof["members"])):
        return False
    return all((ref["document_revision_id"], ref.get("section_revision_id")) == index.revisions.get(member)
               for ref, member in zip(verdict["evidence_refs"], proof["members"], strict=True))


def _coverage(index, proof, spans, unproven, *, incomplete):
    """Separate physical chapters from graph bindings and individual quotations."""
    chapters = {}
    covered = 0
    for key, pos in index.inputs.items():
        pair = index.revisions[key]
        if key in unproven:
            chapters.setdefault(pair, "unproven")
            continue
        fragments = spans.get(pair, ())
        chapter = index.excerpts[pos]
        if chapter in fragments:
            chapters[pair] = "full"
            covered += 1
        elif any(text and text in chapter for text in fragments):
            chapters[pair] = "partial"
        else:
            chapters[pair] = "unproven" if incomplete or fragments else "absent"
    checks = []
    for member, quote in zip(proof["members"], proof["quotes"], strict=True):
        pair = index.revisions.get(member)
        fragments = spans.get(pair, ())
        # Never concatenate spans, or accept a quotation from a different chapter.
        if member in unproven or pair is None:
            checks.append("unproven")
        elif any(quote in text for text in fragments):
            checks.append("located")
        elif incomplete:
            checks.append("unproven")
        else:
            checks.append("missing_span" if fragments else "absent_chapter")
    return covered, ChapterCoverage(**Counter(chapters.values())), checks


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
    covered, chapters, checks = _coverage(index, proof, spans, unproven, incomplete="sources_unproven" in reasons)
    absent = [i for i, check in enumerate(checks, 1) if check != "located"]
    if absent:
        reasons.append("quotes_missing")
    if unproven or list(index.inputs) != proof["inputs"]:
        reasons.append("graph_inputs_changed")
    if covered != len(index.inputs):
        reasons.append("inputs_incomplete")
        if chapters.partial:
            reasons.append("partial_chapter")
        reasons.extend(_retrieval_limits(service, s, actor, pid, aid, record))
    if (receipt["origin"] != "service_model" or receipt["evaluator_version"] != EVALUATOR_VERSION):
        reasons.append("different_evaluator")
    # A complete set of passages is necessary but legacy packs do not attest
    # which target and paths were sent. Never infer equivalence from quote counts.
    if not record.get("review_context"):
        reasons.append("context_unproven")
    elif record["review_context"] != context:
        reasons.append("context_changed")
    if covered == len(index.inputs):
        expected = list(dict.fromkeys((index.revisions[k], index.excerpts[pos]) for k, pos in index.inputs.items()))
        actual = [((e["document_revision_id"], e.get("section_revision_id")), e.get("quote")) for e in effective]
        if expected != actual:
            reasons.append("ordered_inputs_changed")
            if len(actual) > len(expected):
                reasons.append("additional_inputs")
            if list(dict.fromkeys(row for row in actual if row in expected)) != expected:
                reasons.append("inputs_reordered")
    # A different conclusion is meaningful only for comparable inputs. A
    # partial or unrelated negative cannot demonstrate a contradiction.
    comparable = not reasons
    if comparable and not _same_verdict(receipt, proof, index):
        reasons.append("verdict_differs")
    return VerdictComparison(
        assessment_id=rid, graph_release_id=record["graph_release_id"], order=order,
        answerability=receipt["answerability"], validity=current["validity"],
        comparable=comparable, reasons=list(dict.fromkeys(reasons)),
        receipt_inputs=len(sources), required_inputs=len(index.inputs), covered_inputs=covered,
        quote_count=len(proof["quotes"]), missing_quotes=absent, chapter_coverage=chapters, quote_checks=checks,
    ), sha(canonical([record["question"], receipt.get("model_config_fingerprint"),
                      [r.get("quote") for r in sources]]))


def context_hash(item, identity, business_scope):
    from .graph_review_candidates import scope_instruction

    # A step alone does not identify the page, package, or default scenario.
    # Avoid selection counters and unrelated document IDs in the reuse key.
    title, menu, default_scenario = business_scope
    values = ["graph-context-v2", identity, title, menu.model_dump(mode="json"), default_scenario,
              item["question"], item["missing"], item["target"], item["focus"]]
    if item.get("context_only"):
        values.append({"context_only": item["context_only"]})
    # Prompt changes that alter the business scope must fence old receipts
    # without changing the policy fingerprint of unrelated questions.
    if scope := scope_instruction(item):
        values.append({"scope_instruction": sha(scope)})
    return sha(canonical(values))


def compare_all(graphs, s, actor, pid, aid, selected, prior, key, ref, prepared, *, pairs=None, blocked=None,
                display=None, legacy_orders=None):
    tree, root = selected
    graph = prior["graph_key"]
    marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
    origin = review_origin(marker, graph, key)
    if pairs is None:
        pairs = _receipts(s, pid, graph, key)
        legacy_orders = {}
        blocked = authority_block(s, tree, root, pid, aid, prior, key, ref, receipts=pairs,
                                  legacy_orders=legacy_orders)
    if display is None:
        index, proof = prepared[3][key], prior["gap_judgments"][key]
        _, _, unproven = _pins(s, proof, prepared, key)
    else:
        index, proof, unproven = display
    results, groups = [], {}
    context = context_hash(prepared[2][key], prior["gap_ids"][key], prepared[0][key][:3])
    for pair in pairs:
        order = _order(origin, pair, blocked, legacy_orders or {})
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
        if not _same_verdict(record["receipt"], proof, index):
            return False
    return True


def assess_authority(graphs, s, actor, pid, aid, selected, record, key, ref, prepared, *, comparisons=None):
    """Resolve chronology first, then permit only a verified, identical confirmation."""
    from .business_graph_gap_ai import gap_model_config
    from .knowledge_assessments import model_fingerprint

    tree, root = selected
    pairs = _receipts(s, pid, record["graph_key"], key)
    legacy_orders = {} if comparisons is not None else None
    blocked = authority_block(s, tree, root, pid, aid, record, key, ref, receipts=pairs, legacy_orders=legacy_orders)
    marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
    origin = review_origin(marker, record["graph_key"], key) or {}
    can_confirm = blocked == "later_receipt" and origin.get("policy") and "observed" in origin
    if comparisons is not None or can_confirm:
        try:
            rows = compare_all(graphs, s, actor, pid, aid, selected, record, key, ref, prepared,
                               pairs=pairs, blocked=blocked, legacy_orders=legacy_orders)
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
    old, pins, unproven = _pins(s, proof, prepared, key)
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
    from .graph_gap_materials import composed

    graph = composed(graph_revision(graphs.links.service, s, pid, record).graph, record)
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


def recovery_diagnosis(reasons, proof, index, details):
    """Keep receipt chronology separate from failures that exist even with no receipts."""
    chronology = {"later_receipt", "order_unproven"}
    independent = [r for r in reasons if r not in chronology and r != "original_quotes_located"]
    if "coverage" in independent and details.get("coverage_issue"):
        independent.remove("coverage")
    order = next((r for r in reasons if r in chronology), None)
    return RecoveryDiagnosis(
        primary_blocker=independent[0] if independent else order,
        independent_blockers=independent,
        original_inputs=len(proof["inputs"]), current_inputs=len(index.inputs),
        original_quotes=len(proof["quotes"]), located_quotes=details.get("located_quotes"),
        missing_scope_requirements=details.get("missing_scope_requirements", []),
    )


def visible_judgment(gap):
    """Only overview can establish visibility of every source of the active judgment."""
    state = gap.assessment_state
    return bool(state and state.origin == "service_model" and state.assessment_id is None)


def active_checks(graphs, s, actor, pid, aid, selection, record, key, ref, prepared, config, *, diagnosis=None):
    """Use identical checks for an active question in detail and offline scans."""
    from .graph_proofs import compact, proof_map
    from .graph_review_citations import ReplyRejected, bound_quotes
    from .graph_review_validation import validate_answer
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
    details = {}
    located = None
    try:
        resolved = bound_quotes(item, index, proof)
        if not unproven.intersection(proof["members"]) and "proof_mismatch" not in reasons:
            located = resolved
            details["located_quotes"] = len(resolved)
    except ReplyRejected as exc:
        reasons.append("quote_binding" if exc.details["citation_issue"] == "quote_binding" else "quote_unresolved")
    # Only the original inputs may establish authority. The reduced index is display-only.
    separate = bool(unproven) or index is not prepared.citation_indexes[key]
    blocked = assess_authority(graphs, s, actor, pid, aid, selection, record, key, ref, prepared,
                               comparisons=None if separate else comparisons)
    if separate:
        comparisons = compare_all(graphs, s, actor, pid, aid, selection, record, key, ref, prepared,
                                  display=(index, proof, unproven))
    if blocked:
        reasons.append(blocked)
    if proof["answerability"] == "answerable" and (issue := validate_answer(
        item, proof["quotes"], prepared[0][key][1].label, located, diagnostics=details,
    )):
        reasons.append(details.get("coverage_issue", issue))
    if reasons and located is not None:
        reasons.append("original_quotes_located")
    if diagnosis is not None and reasons:
        diagnosis["recovery_diagnosis"] = recovery_diagnosis(reasons, proof, index, details)
    return blocked, reasons, comparisons
