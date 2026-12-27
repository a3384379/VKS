"""Changing a validation rule must not destroy provenance or schedule another paid call."""

from copy import deepcopy
from uuid import uuid4

import pytest
from vks_api import graph_answer_coverage, graph_review_validation
from vks_api.business_graph_overview import gap_overview
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_review_maintenance import reconcile_reviews
from vks_api.versioning.graphs import graph_read_root, update_graph_workspace
from vks_api.versioning.state_tree import StateTree

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import direct, overview
from tests.versioning.test_graph_review_recovery import lose_decision

x, auto, materials, pilot, pytestmark = (
    fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark,
)


def record(x):
    with x.s.db() as s:
        tree = StateTree.for_read(x.s.objects, s)
        root = graph_read_root(s, x.pid, None, x.aid)
        return tree.record(tree.find(x.pid, root, "graphs", "example"))


def invalidate(monkeypatch):
    def check(question, quotes, *, missing, passages, diagnostics, quote_positions, **kwargs):
        assert missing and passages and len(quote_positions) == len(quotes)
        diagnostics["missing_scope_requirements"] = ["适用范围"]
        return "scope_requirement"

    monkeypatch.setattr(graph_answer_coverage, "coverage_issue", check)


@pytest.mark.parametrize("legacy", [False, True])
def test_coverage_changes_are_projected_without_losing_proofs_or_billing(x, monkeypatch, legacy):
    # Legacy automatic method proofs need an explicit event, method and object.
    direct(x, "审批退款超时时进入渠道回查原单。\n" + fixtures.ANSWER)
    original = x.read()
    key = original["key"]
    if legacy:
        old = deepcopy(record(x))
        del old["gap_judgments"][key]
        with x.s.db() as s:
            update_graph_workspace(x.s, s, x.pid, x.o.id, [old], kind="graph.gap_status")
    assert x.read()["status"] == "已核实"
    expected_proof = x.read()["verification_evidence"]
    frozen = x.snapshot("accepted")
    before = record(x)
    calls = len(x.calls)
    with monkeypatch.context() as patch:
        invalidate(patch)
        gap = x.read()
        assert gap["status"] == "待验证" and gap["recovery_checks"] == ["scope_requirement"]
        assert not gap.get("verification_evidence")
        assert gap["gap_id"] == original["gap_id"]
        assert overview(x, frozen)["gaps"][0]["status"] == "已核实"
        report = reconcile_reviews(x.s, project_id=x.pid, compare=True)
        assert not report["errors"] and not report["eligible"]
        row = next(r for r in report["coverage"] if r["gap_id"] == gap["gap_id"])
        assert row["checks"] == gap["recovery_checks"]
        assert row["missing_scope_requirements"] == ["适用范围"]
        assert row["proof_origin"] == ("legacy" if legacy else "judgment")
        assert report["coverage_disputed"] >= 1
        assert x.review(operation_id=str(uuid4())).status_code == 200
        assert before == record(x) and len(x.calls) == calls
        ref = x.snapshot("checked")
        frozen_gap = overview(x, ref)["gaps"][0]
        assert frozen_gap["status"] == "待验证"
        assert not frozen_gap.get("verification_evidence")
        assert frozen_gap["evidence"] == gap["evidence"]
        assert overview(x, frozen)["gaps"][0]["verification_evidence"] == expected_proof
    assert x.read()["status"] == "已核实"
    assert x.read()["verification_evidence"] == expected_proof
    assert len(x.calls) == calls


def test_new_policy_also_prevents_archived_reinstatement(x, monkeypatch):
    direct(x)
    gap = x.read()
    lose_decision(x, gap["key"])
    calls = len(x.calls)
    before = record(x)
    invalidate(monkeypatch)
    preview = reconcile_reviews(x.s, project_id=x.pid, compare=True)
    assert preview["missing_scope_requirement"] == 1 and preview["eligible"] == 0
    assert reconcile_reviews(x.s, project_id=x.pid, apply=True)["restored"] == 0
    assert record(x) == before and len(x.calls) == calls


def test_unavailable_projection_cannot_erase_a_proof_when_saving(x, monkeypatch):
    direct(x)
    old = x.read()
    x.snapshot("approved")
    prior = record(x)
    with monkeypatch.context() as patch:
        patch.setattr(graph_review_validation, "live_checks", lambda *a, **kw: {old["key"]: "source_unproven"})
        gap = x.read()
        assert gap["status"] != "已核实" and gap["recovery_checks"] == ["source_unproven"]
        x.snapshot("restricted")
        assert record(x)["gap_statuses"] == prior["gap_statuses"]
    assert x.read()["status"] == "已核实"


def test_summary_needs_complete_graph_even_when_progress_outline_is_cached(x, monkeypatch):
    direct(x)
    invalidate(monkeypatch)
    graphs = BusinessGraphService(x.s)
    for _ in range(2):
        with graphs.reading.db() as s:
            view = gap_overview(graphs, x.o, x.pid, None, x.aid, summary=True, construction=True, session=s)
            assert next(m for m in view.modules if m.graph_key == "example").open_gap_count == 1
