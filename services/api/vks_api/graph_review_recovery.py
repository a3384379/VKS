"""Protect unchanged judgments at publish time and reuse proven history before dispatch."""

from .graph_proofs import compact, proof_keys, proof_map
from .graph_review_sources import resolve_review_refs, write_equivalence
from .service import DomainError


def prepare_reviews(graphs, s, actor, pid, choices, before, after, prior, proposed, index, equivalent, resolved=()):
    """Preflight the portable graph and the local receipt index as one write."""
    from .assessment_inheritance import carry_receipts, review_pins

    updates = {}
    lost_pins = set()
    key = before.graph_key
    if key in index and proposed.get("gap_ids"):
        keep = carry_receipts(s, before, after, prior, proposed, index, equivalent=equivalent) or {}
        updates[key] = {"revision_id": proposed["revision_id"], "assessment_pins": keep, "citation_pins": {}}
        if before.menu.package_key == after.menu.package_key and before.menu.page_ref == after.menu.page_ref:
            pins = review_pins(index, prior).get("assessment_pins", {})
            old, new = proof_map(prior), proof_map(proposed)
            for gap in pins.keys() - keep.keys():
                if (old.get(gap) == new.get(gap) and gap not in proposed.get("gap_judgments", {})
                        and prior.get("gap_ids", {}).get(gap)
                        and prior["gap_ids"][gap] == proposed["gap_ids"].get(gap)):
                    lost_pins.add(gap)
    guard_regressions(graphs, s, actor, pid, choices, before, after, prior, proposed, resolved, lost_pins)
    return updates


def guard_regressions(graphs, s, actor, pid, choices, before, after, prior, proposed, resolved, lost_pins):
    """Never commit an unexplained loss. A changed business assertion still invalidates proof."""
    from .business_graph_generation import review_contexts
    from .graph_gap_context import inheritance_view

    old, new = proof_map(prior), proof_map(proposed)
    judgments = prior.get("gap_judgments", {})
    active = proposed.get("gap_judgments", {})
    lost = set(old) - new.keys()
    lost.update(k for k, d in judgments.items() if d["answerability"] == "answerable" and k not in active)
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
        if not required or pins.keys() & right.keys() or not required <= left.keys() & right.keys():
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
    return (record.get("previous_graph_ref") and events
            and events[-1]["event"]["change"] == "proof_changed"
            and events[-1]["event"]["answerability"] == "answerable"
            and record.get("gap_reviews", {}).get(key) == "proof_changed"
            and key not in record.get("gap_invalidations", {})
            and key not in record.get("gap_judgments", {}) and key not in proof_map(record))


def historical_decision(graphs, s, actor, pid, form, prepared, key):
    """Follow only the uninterrupted archived decision. Never search past a newer verdict."""
    from .business_graph_generation import retained_gap_proofs, review_contexts
    from .graph_gap_rules import rejection
    from .graph_review_citations import ReplyRejected, resolve
    from .graph_review_history import HISTORY_LIMIT
    from .versioning.graphs import graph_revision

    _, record, requests, citations, supplements, _ = prepared
    if key in supplements or not recoverable(record, key):
        return
    identity = record.get("gap_ids", {}).get(key)
    event = record["review_history"][key][-1]
    index = citations[key]
    if not identity or event["inputs"] != list(index.inputs):
        return
    aid = str(form.analysis_set_id)
    selected = graphs._selected_graphs(s, actor, pid, None, aid)
    if not selected:
        raise DomainError("VKS_VERSION_CONFLICT", "工作区图谱已变化，请重新读取", 412)
    tree, _ = selected
    analysis, _ = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
    choices, _ = graphs.reading.selections(s, analysis, None)
    equivalent = write_equivalence(graphs, s, actor, pid, choices)
    service = graphs.links.service
    current = graph_revision(service, s, pid, record).graph
    scope = review_contexts(current).get(key)
    refs = {r.key: r for r in current.evidence}
    if not scope or not set(index.inputs) <= refs.keys():
        return
    chain = [current]
    for _ in range(HISTORY_LIMIT):
        prior = tree.record(record["previous_graph_ref"])
        if (prior.get("project_id") != pid or prior.get("graph_key") != form.graph_key
                or prior.get("gap_ids", {}).get(key) != identity or key in prior.get("gap_invalidations", {})):
            return
        graph = graph_revision(service, s, pid, prior).graph
        if (graph.menu != current.menu or graph.title != current.title
                or graph.default_scenario_key != current.default_scenario_key or review_contexts(graph).get(key) != scope):
            return
        sources = {r.key: r for r in graph.evidence}
        if any(k not in sources or not equivalent(sources[k], refs[k]) for k in index.inputs):
            return
        chain.append(graph)
        decision = prior.get("gap_judgments", {}).get(key)
        if decision:
            break
        if not recoverable(prior, key) or prior["review_history"][key][-1] != event:
            return
        record = prior
    else:
        return
    proof = proof_map(prior).get(key)
    if (decision["answerability"] != "answerable" or decision.get("supplements")
            or decision["inputs"] != event["inputs"] or not decision.get("members")
            or compact(decision["members"]) != proof or not decision.get("quotes")):
        return
    if any(key not in retained_gap_proofs(g, current, {key: proof}, session=s, equivalent=equivalent)
           for g in chain[1:]):
        return
    item = requests[key]
    try:
        if index.members(resolve(item, decision["quotes"])) != decision["members"]:
            return
    except ReplyRejected:
        return
    if rejection(item["question"], decision["quotes"], target={**item["target"], "menu": current.menu.label},
                 passages=index.excerpts):
        return
    return dict(decision)
