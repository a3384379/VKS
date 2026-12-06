"""Score frozen Graph Evolution acceptance records without writing to Studio."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
from math import sqrt
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field
from vks_api.business_graph_contracts import GraphDigest, GraphKey, GraphRecord
from vks_api.graph_evolution_contracts import Passage
from vks_api.graph_evolution_scan_contracts import GraphDiscovery, GraphDiscoverySource, GraphRunView

from packages.private_files import write_private_file

COVERAGE_GROUPS = {
    "ordinary_document", "same_named_action", "cross_module_object", "conflicting_rule",
    "missing_material", "observed_business_issue",
}
REVIEW_CHECKS = {"source_permissions", "stable_node_keys", "atomic_rollback"}
CONFIRMED_ISSUE_STATES = {"confirmed", "remediating", "closed"}
IssueState = Literal["none", "candidate", "confirmed", "remediating", "closed"]


class Scope(GraphRecord):
    project_id: UUID
    analysis_set_id: UUID
    target_release_id: UUID
    manifest_sha256: GraphDigest
    graph_versions: dict[GraphKey, GraphDigest]


class Target(GraphRecord):
    graph_key: GraphKey
    scenario_key: GraphKey
    step_key: GraphKey


class Annotation(GraphRecord):
    passage: Passage
    object: str = Field(min_length=1)
    applicable_condition: str = Field(min_length=1)
    expected_change: str = Field(min_length=1)
    expected_issue: Literal["none", "missing_material", "observed_business_issue"]
    targets: list[Target]
    unique_target: bool
    expects_discovery: bool = True


class Resolution(GraphRecord):
    reason: str = Field(min_length=1)
    annotation: Annotation


class GoldCase(GraphRecord):
    id: str = Field(min_length=1)
    coverage: Literal["ordinary_document", "same_named_action", "cross_module_object",
                      "conflicting_rule", "missing_material", "observed_business_issue"]
    reviews: dict[str, Annotation]
    resolution: Resolution | None = None


class Gold(GraphRecord):
    scope: Scope
    material_kind: Literal["synthetic", "business"]
    frozen_at: datetime
    reviewers: tuple[str, str]
    cases: list[GoldCase]


class Check(GraphRecord):
    status: Literal["pass", "fail", "not_applicable"]
    evidence: str = Field(min_length=1)


class Observation(GraphRecord):
    case_id: str
    checks: dict[str, Check] = Field(default_factory=dict)
    issue_history: list[IssueState] | None = None
    stop_reason: str | None = None


class Measurement(GraphRecord):
    scope: Scope
    run: GraphRunView
    discoveries: list[GraphDiscovery]
    sources: list[GraphDiscoverySource]
    observations: list[Observation]


def keyed(rows, key):
    values = {key(row): row for row in rows}
    if len(values) != len(rows):
        raise ValueError("Duplicate case or observation identity")
    return values


def passage_span(passage):
    return passage.document_revision_id, passage.section_revision_id, passage.start, passage.end


def target_id(target):
    return target.graph_key, target.scenario_key, target.step_key


def annotation_for(case, reviewers, graph_versions):
    if set(case.reviews) != set(reviewers):
        raise ValueError(f"{case.id}: two independent review records are required")
    left, right = (case.reviews[name] for name in reviewers)
    if left != right and (not case.resolution or not case.resolution.reason.strip()):
        raise ValueError(f"{case.id}: record the resolution and its reason")
    chosen = case.resolution.annotation if case.resolution else left
    targets = {target_id(target) for target in chosen.targets}
    if len(targets) != len(chosen.targets) or any(key not in graph_versions for key, *_ in targets):
        raise ValueError(f"{case.id}: targets must be unique and belong to the frozen graphs")
    if not chosen.expects_discovery and targets:
        raise ValueError(f"{case.id}: a case with no expected discovery cannot have ranked targets")
    if chosen.unique_target and len(targets) != 1:
        raise ValueError(f"{case.id}: a unique target requires exactly one graph, scene and step")
    if chosen.passage.end - chosen.passage.start != len(chosen.passage.quote):
        raise ValueError(f"{case.id}: expected quote and exact range disagree")
    return chosen, targets


def metric(hits, total, threshold):
    ratio = hits / total if total else None
    interval = None
    if total:
        z = 1.959963984540054
        denominator = 1 + z * z / total
        center = (ratio + z * z / (2 * total)) / denominator
        margin = z * sqrt((ratio * (1 - ratio) + z * z / (4 * total)) / total) / denominator
        interval = [max(0.0, center - margin), min(1.0, center + margin)]
    return {
        "correct": hits, "errors": total - hits, "denominator": total,
        "rate": ratio, "confidence_interval_95_wilson": interval, "threshold": threshold,
        "status": "unmeasured" if ratio is None else "pass" if ratio >= threshold else "fail",
    }


def exact_text(passage, source):
    if source is None:
        return None
    start, end = passage.start - source.offset, passage.end - source.offset
    return (source.passage == passage and 0 <= start < end <= len(source.text)
            and source.text[start:end] == passage.quote)


def evaluate(gold, measured):
    if gold.scope != measured.scope:
        raise ValueError("Gold and measurement must use the same frozen project, materials and graph versions")
    run = measured.run
    if (run.analysis_set_id, run.target_release_id) != (gold.scope.analysis_set_id, gold.scope.target_release_id):
        raise ValueError("The run must identify the frozen saved material and analysis scope")
    started = datetime.fromisoformat(run.created_at)
    if gold.frozen_at.utcoffset() is None or started.utcoffset() is None or gold.frozen_at > started:
        raise ValueError("Freeze the Gold before starting the measured run and record explicit timezones")
    names = [name.strip() for name in gold.reviewers]
    if len(set(names)) != 2 or not all(names):
        raise ValueError("Record two distinct reviewers")
    if not gold.cases:
        raise ValueError("Gold must contain at least one case")
    cases = keyed(gold.cases, lambda case: case.id)
    observations = keyed(measured.observations, lambda item: item.case_id)
    if observations.keys() - cases.keys():
        raise ValueError("Measurements contain an unknown case")
    sources = keyed(measured.sources, lambda item: passage_span(item.passage))
    if any(source.release_id != gold.scope.target_release_id for source in sources.values()):
        raise ValueError("Verbatim source evidence is outside the frozen material scope")
    discoveries = defaultdict(list)
    for item in keyed(measured.discoveries, lambda entry: entry.id).values():
        discoveries[passage_span(item.passage)].append(item)
        if item.state in {"mapped", "ignored"}:
            raise ValueError("Measure the initial ranking before editors map or ignore any of the discoveries")
        if item.release_id != gold.scope.target_release_id and item.state != "evidence_changed":
            raise ValueError("Discovery evidence is outside the frozen material scope")
        if any(target.graph_version != gold.scope.graph_versions.get(target.graph_key) for target in item.targets):
            raise ValueError("Ranked target is outside the frozen graph scope")

    counts = Counter()
    details, failures, unprocessed, missed, wrong = {}, [], [], [], []
    for case in gold.cases:
        expected, targets = annotation_for(case, gold.reviewers, gold.scope.graph_versions)
        span = passage_span(expected.passage)
        discovered = discoveries[span]
        actual = discovered[0] if len(discovered) == 1 else None
        observed = observations.get(case.id)
        reason = observed.stop_reason if observed else None
        checks = observed.checks if observed else {}
        if checks.keys() - REVIEW_CHECKS:
            raise ValueError(f"{case.id}: unknown regression check")
        history = observed.issue_history if observed else None
        proof = exact_text(expected.passage, sources.get(span))
        if actual is not None and actual.passage != expected.passage:
            proof = False
        if expected.expects_discovery and not actual:
            missed.append(case.id)
            if not reason:
                reason = "multiple_facts_at_expected_range" if discovered else "no_exact_discovery_returned"
            unprocessed.append({"id": case.id, "reason": reason})
        if not expected.expects_discovery and discovered:
            wrong.append({"id": case.id, "suggested": None, "reason": "unexpected_discovery"})
            failures.append({"id": case.id, "check": "unexpected_discovery"})
        ranked = []
        if actual and actual.state in {"suggested", "ambiguous"} and proof is not False:
            ranked = [target_id(target) for target in actual.targets[:5]]
        top_five = bool(targets.intersection(ranked)) if targets else None
        first = ranked[0] if ranked and actual.state == "suggested" else None
        top_one = first in targets if expected.unique_target else None
        if top_five is not None:
            counts["five_total"] += 1
            counts["five_hits"] += top_five
        if top_one is not None:
            counts["one_total"] += 1
            counts["one_hits"] += top_one
        if first and first not in targets:
            wrong.append({"id": case.id, "suggested": first})
        confirmed = CONFIRMED_ISSUE_STATES.intersection(history or [])
        if expected.expected_issue == "missing_material" and confirmed:
            failures.append({"id": case.id, "check": "missing_material_confirmed_as_business_issue"})
        if expected.expected_issue == "observed_business_issue" and history is not None and not confirmed:
            failures.append({"id": case.id, "check": "observed_business_issue_not_confirmed"})
        if proof is False:
            failures.append({"id": case.id, "check": "verbatim_quote"})
        pending = sorted(REVIEW_CHECKS - checks.keys())
        for name, result in checks.items():
            if result.status == "fail":
                failures.append({"id": case.id, "check": name, "evidence": result.evidence})
        if proof is None:
            pending.append("verbatim_quote")
        if expected.expected_issue != "none" and history is None:
            pending.append("issue_history")
        details[case.id] = {
            "top_five_hit": top_five, "top_one_hit": top_one, "discovery_state": actual.state if actual else None,
            "proof_matches": proof, "unmeasured_checks": pending,
        }

    coverage = Counter(case.coverage for case in gold.cases)
    metrics = {"top_five_recall": metric(counts["five_hits"], counts["five_total"], 0.95),
               "unique_top_one_accuracy": metric(counts["one_hits"], counts["one_total"], 0.98)}
    missing_categories = sorted(COVERAGE_GROUPS - coverage.keys())
    incomplete = (bool(missing_categories) or any(row["unmeasured_checks"] for row in details.values())
                  or any(entry["status"] == "unmeasured" for entry in metrics.values())
                  or bool(unprocessed) or run.state != "ready")
    failed = bool(failures) or any(entry["status"] == "fail" for entry in metrics.values())
    return {
        "status": "failed" if failed else "incomplete" if incomplete else "reported_pass",
        "evidence_level": "supplied_acceptance_records",
        "material_kind": gold.material_kind, "run_id": str(run.id), "scope_fingerprint": run.scope_fingerprint,
        "cases": len(cases), "suggested_cases": 60, "coverage": dict(coverage),
        "missing_categories": missing_categories,
        "metrics": metrics, "case_results": details, "blocking_failures": failures, "unprocessed": unprocessed,
        "missed_facts": missed, "wrong_suggestions": wrong,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", type=Path, required=True)
    parser.add_argument("--expected-gold-sha256", required=True)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = args.gold.read_bytes()
    digest = sha256(raw).hexdigest()
    if digest != args.expected_gold_sha256:
        parser.error("Gold SHA-256 differs from the separately recorded digest")
    payload = args.run.read_bytes()
    report = evaluate(Gold.model_validate_json(raw), Measurement.model_validate_json(payload))
    report.update(gold_sha256=digest, measurement_sha256=sha256(payload).hexdigest())
    destination = args.output.resolve()
    if ".vks" not in destination.parts:
        parser.error("Keep private acceptance output under .vks/")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private_file(destination, (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode())
    print(json.dumps({"status": report["status"], "evidence_level": report["evidence_level"]}))


if __name__ == "__main__":
    main()
