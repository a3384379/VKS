"""A timed-out delivery is never part of the explicitly resumable batch suffix."""

from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import ai_gateway, model_recovery
from vks_api.graph_review_resume import recovery_status
from vks_api.models import Idempotency
from vks_api.service import DomainError

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_dispatch_interlock import background, blocked, review
from tests.versioning.test_gap_incremental import data, gaps, two
from tests.versioning.test_graph_review_dispatch import records
from tests.versioning.test_review_citations import evidence, model

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot
gap = fixtures.pytestmark


def timeout(*_):
    raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "timeout", 503, details={"failure_class": "timeout"})


def start(x, monkeypatch, *, correction=False):
    two(x)
    rows = gaps(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in rows]}
    with monkeypatch.context() as patch:
        patch.setattr(model_recovery, "BREAKERS", model_recovery.Breakers())
        if correction:
            model(patch, lambda item, n: [evidence("unknown")] if n == 1 else timeout())
        else:
            patch.setattr(ai_gateway, "request_model", timeout)
        result = data(x.review(**args))
    status = result["operation_status"]
    assert status["next_action"] == "reconcile_usage"
    assert not status.get("resume_token") and not status["safe_to_retry"]
    assert status["isolated_gap_ids"] == [rows[1]["gap_id"]]
    assert status["gap_blockers"] == {rows[0]["gap_id"]: "uncertain_send"}
    assert not x.calls and len(records(x, "attempt")) == (2 if correction else 1)
    return args, rows, status["isolated_resume_token"]


@gap
@pytest.mark.parametrize("correction", [False, True])
def test_timeout_stops_and_only_explicit_suffix_token_can_dispatch(x, monkeypatch, correction):
    args, rows, token = start(x, monkeypatch, correction=correction)
    first, other = rows
    for result in (x.review(**args), x.review(**args, status_only=True)):
        st = data(result)["operation_status"]
        assert st["isolated_resume_token"] == token and not st.get("resume_token")
    assert review(x, first).status_code == 409
    assert blocked(x, *rows) == {first["key"]: "uncertain_send"}
    with pytest.raises(DomainError):
        background(x, first)()
    assert x.review(**args, resume_token=str(uuid4())).status_code == 409
    assert not x.calls
    resumed = data(x.review(**args, resume_token=token))
    assert x.review(**args, resume_token=token).status_code == 409
    for result in (resumed, data(x.review(**args, status_only=True))):
        status = result["operation_status"]
        assert status["status"] == "unconfirmed" and status["next_action"] == "reconcile_usage"
        assert status["result_persisted"] and not status["safe_to_retry"] and not status["effective_now"]
        assert not status.get("isolated_resume_token") and not status.get("resume_token")
        receipts = {g["gap_id"]: g["review_receipt"] for g in result["modules"][0]["gaps"]}
        assert receipts[first["gap_id"]]["outcome"] == "unconfirmed"
        assert receipts[other["gap_id"]]["outcome"] == "written"
    assert [batch[0]["key"] for batch in x.calls] == [other["key"]]
    assert blocked(x, *rows) == {first["key"]: "uncertain_send"}
    attempts = records(x, "attempt")
    assert all(a["operation_id"] == args["operation_id"] for a in attempts)
    assert {a["generation"] for a in attempts} == {0, 1}


@gap
@pytest.mark.parametrize("origin", ["maintenance", "interactive"])
def test_mixed_batch_preflight_quarantines_known_question_only(x, monkeypatch, origin):
    two(x)
    first, other = gaps(x)
    with monkeypatch.context() as patch:
        patch.setattr(ai_gateway, "request_model", timeout)
        patch.setattr(model_recovery, "BREAKERS", model_recovery.Breakers())
        if origin == "maintenance":
            with pytest.raises(DomainError):
                background(x, first)()
        else:
            assert review(x, first).status_code == 503
    ids = [first["gap_id"], other["gap_id"]]
    status = data(x.review(operation_id=str(uuid4()), gap_ids=ids))["operation_status"]
    assert status["gap_blockers"] == {first["gap_id"]: "uncertain_send"}
    assert status["result_persisted"] and not status.get("resume_token")
    repeated = data(x.review(operation_id=str(uuid4()), gap_ids=ids))["operation_status"]
    assert repeated["status"] == "no_work" and repeated["next_action"] == "reconcile_usage"
    assert repeated["gap_blockers"] == {first["gap_id"]: "uncertain_send", other["gap_id"]: "already_evaluated"}
    assert [batch[0]["key"] for batch in x.calls] == [other["key"]]


@gap
def test_intervening_charge_fences_explicit_suffix(x, monkeypatch):
    args, rows, token = start(x, monkeypatch)
    background(x, rows[1])()
    status = data(x.review(**args, status_only=True))["operation_status"]
    assert status["next_action"] == "reconcile_usage" and not status.get("isolated_resume_token")
    assert x.review(**args, resume_token=token).status_code == 409
    assert len(x.calls) == 1


@gap
def test_unknown_scope_stops_all_sends(x):
    two(x)
    with x.s.db() as s:
        s.add(Idempotency(project_id=x.pid, actor_id=str(uuid4()), operation="evaluation.maintenance",
                          key=str(uuid4()), payload_hash="0" * 64,
                          response_json={"state": "unconfirmed", "phase": "original", "usage_id": str(uuid4())}))
    assert x.review(operation_id=str(uuid4()), gap_ids=[g["gap_id"] for g in gaps(x)]).status_code == 409
    assert not x.calls


@gap
def test_malformed_checkpoint_cannot_offer_unknown_input(x, monkeypatch):
    args, rows, token = start(x, monkeypatch)
    with x.s.db() as s:
        row = s.scalar(select(Idempotency).filter_by(operation="graph.gaps.review", key=args["operation_id"]))
        bad = row.response_json
        identity = rows[0]["gap_id"]
        bad["paused"]["remaining"][identity] = bad["bindings"][identity]["input_digest"]
        assert not recovery_status(bad)
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(row, "response_json")
    assert x.review(**args, resume_token=token).status_code == 409
    assert not x.calls


@gap
def test_reconciled_first_item_does_not_enable_implicit_suffix_retry(x, monkeypatch):
    from vks_api import graph_gap_review

    two(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in gaps(x)]}
    evaluate = graph_gap_review.evaluate_gap_materials

    def lost_after_recording(*a, **kw):
        evaluate(*a, **kw)
        timeout()

    with monkeypatch.context() as patch:
        patch.setattr(graph_gap_review, "evaluate_gap_materials", lost_after_recording)
        token = data(x.review(**args))["operation_status"]["isolated_resume_token"]
    status = data(x.review(**args, status_only=True))["operation_status"]
    attempt, = status["recoverable_attempt_ids"]
    result = data(x.review(**args, reconcile_attempt_id=attempt))["operation_status"]
    assert result["isolated_resume_token"] == token and not result.get("resume_token")
    assert len(x.calls) == 1
    data(x.review(**args, resume_token=token))
    status = data(x.review(**args, reconcile_attempt_id=attempt))["operation_status"]
    assert len(x.calls) == 2 and not status.get("resume_token")
    assert {entry["generation"] for entry in status["usage_attempts"]} == {0, 1}


@gap
def test_changed_suffix_does_not_reclassify_original_timeout(x, monkeypatch):
    from vks_api import graph_gap_review

    args, rows, token = start(x, monkeypatch)
    original = graph_gap_review.plan
    monkeypatch.setattr(graph_gap_review, "plan", lambda *a: {**original(*a), rows[1]["gap_id"]: "changed"})
    assert x.review(**args, resume_token=token).status_code == 412
    status = data(x.review(**args, status_only=True))["operation_status"]
    assert status["status"] == "unconfirmed" and status["next_action"] == "reconcile_usage"
    assert not status.get("isolated_resume_token") and not x.calls


@gap
def test_stopped_on_global_error_does_not_authorize_isolated_suffix(x, monkeypatch):
    two(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in gaps(x)]}

    def denied(*_):
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "credential", 503, details={"upstream_status": 401})

    monkeypatch.setattr(ai_gateway, "request_model", denied)
    status = data(x.review(**args))["operation_status"]
    assert not status.get("isolated_resume_token") and not status.get("resume_token")
    assert len(records(x, "attempt")) == 1


@gap
def test_implicit_plan_with_just_one_previously_unknown_question_does_not_block_other_graphs(x, monkeypatch):
    from tests.versioning.test_gap_acceptance import prepare
    from tests.versioning.test_gap_incremental import ANSWER

    row = prepare(x, ANSWER)
    monkeypatch.setattr(model_recovery, "BREAKERS", model_recovery.Breakers())
    monkeypatch.setattr(ai_gateway, "request_model", timeout)
    assert review(x, row).status_code == 503
    form = {**x.scope, "operation_id": str(uuid4()), "gap_ids": []}
    status = data(x.w.post(x.path + "plan", json=form, headers=x.h))["operation_status"]
    assert status["status"] == "no_work" and not status.get("resume_token")
    assert status["gap_blockers"] == {row["gap_id"]: "uncertain_send"}
    assert len(records(x, "attempt")) == 1


def test_partial_visibility_never_offers_the_full_isolated_ticket():
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from vks_api.graph_gap_review import attach_operation_status

    ids = ["one", "two"]
    row = SimpleNamespace(key=str(uuid4()), response_json={
        "scope": {"graph_key": "demo"}, "generation": 1, "isolate_unsent": True,
        "state": "unconfirmed", "reviews": {"other": {"outcome": "unconfirmed", "model_calls": 1}},
        "gap_blockers": {"other": "uncertain_send"},
        "bindings": {k: {"input_digest": k, "billing_cursor": None} for k in ids},
        "paused": {"version": 2, "token": str(uuid4()), "remaining": {k: k for k in ids},
                   "after": datetime.now(UTC).isoformat()},
    })
    view = SimpleNamespace()
    attach_operation_status(view, row, bindings={"one": {}})
    assert not view.operation_status.get("isolated_resume_token")
    assert not view.operation_status.get("resume_token")
    attach_operation_status(view, row, bindings=row.response_json["bindings"])
    assert view.operation_status["isolated_gap_ids"] == ids
