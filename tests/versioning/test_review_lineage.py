import pytest
from vks_api import graph_review_maintenance as mt
from vks_api import graph_review_retry as retry
from vks_api.ai_gateway import ModelPolicy
from vks_api.graph_review_history import carry_history
from vks_api.models import Idempotency
from vks_api.service import DomainError, canonical, sha
from vks_api.versioning.models import ProjectHead

from tests.documents.test_knowledge_maintenance import _data, _fixture
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_graph_review_recovery import (
    data,
    direct,
    lose_decision,
    overview,
)

x, auto, materials, pilot, pytestmark = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
    fixtures.pytestmark,
)


def init(x):
    direct(x)
    prior = x.read()
    assert prior["status"] == "已核实"
    lose_decision(x, prior["key"])
    assert x.read()["status"] == "待验证"
    return prior


def task(x):
    return mt.reconcile_reviews(x.s, apply=True, project_id=x.pid, expected_analysis_set_id=x.aid)


def test_unrelated_inflight(x):
    row = init(x)

    def slot(gap):
        key = sha(canonical(["example", gap]))
        return Idempotency(
            project_id=x.pid,
            actor_id=x.o.id,
            operation="graph.gaps.inflight",
            key=key,
            payload_hash=key,
            response_json={},
        )

    with x.s.db() as s:
        s.add(slot(row["gap_id"]))
    blocked = task(x)
    assert blocked.get("deferred") and blocked["inflight"] == 1
    q = retry.ReviewRetry()
    q.record(x.pid, blocked, aid=x.aid)
    item = q.pending[x.pid]
    with x.s.db() as s:
        s.delete(s.query(Idempotency).filter_by(project_id=x.pid, operation="graph.gaps.inflight").one())
        s.add(slot("unrelated"))
    for i in range(9):
        item = retry._recheck(x.s, item)
        if not item:
            break
    pending = x.read()["status"]
    fallback = task(x)
    assert pending == "已核实" and fallback["restored"] == 0


def test_model_change(x):
    init(x)
    with x.s.db() as s:
        p = s.query(ModelPolicy).filter_by(project_id=x.pid).one()
        p.settings = {**p.settings, "model_id": "changed-version"}
    result = task(x)
    assert not result["restored"]


@pytest.mark.parametrize("err", ["io", "denied"])
def test_postcommit(x, monkeypatch, err):
    init(x)
    with x.s.db() as s:
        before = s.get(ProjectHead, x.pid).head_commit_id
    orig = mt._owner
    entered = []

    def owner(service, s, pid):
        if s.get(ProjectHead, pid).head_commit_id != before:
            entered.append(1)
            if err == "io":
                raise OSError("simulated read fault")
            raise DomainError("VKS_FORBIDDEN", "simulated lost permission", 403)
        return orig(service, s, pid)

    with monkeypatch.context() as m:
        m.setattr(mt, "_owner", owner)
        result = task(x)
    assert entered and result.get("unverified")
    assert task(x)["verified_prior"] == 1
    assert not task(x).get("verified_prior")


@pytest.mark.parametrize("change", ["same", "different", "collision"])
def test_carry(change, auto):
    ids = {"question": "old"}
    entries = {"question": [{"event": {"change": "proof_changed"}, "inputs": ["old-input"]}]}
    if change == "collision":
        ids["other"] = "old"
        entries["other"] = [{"event": {"change": "scope_changed"}, "inputs": ["other-input"]}]
    old = {"gap_ids": ids, "review_history": entries}
    new = {"gap_ids": {"question": "new" if change == "different" else "old"}}
    carry_history(old, new)
    after = new.get("review_history", {}).get("question", [])
    assert bool(after) == (change == "same")


def external(x, checked, source):
    *_, mutate = _fixture(x.p)
    pack = _data(mutate("/evidence-packs", {"analysis_set_id": x.aid, "question": checked["question"]}))
    return _data(
        mutate(
            "/assessments",
            {
                "graph_key": "example",
                "gap_key": checked["key"],
                "graph_release_id": source,
                "pack_id": pack["pack_id"],
                "answerability": "insufficient",
                "reason": "仍缺实际操作反馈。",
                "quotes": [],
                "evaluator_version": "external-test",
            },
        )
    )


def test_live_and_restored_authority(x):
    _, _, answer, _, _ = direct(x)
    checked = x.read()
    op = {"operation_id": answer["review_operation_id"], "gap_ids": [checked["gap_id"]], "status_only": True}
    prior = data(x.review(**op))["operation_status"]
    assert prior["effective_now"]
    frozen = x.snapshot("original")
    ext = external(x, checked, overview(x)["source_release_id"])
    visible = x.read()
    st = data(x.review(**op))["operation_status"]
    detail = data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": checked["gap_id"]}))
    lose_decision(x, checked["key"])
    result = mt.reconcile_reviews(x.s, apply=True, project_id=x.pid)
    assert result.get("later_receipt") == 1
    assert not st["effective_now"]
    assert detail.get("recovery_reason") == "later_receipt"
    assert overview(x, frozen)["gaps"][0]["status"] == "已核实"
    assert visible["status"] == "已核实" and ext["answerability"] == "insufficient"
