"""Exercise the release-quality scorer using synthetic review and Studio records."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from scripts import evaluate_graph_quality as quality


@pytest.fixture
def records():
    project, aid, rid, section_id, did, sid = (str(uuid4()) for _ in range(6))
    scope = {
        "project_id": project, "analysis_set_id": aid, "target_release_id": rid,
        "manifest_sha256": "d" * 64, "graph_versions": {"refund": "b" * 64},
    }
    target = {"graph_key": "refund", "scenario_key": "default", "step_key": "find-payment"}
    ordering = [{
        **target, "graph_version": scope["graph_versions"]["refund"], "graph_title": "退款",
        "scenario_label": "日常办理", "step_label": "核对原实收单",
    }]
    now = datetime.now(UTC)
    cases, discoveries, sources, observations = [], [], [], []
    for index, category in enumerate(sorted(quality.COVERAGE_GROUPS)):
        quote = f"情况 {index} 中申请退款时必须核对原实收单。"
        passage = {"start": 10 * index, "end": 10 * index + len(quote), "quote": quote,
                   "document_revision_id": did, "section_revision_id": sid}
        has_target = category != "missing_material"
        issue = category if category in ("missing_material", "observed_business_issue") else "none"
        annotation = {
            "passage": passage, "object": "原实收单", "applicable_condition": f"情况 {index}",
            "expected_change": "核对步骤", "expected_issue": issue, "targets": [target] if has_target else [],
            "unique_target": has_target,
        }
        cases.append({"id": category, "coverage": category, "reviews": {
            "first": annotation, "second": dict(annotation),
        }})
        discoveries.append({
            "id": sha256(category.encode()).hexdigest(), "fact_id": "a" * 64, "fact_digest": "b" * 64,
            "section_id": section_id, "document_label": "合成退款政策", "section_label": "流程规范",
            "release_id": rid, "state": "suggested" if has_target else "verification_needed",
            "targets": ordering if has_target else [], "passage": passage,
            "assertion": {"level": "requirement", "quote": quote, "start": passage["start"]},
        })
        sources.append({
            "release_id": rid, "document_label": "合成退款政策", "section_label": "流程规范",
            "passage": passage, "text": quote, "offset": passage["start"],
        })
        observations.append({
            "case_id": category, "checks": {name: {"status": "pass", "evidence": f"synthetic:{name}"}
                                           for name in quality.REVIEW_CHECKS},
            "issue_history": ["candidate", "confirmed"] if category == "observed_business_issue" else ["none"],
        })
    gold = {"scope": scope, "material_kind": "synthetic", "frozen_at": (now - timedelta(seconds=1)).isoformat(),
            "reviewers": ["first", "second"], "cases": cases}
    measured = {
        "scope": scope, "discoveries": discoveries, "sources": sources, "observations": observations,
        "run": {"id": str(uuid4()), "analysis_set_id": aid, "target_release_id": rid, "created_at": now.isoformat(),
                "scope_fingerprint": "c" * 64, "visibility_fingerprint": "a" * 64, "state": "ready",
                "coverage": {"total": 6, "analyzed": 6, **{key: 0 for key in (
                    "reused", "queued", "limited", "failed", "outcome_unknown", "removed",
                )}}},
    }
    return gold, measured


def test_scorer_freezes_inputs_and_includes_unprocessed_cases_in_accuracy(records):
    gold, measured = records
    assert quality.evaluate(quality.Gold.model_validate(gold), quality.Measurement.model_validate(measured))["status"] == (
        "reported_pass"
    )
    missing = gold["cases"][0]["id"]
    measured["observations"][0]["stop_reason"] = "budget exhausted"
    measured["discoveries"].pop(0)
    # A missing same-scope result remains an error in both denominators.
    report = quality.evaluate(quality.Gold.model_validate(gold), quality.Measurement.model_validate(measured))
    assert report["unprocessed"] == [{"id": missing, "reason": "budget exhausted"}]
    assert report["metrics"]["top_five_recall"]["denominator"] == 5
    top_one = report["metrics"]["unique_top_one_accuracy"]
    assert top_one["correct"] == 4 and top_one["errors"] == 1 and top_one["denominator"] == 5
    lo, hi = top_one["confidence_interval_95_wilson"]
    assert 0 <= lo < 0.8 < hi <= 1

    measured["discoveries"][0]["targets"] = [
        dict(measured["discoveries"][0]["targets"][0], graph_version="f" * 64),
    ]
    with pytest.raises(ValueError, match="outside the frozen graph"):
        quality.evaluate(quality.Gold.model_validate(gold), quality.Measurement.model_validate(measured))


def test_scorer_keeps_disagreement_and_false_confirmation_in_release_evidence(records):
    gold, measured = records
    case = gold["cases"][0]
    case["reviews"]["second"]["applicable_condition"] = "另一渠道下的同名流程"
    with pytest.raises(ValueError, match="resolution"):
        quality.evaluate(quality.Gold.model_validate(gold), quality.Measurement.model_validate(measured))
    case["resolution"] = {"reason": "核对实际渠道", "annotation": case["reviews"]["first"]}
    missing = next(item for item in measured["observations"] if item["case_id"] == "missing_material")
    missing["issue_history"] = ["candidate", "confirmed", "closed"]
    measured["sources"][0]["text"] = "非原文"
    report = quality.evaluate(quality.Gold.model_validate(gold), quality.Measurement.model_validate(measured))
    assert report["status"] == "failed"
    assert {entry["check"] for entry in report["blocking_failures"]} == {
        "verbatim_quote", "missing_material_confirmed_as_business_issue",
    }


def test_quality_cli_writes_a_private_report(records, tmp_path, monkeypatch):
    gold, measured = records
    raw = json.dumps(gold).encode()
    (tmp_path / "gold.json").write_bytes(raw)
    (tmp_path / "run.json").write_text(json.dumps(measured))
    destination = tmp_path / ".vks" / "quality.json"
    monkeypatch.setattr("sys.argv", [
        "evaluate_graph_quality", "--gold", str(tmp_path / "gold.json"),
        "--expected-gold-sha256", sha256(raw).hexdigest(),
        "--run", str(tmp_path / "run.json"), "--output", str(destination),
    ])
    quality.main()
    report = json.loads(destination.read_text())
    assert report["status"] == "reported_pass" and report["material_kind"] == "synthetic"
    assert report["gold_sha256"] == sha256(raw).hexdigest()
    assert destination.stat().st_mode & 0o077 == 0
