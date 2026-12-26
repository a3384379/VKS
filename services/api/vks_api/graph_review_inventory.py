"""Read-only inventory of visible workspace questions, independent of restoration eligibility."""

from itertools import batched

from .business_graph_overview import gap_overview
from .graph_gap_review import GapReview, prepare
from .graph_proofs import proof_map
from .graph_review_candidates import candidate_summary
from .service import DomainError


def inventory(graphs, s, actor, pid, aid, selection, counts):
    """Use one selection and one visibility-filtered projection for all questions in this project."""
    from .graph_review_dispatch import mark_review_holds
    from .reading import review_policy_scope

    tree, root = selection
    details = {}
    with review_policy_scope(s):
        view = gap_overview(graphs, actor, pid, None, aid, session=s, include_checklist=False,
                            coverage_sink=details)
    mark_review_holds(s, pid, view)
    result = []
    for module in view.modules:
        graph = module.graph_key
        if not module.gaps or not (ref := tree.find(pid, root, "graphs", graph)):
            continue
        record = tree.record(ref)
        proofs = proof_map(record)
        rows = {}
        for gap in module.gaps:
            decision = record.get("gap_judgments", {}).get(gap.key)
            state = gap.assessment_state
            row = {"project_id": pid, "graph_key": graph, "gap_id": gap.gap_id, "status": gap.status,
                   "checks": list(gap.recovery_checks), "candidates": []}
            if gap.review_hold:
                row["review_hold"] = gap.review_hold
                counts["held_questions"] += 1
                if gap.status != "已核实":
                    counts["held_open_questions"] += 1
            if state is not None:
                row["validity"] = state.validity
                if state.assessment_id:
                    row["assessment_id"] = str(state.assessment_id)
            if gap.status != "未补资料" and (gap.key in proofs or decision and state and state.origin == "service_model"):
                row["proof_origin"] = "judgment" if decision else "legacy"
            if gap.recovery_checks:
                row.update(details.get((graph, gap.key), {}))
                counts["coverage_disputed"] += 1
            counts["coverage_checked"] += 1
            rows[gap.key] = row
            result.append(row)

        def check(group, graph=graph, rows=rows):
            form = GapReview(analysis_set_id=aid, graph_key=graph, gap_ids=[g.gap_id for g in group])
            try:
                # No model configuration, execution or usage reservation is required.
                prepared = prepare(graphs, s, actor, pid, form, {"allow_source": False}, view=view)
            except DomainError as error:
                if error.status not in (403, 404, 409, 412, 422) or error.code in {
                    "VKS_INTEGRITY_ERROR", "VKS_OBJECT_CORRUPT", "VKS_STORAGE_ERROR",
                }:
                    raise
                if len(group) > 1:
                    mid = len(group) // 2
                    check(group[:mid])
                    check(group[mid:])
                    return
                row = rows[group[0].key]
                row["candidate_blocker"] = error.code
                if source_issue := error.details.get("source_issue"):
                    row["source_issue"] = source_issue
                counts["candidate_blocked"] += 1
                return
            for gap in group:
                key = gap.key
                if key not in prepared.requests_by_key:
                    if len(group) > 1:
                        check([gap])
                    else:
                        rows[key]["candidate_blocker"] = "unavailable"
                        counts["candidate_blocked"] += 1
                    continue
                hints = candidate_summary(prepared.requests_by_key[key], prepared.citation_indexes[key])
                rows[key]["candidates"] = hints
                counts["candidate_passages"] += len(hints)
                counts["questions_with_candidates"] += bool(hints)

        for group in batched((g for g in module.gaps if g.status != "已核实"), 120):
            check(group)
    return result
