"""Protect unchanged judgments at publish time and reuse proven history before dispatch."""

from .graph_proofs import compact, proof_keys, proof_map
from .graph_review_sources import resolve_review_refs, write_equivalence
from .service import DomainError


def prepare_reviews(graphs, s, actor, pid, choices, before, after, prior, proposed, index, equivalent, resolved=()):
    """Preflight the portable graph and the local receipt index as one write."""
    from .assessment_inheritance import carry_receipts, changed_proof_history, history_links, review_pins, with_history

    updates = {}
    lost_pins = set()
    key = before.graph_key
    if links := history_links(graphs.links.service, s, actor, pid, prior, index, before):
        index = with_history(index, prior, links)
    if review_pins(index, prior) and proposed.get("gap_ids"):
        from .graph_gap_materials import composed

        source, target = composed(before, prior), composed(after, proposed)
        keep = carry_receipts(s, source, target, prior, proposed, index, equivalent=equivalent) or {}
        keep.update(changed_proof_history(graphs, s, actor, pid, source, target, prior, proposed, index, equivalent))
        updates[key] = {"revision_id": proposed["revision_id"], "assessment_pins": keep, "citation_pins": {}}
        if before.menu.package_key == after.menu.package_key and before.menu.page_ref == after.menu.page_ref:
            pins = review_pins(index, prior).get("assessment_pins", {})
            old, new = proof_map(prior), proof_map(proposed)
            for gap in pins.keys() - keep.keys():
                if (old.get(gap) == new.get(gap) and gap not in proposed.get("gap_judgments", {})
                        and gap not in prior.get("gap_invalidations", {}) and gap not in proposed.get("gap_invalidations", {})
                        and prior.get("gap_ids", {}).get(gap)
                        and prior["gap_ids"][gap] == proposed["gap_ids"].get(gap)):
                    lost_pins.add(gap)
    guard_regressions(graphs, s, actor, pid, choices, before, after, prior, proposed, resolved, lost_pins)
    return updates


def _same_answer(previous, proposed, equivalent):
    """Only a complete, ordered, authorized rebind may rename a review input."""
    from .business_graph_contracts import GraphEvidenceInput

    if any(previous.get(k) != proposed.get(k) for k in ("answerability", "quotes", "reason", "context_only")):
        return False
    old, new = previous.get("supplements", ()), proposed.get("supplements", ())
    if old == new:
        return all(previous.get(k) == proposed.get(k) for k in ("inputs", "members"))
    if len(old) != len(new):
        return False
    rename = {}
    for left, right in zip(old, new, strict=True):
        try:
            source, target = (GraphEvidenceInput.model_validate(ref) for ref in (left, right))
        except ValueError:
            return False
        if (source.key in rename or source.key not in previous["inputs"]
                or (source.key != target.key and any(
                    ref.key != "supp_" + ref.section_revision_id.hex for ref in (source, target)))
                or not equivalent(source, target)):
            return False
        rename[source.key] = target.key
    inputs = proposed.get("inputs", ())
    return (len(inputs) == len(set(inputs)) and all(
        [rename.get(k, k) for k in previous[field]] == proposed.get(field) for field in ("inputs", "members")
    ))


def guard_regressions(graphs, s, actor, pid, choices, before, after, prior, proposed, resolved, lost_pins):
    """Never commit an unexplained loss. A changed business assertion still invalidates proof."""
    from .business_graph_generation import review_contexts
    from .graph_gap_context import inheritance_view
    from .graph_gap_materials import composed

    before, after = composed(before, prior), composed(after, proposed)
    old, new = proof_map(prior), proof_map(proposed)
    judgments = prior.get("gap_judgments", {})
    active = proposed.get("gap_judgments", {})
    # An existing key alone does not preserve the members of a proof or its
    # question. An explicit replacement is checked separately by the writer.
    lost = {k for k, proof in old.items() if not set(proof_keys(proof)) <= set(proof_keys(new.get(k)))}
    # Two quotes can share a single proof key. Keeping the key and an
    # answerable flag must not conceal a dropped quote or a reordered binding.
    equivalent = write_equivalence(graphs, s, actor, pid, choices)
    lost.update(k for k, d in judgments.items() if k not in resolved and d["answerability"] == "answerable"
                and not _same_answer(d, active.get(k, {}), equivalent))
    prior_ids = prior.get("gap_ids", {})
    lost.update(k for k in old.keys() | judgments.keys() if prior_ids.get(k)
                and prior_ids[k] != proposed.get("gap_ids", {}).get(k))
    lost.difference_update(resolved)
    if not lost and not lost_pins:
        return
    scopes = review_contexts(before)
    comparison = inheritance_view(before, after)
    projected = review_contexts(comparison)
    actual = projected if comparison is after else review_contexts(after)
    lost.update(k for k in lost_pins if scopes.get(k) == actual.get(k))
    left, right = ({e.key: e for e in graph.evidence} for graph in (before, after))
    for key in sorted(lost):
        if key not in scopes or scopes[key] != projected.get(key):
            continue
        decision = judgments.get(key, {})
        pins = {r["key"]: r for r in decision.get("supplements", ())}
        inputs = set(decision.get("inputs", ())) | set(scopes[key][1]) | set(proof_keys(old.get(key)))
        required = inputs - pins.keys()
        if not inputs or not required <= left.keys() & right.keys():
            continue
        # Independently project through the read path. Repeating the publish
        # predicate would miss a regression in that predicate itself.
        projected_refs = resolve_review_refs(graphs, s, actor, pid, choices, [left[k] for k in required])
        if all(k in projected_refs and left[k].claim == right[k].claim
               and projected_refs[k].document_revision_id == right[k].document_revision_id
               and projected_refs[k].section_revision_id == right[k].section_revision_id for k in required):
            raise DomainError("VKS_STATE_CONFLICT", "写入会使依据未变的核实结果回退，已取消整批写入", 409,
                              {"reason": "verification_regression", "graph_key": before.graph_key, "gap_key": key})


def recoverable(record, key):
    events = record.get("review_history", {}).get(key)
    return (record.get("previous_graph_ref") and record.get("gap_ids", {}).get(key) and events
            and events[-1]["event"]["change"] == "proof_changed"
            and events[-1]["event"]["answerability"] == "answerable"
            and record.get("gap_reviews", {}).get(key) == "proof_changed"
            and record.get("gap_statuses", {}).get(key, "待验证") == "待验证"
            and key not in record.get("gap_invalidations", {})
            and key not in record.get("gap_judgments", {}) and key not in proof_map(record))


def historical_decision(graphs, s, actor, pid, form, prepared, key, *, diagnostics=None, comparisons=None,
                        diagnosis=None):
    """Follow only the uninterrupted archived decision. Never search past a newer verdict."""
    from .business_graph_generation import retained_gap_proofs, review_contexts
    from .graph_review_citations import ReplyRejected, bound_quotes
    from .graph_review_history import HISTORY_LIMIT
    from .graph_review_validation import validate_answer
    from .versioning.graphs import graph_revision

    def skip(reason):
        if diagnostics is not None:
            diagnostics[reason] += 1

    _, record, requests, citations, supplements, _ = prepared
    extended = key in supplements
    if extended:
        skip("supplement")
        # A new child chapter can explain why a historical receipt was
        # incomplete. Inspect it only for read-only comparisons. No model
        # operation, preview or writer may reuse the old judgment.
        if comparisons is None:
            return None
    if not recoverable(record, key):
        return skip("history")
    identity = record.get("gap_ids", {}).get(key)
    event = record["review_history"][key][-1]
    index = citations[key]
    if list(record.get("gap_ids", {}).values()).count(identity) != 1:
        return skip("ambiguous_identity")
    extra = {p["key"] for p in supplements.get(key, ())}
    original = [name for name in index.inputs if name not in extra]
    if (not identity or not original or event["inputs"] != original or not extra <= index.inputs.keys()):
        return skip("inputs_changed")
    aid = str(form.analysis_set_id)
    selected = graphs._selected_graphs(s, actor, pid, None, aid)
    if not selected:
        raise DomainError("VKS_VERSION_CONFLICT", "工作区图谱已变化，请重新读取", 412)
    tree, root = selected
    from .assessment_inheritance import review_index, review_pins
    from .graph_review_comparison import assess_authority, recovery_diagnosis

    if key in review_pins(review_index(tree, pid, root), record).get("assessment_pins", {}):
        return skip("pinned_receipt")
    analysis, _ = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
    choices, _ = graphs.reading.selections(s, analysis, None)
    equivalent = write_equivalence(graphs, s, actor, pid, choices)
    service = graphs.links.service
    from .graph_gap_materials import composed

    current = composed(graph_revision(service, s, pid, record).graph, record)
    scope = review_contexts(current).get(key)
    refs = {r.key: r for r in current.evidence}
    if not scope or not set(original) <= refs.keys() or extra & refs.keys():
        return skip("missing_input")
    chain = [current]
    for _ in range(HISTORY_LIMIT):
        prior = tree.record(record["previous_graph_ref"])
        if (prior.get("project_id") != pid or prior.get("graph_key") != form.graph_key
                or prior.get("gap_ids", {}).get(key) != identity or key in prior.get("gap_invalidations", {})
                or list(prior["gap_ids"].values()).count(identity) != 1):
            return skip("identity_changed")
        graph = composed(graph_revision(service, s, pid, prior).graph, prior)
        if (graph.menu != current.menu or graph.title != current.title
                or graph.default_scenario_key != current.default_scenario_key or review_contexts(graph).get(key) != scope):
            return skip("scope_changed")
        sources = {r.key: r for r in graph.evidence}
        if any(k not in sources or not equivalent(sources[k], refs[k]) for k in original):
            return skip("source_changed")
        chain.append(graph)
        decision = prior.get("gap_judgments", {}).get(key)
        if decision:
            break
        if not recoverable(prior, key) or prior["review_history"][key][-1] != event:
            return skip("broken_chain")
        record = prior
    else:
        return skip("history_limit")
    proof = proof_map(prior).get(key)
    held = [name for name, n in citations[key].inputs.items()
            if f"C{n + 1}" in requests[key].get("context_only", ())]
    if decision.get("context_only", []) != held:
        return skip("source_changed")
    if (decision["answerability"] != "answerable" or decision.get("supplements")
            or decision["inputs"] != event["inputs"] or not decision.get("members")
            or compact(decision["members"]) != proof or not decision.get("quotes")
            or len(decision["quotes"]) != len(decision["members"]) or not set(decision["members"]) <= set(original)):
        return skip("proof_mismatch")
    source_ref = record["previous_graph_ref"]
    blocked = assess_authority(graphs, s, actor, pid, aid, selected, prior, key, source_ref, prepared,
                               comparisons=comparisons)
    from .business_graph_gap_ai import gap_model_config
    from .graph_review_authority import review_origin
    from .knowledge_assessments import model_fingerprint
    from .versioning.graphs import GRAPH_WORKSPACE

    marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
    origin = review_origin(marker, form.graph_key, key) or {}
    if blocked:
        skip(blocked)
    policy_changed = origin.get("policy") and origin["policy"] != model_fingerprint(
        gap_model_config(service, actor, pid, session=s))
    if policy_changed:
        skip("model_changed")
        if comparisons is None:
            return None
    if any(key not in retained_gap_proofs(g, current, {key: proof}, session=s, equivalent=equivalent)
           for g in chain[1:]):
        return skip("proof_changed")
    item = requests[key]
    details = {}
    try:
        resolved = bound_quotes(item, index, decision)
    except ReplyRejected as exc:
        skip("quote_binding" if exc.details["citation_issue"] == "quote_binding" else "quote_unresolved")
    else:
        details["located_quotes"] = len(resolved)
        issue = validate_answer(item, decision["quotes"], current.menu.label, resolved, diagnostics=details)
        if not (issue or blocked or extended or policy_changed):
            return dict(decision)
        if comparisons is not None:
            skip("original_quotes_located")
        if issue:
            if details.get("coverage_issue"):
                skip("missing_" + details["coverage_issue"])
            skip("conflict" if issue == "conflict" else "coverage")
    if diagnosis is not None and diagnostics is not None:
        diagnosis["recovery_diagnosis"] = recovery_diagnosis(diagnostics, decision, index, details)
    return None
