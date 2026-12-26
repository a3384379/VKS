"""A committed evidence intent and a reserved dispatch survive lost HTTP replies."""

from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import ai_gateway, graph_gap_review
from vks_api.models import Idempotency
from vks_api.service import DomainError

from tests.versioning import test_gap_incremental as fixture
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_gap_incremental import ANSWER, data
from tests.versioning.test_review_citations import evidence, focused, model

x, auto, materials, pilot, pytestmark = fixture.x, fixture.auto, fixture.materials, fixture.pilot, fixture.pytestmark


def records(x, operation):
    with x.s.db() as s:
        return [r.response_json for r in s.scalars(select(Idempotency).filter_by(
            project_id=x.pid, operation="graph.gaps." + operation,
        ))]


def test_no_duplicate_after_unknown(x, monkeypatch):
    ev, _ = x.add_doc()
    rid = x.snapshot("evidence")
    x.change(rid, x.public)
    calls = []

    def timeout(*args):
        calls.append(True)
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "mock timeout", 503, details={"failure_class": "timeout"})

    monkeypatch.setattr(ai_gateway, "request_model", timeout)
    first, form = x.submit(rid, ev)
    operation = first["review_operation_id"]
    assert first["review_receipt"]["operation_id"] == operation
    assert first["review_receipt"]["outcome"] == "unconfirmed"
    repeat = data(x.w.post(x.path + "evidence", headers=x.h, json=form))
    again, updated = x.submit(rid, ev, operation_id=str(uuid4()))
    alias, _ = x.submit(rid, dict(ev, key="different"), progress_note="已提交")
    assert form["base_graph_version"] != updated["base_graph_version"]
    for row in (repeat, again, alias):
        assert row["review_operation_id"] == operation
        assert row["review_receipt"]["outcome"] == "unconfirmed"
    assert len(records(x, "review")) == 1
    state = data(x.review(operation_id=operation, status_only=True))["operation_status"]
    assert state["status"] == "unconfirmed" and not state["safe_to_retry"]
    assert not state["effective_now"] and not state["result_persisted"]
    assert x.review(gap_ids=[first["gap_id"]], operation_id=str(uuid4())).status_code == 409
    assert len(calls) == len(records(x, "uncertain")) == 1
    attempt, = records(x, "attempt")
    assert attempt["state"] == "unconfirmed" and attempt["operation_id"] == operation
    with x.s.db() as s:
        assert s.get(ai_gateway.ModelUsage, attempt["usage_id"]).state == "failed"


@pytest.mark.parametrize("changed", [False, True])
def test_evidence_intent_commits_before_dispatch(x, monkeypatch, changed):
    ev, _ = x.add_doc()
    rid = x.snapshot("intent")
    x.change(rid, x.public)
    operation = str(uuid4())

    def stop(*args):
        intent, = records(x, "review")
        assert intent["state"] == "pending" and intent["evidence_pending"]
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "stopped after commit", 503)

    with monkeypatch.context() as m:
        m.setattr(graph_gap_review, "reassess", stop)
        result, form = x.submit(rid, ev, operation_id=operation)
    assert result["review_operation_id"] == operation
    assert data(x.review(operation_id=operation, status_only=True))["operation_status"]["status"] == "pending"
    repeat = data(x.w.post(x.path + "evidence", headers=x.h, json=form))
    assert repeat["review_operation_id"] == operation
    assert not x.calls and not records(x, "attempt")
    assert x.w.post(x.path + "evidence", headers=x.h, json=dict(form, progress_note="changed")).status_code == 409
    if changed:
        x.change(rid, lambda graph: graph.update(title="new scope"))
        assert x.review(operation_id=operation, gap_ids=[form["gap_id"]]).status_code == 412
        assert not x.calls
    else:
        data(x.review(operation_id=operation, gap_ids=[form["gap_id"]]))
        assert len(x.calls) == 1


def test_used_operation_cannot_partially_commit_evidence(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("rollback")
    x.change(rid, x.public)
    before = x.read()
    from tests.interactive.test_business_graph_authoring import authoring

    operation = str(uuid4())
    data(x.review(operation_id=operation, gap_ids=[before["gap_id"]]))
    current = x.read()
    ctx = authoring(x.p, x.h, rid)
    form = dict(**x.scope, release_id=rid, base_graph_version=ctx["graph_version"],
                gap_id=current["gap_id"], gap_key=current["key"], evidence=[ev], operation_id=operation)
    assert x.w.post(x.path + "evidence", headers=x.h, json=form).status_code == 409
    assert authoring(x.p, x.h, rid)["graph_version"] == ctx["graph_version"]
    assert not records(x, "evidence")


@pytest.mark.parametrize("correct", [False, True])
def test_one_attempt_per_billable_phase(x, monkeypatch, correct):
    row = prepare(x, ANSWER)
    calls = model(monkeypatch, lambda item, n: [evidence("E1", "偏" * 425)] if correct and n == 1 else focused(item))
    reviewed = data(x.review(gap_ids=[row["gap_id"]]))["modules"][0]["gaps"][0]
    op = reviewed["review_receipt"]["operation_id"]
    assert op
    attempts = records(x, "attempt")
    assert len(attempts) == len(calls) == 1 + int(correct)
    assert len({r["usage_id"] for r in attempts}) == len(calls)
    assert {r["operation_id"] for r in attempts} == {op}
    states = {r["phase"]: r["state"] for r in attempts}
    assert states == ({"original": "rejected", "correction": "written"} if correct else {"original": "written"})
    assert not records(x, "uncertain")


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_settlement_never_resends(x, monkeypatch, committed):
    row = prepare(x, ANSWER)
    original = ai_gateway.AiService.settle

    def interrupted(*args, **kwargs):
        if committed:
            original(*args, **kwargs)
        raise RuntimeError("interrupted settlement")

    operation = str(uuid4())
    with monkeypatch.context() as m:
        m.setattr(ai_gateway.AiService, "settle", interrupted)
        assert x.review(operation_id=operation, gap_ids=[row["gap_id"]]).status_code == 500
    status = data(x.review(status_only=True, operation_id=operation))["operation_status"]
    assert not status["safe_to_retry"] and not status["result_persisted"]
    assert x.review(operation_id=str(uuid4()), gap_ids=[row["gap_id"]]).status_code == 409
    attempt, = records(x, "attempt")
    assert len(x.calls) == 1 and attempt["state"] == "unconfirmed"
    with x.s.db() as s:
        usage = s.get(ai_gateway.ModelUsage, attempt["usage_id"])
        assert usage.state == ("succeeded" if committed else "reserved")


def test_legacy_timeout_blocks_another_actor_even_without_a_lease(x):
    row = prepare(x, ANSWER)
    identity = row["gap_id"]
    with x.s.db() as s:
        s.add(Idempotency(
            project_id=x.pid, actor_id=str(uuid4()), operation="graph.gaps.review",
            key=str(uuid4()), payload_hash="a" * 64, created_at="2000-01-01T00:00:00Z",
            response_json={"reviews": {identity: {"model_calls": 1, "outcome": "not_sent"}}},
        ))
    assert x.review(operation_id=str(uuid4()), gap_ids=[identity]).status_code == 409
    assert not x.calls and not records(x, "attempt")


def test_expired_budget_reservation_never_crossed_dispatch(x):
    from vks_api.service import canonical, sha

    row = prepare(x, ANSWER)
    identity = row["gap_id"]
    policy = graph_gap_review.gap_model_config(x.s, x.o, x.pid)
    usage_id = ai_gateway.AiService(x.s).reserve(x.o, x.pid, policy, 100, purpose="association")
    key = sha(canonical([x.scope["graph_key"], identity]))
    with x.s.db() as s:
        s.add(Idempotency(
            project_id=x.pid, actor_id=x.o.id, operation="graph.gaps.inflight", key=key,
            payload_hash=key, created_at="2000-01-01T00:00:00Z",
            response_json={"state": "claimed", "usage_id": usage_id, "gap_id": identity},
        ))
    data(x.review(operation_id=str(uuid4()), gap_ids=[identity]))
    assert len(x.calls) == 1
    with x.s.db() as s:
        usage = s.get(ai_gateway.ModelUsage, usage_id)
        assert usage.state == "not_sent" and usage.cost_micro == 0
        assert s.get(ai_gateway.ModelLedger, usage.ledger_id).reserved_tokens == 0


class WorkerExit(BaseException):
    """A process exit bypasses normal failure settlement."""


def exit_worker(x, args):
    from vks_api.business_graph_authoring import GraphAuthoring
    from vks_api.business_graphs import BusinessGraphService

    actor = x.s.authenticate(x.h["Authorization"].removeprefix("Bearer "))
    form = graph_gap_review.GapReview(**x.scope, **args)
    with pytest.raises(WorkerExit):
        graph_gap_review.reassess(GraphAuthoring(BusinessGraphService(x.s)), actor, x.pid, form)


@pytest.mark.parametrize("changed", [False, True])
def test_expired_initial_planning_intent_is_head_bound(x, monkeypatch, changed):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from vks_api import graph_review_resume

    row = prepare(x, ANSWER)
    args = {"operation_id": str(uuid4()), "gap_ids": [row["gap_id"]]}

    def exit_before_plan(*args):
        raise WorkerExit

    with monkeypatch.context() as m:
        m.setattr(graph_gap_review, "_reassess", exit_before_plan)
        exit_worker(x, args)
    assert x.review(**args).status_code == 409 and not x.calls
    if changed:
        x.change(x.snapshot("new"), lambda graph: graph.update(title="changed"))
    monkeypatch.setattr(graph_review_resume, "datetime", SimpleNamespace(
        fromisoformat=datetime.fromisoformat, now=lambda tz: datetime.now(UTC) + timedelta(hours=2)))
    status = data(x.review(**args, status_only=True))["operation_status"]
    assert status["next_action"] == ("reload_scope" if changed else "resume_unsent") and not status["model_request_sent"]
    assert x.review(**args).status_code == (412 if changed else 200)
    assert len(x.calls) == (0 if changed else 1)


def test_initial_batch_lease_can_reclaim_only_its_own_preflight_slot(x, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from vks_api import graph_review_dispatch, graph_review_resume

    fixture.two(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [row["gap_id"] for row in fixture.gaps(x)]}

    def exit_after_slot(*args):
        raise WorkerExit

    with monkeypatch.context() as m:
        m.setattr(graph_gap_review, "_evaluate_one", exit_after_slot)
        m.setattr(graph_review_dispatch, "release_slot", lambda *_: None)
        exit_worker(x, args)
    assert len(records(x, "inflight")) == 1 and not records(x, "attempt")
    assert "resume_token" not in data(x.review(**args, status_only=True))["operation_status"]
    monkeypatch.setattr(graph_review_resume, "datetime", SimpleNamespace(
        fromisoformat=datetime.fromisoformat, now=lambda tz: datetime.now(UTC) + timedelta(hours=2)))
    status = data(x.review(**args, status_only=True))["operation_status"]
    assert status["recovery_state"] == "interrupted" and set(status["resume_gap_ids"]) == set(args["gap_ids"])
    data(x.review(**args, resume_token=status["resume_token"]))
    assert len(x.calls) == 2 and not records(x, "inflight")
    assert x.review(**args, resume_token=status["resume_token"]).status_code == 409


def test_pending_evidence_does_not_repeat_an_intervening_paid_rejection(x, monkeypatch):
    from vks_api.association_inference import response_for

    ev, _ = x.add_doc()
    rid = x.snapshot("intent")
    x.change(rid, x.public)
    operation = str(uuid4())

    def stop(*args):
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "committed before dispatch", 503)

    with monkeypatch.context() as m:
        m.setattr(graph_gap_review, "reassess", stop)
        result, _ = x.submit(rid, ev, operation_id=operation)
    ids = [result["gap_id"]]
    calls = []

    def reject(config, body):
        calls.append(True)
        return response_for({"decisions": []}, config["protocol"], (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", reject)
    assert x.review(operation_id=str(uuid4()), gap_ids=ids).status_code == 422
    assert len(records(x, "billing")) == 1
    assert x.review(operation_id=operation, gap_ids=ids).status_code == 409
    assert len(calls) == 1


def test_worker_exit_after_last_commit_does_not_strand_a_batch(x, monkeypatch):
    fixture.two(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in fixture.gaps(x)]}
    original = graph_gap_review._reassess

    def exit_after_writes(*params):
        original(*params)
        raise WorkerExit

    with monkeypatch.context() as patch:
        patch.setattr(graph_gap_review, "_reassess", exit_after_writes)
        exit_worker(x, args)
    calls = len(x.calls)
    assert calls == 2
    state = data(x.review(**args, status_only=True))["operation_status"]
    assert state["status"] == "written" and state["result_persisted"] and not state.get("resume_token")
    data(x.review(**args))
    assert len(x.calls) == calls
