"""A lost write-time decision is recoverable only from its exact immutable predecessor."""

from copy import deepcopy
from uuid import uuid4

import pytest
from vks_api.graph_review_history import carry_history
from vks_api.versioning.graphs import graph_read_root, update_graph_workspace
from vks_api.versioning.state_tree import StateTree

from tests.interactive.test_business_graph_authoring import authoring, save
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import data, direct, overview

x, auto, materials, pilot, pytestmark = (
    fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark,
)


def lose_decision(x, key, fault=None):
    with x.s.db() as s:
        tree = StateTree.for_read(x.s.objects, s)
        root = graph_read_root(s, x.pid, None, x.aid)
        ref = tree.find(x.pid, root, "graphs", "example")
        prior = tree.record(ref)
        record = deepcopy(prior)
        record["previous_graph_ref"] = ref
        record["gap_judgments"].pop(key)
        for field in ("auto_resolved_gaps", "gap_proof_sets", "gap_statuses"):
            record.get(field, {}).pop(key, None)
        carry_history(prior, record)
        if fault == "identity":
            record["gap_ids"][key] = "a" * 64
        if fault == "scope":
            record["gap_reviews"][key] = "scope_changed"
        if fault == "archive":
            record["review_history"][key][-1]["inputs"] = []
        update_graph_workspace(x.s, s, x.pid, x.o.id, [record], kind="graph.gap_status")


@pytest.mark.parametrize("fault", [None, "identity", "scope", "archive"])
def test_recovery_before_dispatch(x, fault):
    direct(x)
    verified = x.read()
    assert verified["status"] == "已核实"
    lose_decision(x, verified["key"], fault)
    stale = x.read()
    assert stale["status"] == ("待补资料" if fault == "scope" else "待验证")
    frozen = x.snapshot("lost")
    calls = len(x.calls)
    request = {"gap_ids": [stale["gap_id"]], "operation_id": str(uuid4())}
    for _ in range(2):
        result = data(x.review(**request))["modules"][0]["gaps"][0]
        assert result["review_receipt"]["model_calls"] == int(bool(fault))
        assert result["status"] == "已核实"
        assert len(x.calls) == calls + int(bool(fault))
    assert x.read()["verification_evidence"] == verified["verification_evidence"]
    assert overview(x, frozen)["gaps"][0]["status"] == stale["status"]


def test_unexplained_loss_aborts_publication(x, monkeypatch):
    from vks_api import business_graph_generation

    direct(x)
    before = x.read()
    rid = x.snapshot("verified")
    ctx = authoring(x.p, x.h, rid)
    graph = deepcopy(ctx["graph"])
    graph["title"] += "（重新整理）"
    monkeypatch.setattr(business_graph_generation, "retained_gap_proofs", lambda *a, **kw: {})
    monkeypatch.setattr(x.s.objects, "put", lambda *args: pytest.fail("preflight must precede object writes"))
    response = save(x.p, x.h, ctx, graph)
    assert response.status_code == 409
    assert "verification_regression" in response.text
    assert authoring(x.p, x.h, rid)["graph_version"] == ctx["graph_version"]
    assert x.read() == before


def test_lost_local_receipt_aborts_publication(x, monkeypatch):
    from vks_api import assessment_inheritance

    from tests.versioning.test_assessment_inheritance import assess

    assess(x)
    x.change(x.snapshot("initial"), lambda graph: graph.update(title="保留历史"))
    before = x.read()
    ctx = authoring(x.p, x.h, x.snapshot("pinned"))
    graph = deepcopy(ctx["graph"])
    graph["title"] += "（重新整理）"
    monkeypatch.setattr(assessment_inheritance, "carry_receipts", lambda *a, **kw: {})
    response = save(x.p, x.h, ctx, graph)
    assert response.status_code == 409
    assert "verification_regression" in response.text
    assert x.read()["assessment_state"] == before["assessment_state"]
