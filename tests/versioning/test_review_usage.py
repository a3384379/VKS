"""Recovery is an explicit replay of a verified receipt, never another send."""

from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import ai_gateway, graph_gap_review, model_recovery
from vks_api.models import Idempotency
from vks_api.service import DomainError

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_dispatch_interlock import blocked
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_review_citations import ANSWER, data, evidence, focused, model

x, auto, materials, pilot, pytestmark = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark


def crash_after_settlement(x, monkeypatch, *, correction=False):
    gap = prepare(x, ANSWER)
    args = {"operation_id": str(uuid4()), "gap_ids": [gap["gap_id"]]}
    calls = model(monkeypatch, lambda item, n: [evidence("bad")] if correction and n == 1 else focused(item))

    def interrupt(*a, **kw):
        raise RuntimeError("lost before commit")

    with monkeypatch.context() as patch:
        patch.setattr(graph_gap_review, "apply_decisions", interrupt)
        assert x.review(**args).status_code == 500
    assert len(calls) == 1 + correction
    assert blocked(x, gap) == {gap["key"]: "uncertain_send"}
    return args, gap, calls


def status(x, args):
    return data(x.review(**args, status_only=True))["operation_status"]


@pytest.mark.parametrize("correction", [False, True])
def test_recover_after_write_failure(x, monkeypatch, correction):
    args, gap, calls = crash_after_settlement(x, monkeypatch, correction=correction)
    st = status(x, args)
    attempts = st["usage_attempts"]
    assert len(attempts) == 1 + correction
    assert st["recoverable_attempt_ids"] == [attempts[-1]["attempt_id"]]
    if correction:
        assert x.review(**args, reconcile_attempt_id=attempts[0]["attempt_id"]).status_code == 409
    body = dict(args, reconcile_attempt_id=attempts[-1]["attempt_id"])
    assert x.review(**body, status_only=True).status_code == 422
    for _ in range(2):
        after = data(x.review(**body))["operation_status"]
        assert after["status"] == "written" and after["effective_now"]
        assert not after.get("recoverable_attempt_ids")
    assert x.read()["status"] == "已核实"
    assert not blocked(x, gap) and len(calls) == 1 + correction


@pytest.mark.parametrize("fault", ["tamper", "cursor", "misbound", "unrelated", "scope", "wrong_generation"])
def test_recovery_is_fenced(x, monkeypatch, fault):
    args, gap, calls = crash_after_settlement(x, monkeypatch)
    attempt, = status(x, args)["recoverable_attempt_ids"]
    with x.s.db() as s:
        row = s.get(Idempotency, attempt)
        if fault == "tamper":
            row.response_json = dict(row.response_json, receipt_digest="f" * 64)
        elif fault == "cursor":
            from vks_api.graph_review_dispatch import advance_billing

            slot = s.get(Idempotency, row.key.split(":")[0])
            advance_billing(s, x.pid, slot.payload_hash, str(uuid4()))
        elif fault == "misbound":
            row.response_json = dict(row.response_json, usage_id=str(uuid4()))
        elif fault == "wrong_generation":
            row.response_json = dict(row.response_json, generation=999)
        elif fault == "unrelated":
            attempt = str(uuid4())
        else:
            args["gap_ids"] = ["1" * 64]
    assert x.review(**args, reconcile_attempt_id=attempt).status_code == 409
    assert blocked(x, gap) and len(calls) == 1
    assert x.read()["status"] != "已核实"


def test_timeout_no_invented_usage(x, monkeypatch):
    gap = prepare(x, ANSWER)
    args = {"operation_id": str(uuid4()), "gap_ids": [gap["gap_id"]]}
    sent = []

    def timeout(*_):
        sent.append(True)
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "timeout", 503, details={"failure_class": "timeout"})

    monkeypatch.setattr(model_recovery, "BREAKERS", model_recovery.Breakers())
    monkeypatch.setattr(ai_gateway, "request_model", timeout)
    assert x.review(**args).status_code == 503
    st = status(x, args)
    attempt, = st["usage_attempts"]
    assert attempt["usage_basis"] == "estimated" and "input_tokens" not in attempt
    assert not st["safe_to_retry"] and not st.get("recoverable_attempt_ids")
    from datetime import datetime
    from zoneinfo import ZoneInfo

    today = datetime.fromisoformat(attempt["created_at"]).astimezone(ZoneInfo("Asia/Shanghai")).date()
    period = data(x.w.get(f"/api/v3/projects/{x.pid}/model-usage/period?period=day&date={today}"))
    assert 0 < period["estimated_review_tokens"] == period["total_tokens"]
    assert x.review(**args, reconcile_attempt_id=attempt["attempt_id"]).status_code == 409
    assert x.review(**dict(args, operation_id=str(uuid4()))).status_code == 409
    assert len(sent) == 1
    with x.s.db() as s:
        assert len(list(s.scalars(select(ai_gateway.ModelUsage).filter_by(project_id=x.pid)))) == 1


@pytest.mark.parametrize("slot_released", [False, True])
def test_expired_lease_requires_verified_reply_and_fences_old_worker(x, monkeypatch, slot_released):
    from datetime import UTC, datetime, timedelta

    from vks_api.graph_review_resume import lease

    args, gap, calls = crash_after_settlement(x, monkeypatch)
    attempt, = status(x, args)["recoverable_attempt_ids"]
    identity = gap["gap_id"]
    with x.s.db() as s:
        row = s.scalar(select(Idempotency).filter_by(operation="graph.gaps.review", key=args["operation_id"]))
        previous = graph_gap_review.ReviewRun(row.key)
        previous.generation = row.response_json["generation"]
        # Crash before the outer exception handler, either side of release_slot.
        if not slot_released:
            slot = s.scalar(select(Idempotency).filter_by(operation="graph.gaps.uncertain"))
            slot.operation = "graph.gaps.inflight"
            slot.key = slot.payload_hash
        plan = {identity: row.response_json["bindings"][identity]["input_digest"]}
        row.response_json = dict(row.response_json, state="running", lease=lease(plan))
    assert not status(x, args).get("recoverable_attempt_ids")
    assert x.review(**args, reconcile_attempt_id=attempt).status_code == 409
    with x.s.db() as s:
        row = s.scalar(select(Idempotency).filter_by(operation="graph.gaps.review", key=args["operation_id"]))
        then = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        row.response_json = dict(row.response_json, updated_at=then, lease=dict(row.response_json["lease"], after=then))
    assert status(x, args)["recoverable_attempt_ids"] == [attempt]
    assert data(x.review(**args, reconcile_attempt_id=attempt))["operation_status"]["status"] == "written"
    with x.s.db() as s:
        row = s.scalar(select(Idempotency).filter_by(operation="graph.gaps.review", key=args["operation_id"]))
        with pytest.raises(DomainError):
            previous.ensure_owner(row)
    assert not blocked(x, gap) and len(calls) == 1


def test_unresolved_maintenance_disallows_reconciliation(x, monkeypatch):
    args, gap, calls = crash_after_settlement(x, monkeypatch)
    attempt, = status(x, args)["recoverable_attempt_ids"]
    with x.s.db() as s:
        s.add(Idempotency(project_id=x.pid, actor_id=x.o.id, operation="evaluation.maintenance",
                          key=str(uuid4()), payload_hash="0" * 64, response_json={"state": "unconfirmed"}))
    assert not status(x, args).get("recoverable_attempt_ids")
    assert x.review(**args, reconcile_attempt_id=attempt).status_code == 409
    assert blocked(x, gap) and len(calls) == 1


def test_reconcile_rechecks_coverage_and_retains_paid_rejection(x, monkeypatch):
    from vks_api.graph_review_citations import ReplyRejected

    args, gap, calls = crash_after_settlement(x, monkeypatch)
    attempt, = status(x, args)["recoverable_attempt_ids"]

    def reject(*args, **kwargs):
        raise ReplyRejected("insufficient_support", "原文未能覆盖全部条件")

    monkeypatch.setattr(graph_gap_review, "validate_answer", reject)
    for _ in range(2):
        after = data(x.review(**args, reconcile_attempt_id=attempt))["operation_status"]
        assert after["status"] == "rejected" and not after["result_persisted"]
        assert after["usage_attempts"][0]["attempt_state"] == "rejected"
        assert not after.get("recoverable_attempt_ids")
    assert not blocked(x, gap) and len(calls) == 1
    assert x.read()["status"] == gap["status"]


def test_recovery_does_not_disclose_usage_after_context_change(x, monkeypatch):
    from vks_api import graph_review_binding

    args, gap, calls = crash_after_settlement(x, monkeypatch)
    attempt, = status(x, args)["recoverable_attempt_ids"]
    monkeypatch.setattr(graph_review_binding, "context_digest", lambda *_: "changed")
    state = status(x, args)
    assert not state.get("usage_attempts") and not state.get("recoverable_attempt_ids")
    assert x.review(**args, reconcile_attempt_id=attempt).status_code == 409
    assert len(calls) == 1 and blocked(x, gap)
