"""Exercise the shared delivery barrier with isolated HTTP and model fixtures."""

from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.business_graph_gap_ai import evaluate_gap_materials, gap_model_config
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_gap_review import GapReview, prepare
from vks_api.graph_review_dispatch import billing_cursors
from vks_api.graph_review_maintenance import _busy
from vks_api.models import Idempotency
from vks_api.service import DomainError, canonical, sha

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_acceptance import prepare as with_evidence
from tests.versioning.test_gap_incremental import ANSWER, data
from tests.versioning.test_review_citations import evidence, focused, model

x, auto, materials, pilot, pytestmark = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark


def background(x, gap, *, slot_only=False):
    graph, key, identity = x.scope["graph_key"], gap["key"], gap["gap_id"]
    config = gap_model_config(x.s, x.o, x.pid)
    form = GapReview(**x.scope, gap_ids=[identity])
    with x.s.db() as s:
        item = prepare(BusinessGraphService(x.s), s, x.o, x.pid, form, config)[2][key]
        cursor = billing_cursors(s, x.pid, graph, [identity])[identity]

    def send(*, binding="binding", subject=x.aid):
        context = ("maintenance", [subject, graph, key], binding, sha(canonical([graph, identity])))
        return evaluate_gap_materials(
            x.s, x.o, x.pid, [item], structured=True, expected_config=config,
            dispatch_context=context if slot_only else (*context, identity, cursor),
        )

    return send


def review(x, gap):
    return x.review(operation_id=str(uuid4()), gap_ids=[gap["gap_id"]])


def blocked(x, *gaps):
    with x.s.db() as s:
        return _busy(s, x.pid, {"graph_key": x.scope["graph_key"], "gap_ids": {
            gap["key"]: gap["gap_id"] for gap in gaps
        }})


@pytest.mark.parametrize("origin", ["review", "maintenance"])
def test_unknown_survives_new_release_and_changed_evidence(x, monkeypatch, origin):
    gap = with_evidence(x, ANSWER)
    calls = []

    def timeout(*args):
        calls.append(True)
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "timeout", 503)

    monkeypatch.setattr(ai_gateway, "request_model", timeout)
    if origin == "review":
        assert review(x, gap).status_code == 503
    else:
        with pytest.raises(DomainError, match="timeout"):
            background(x, gap)()

    def change(graph):
        step = next(row for row in graph["steps"] if row["key"] == "secret_step")
        step["action"] = "重新核对交易结果并回查原单"

    x.change(x.snapshot("after-timeout"), change)
    current = x.read()
    assert current["gap_id"] == gap["gap_id"]
    assert blocked(x, current) == {current["key"]: "uncertain_send"}
    assert review(x, current).status_code == 409
    with pytest.raises(DomainError, match="未重复发送"):
        background(x, current)(subject=str(uuid4()))
    assert len(calls) == 1


@pytest.mark.parametrize("operation", ["graph.gaps.review", "evaluation.maintenance", "graph.gaps.inflight"])
def test_legacy_barriers_apply_to_both_senders_and_recovery(x, operation):
    fixtures.two(x)
    gap, other = fixtures.gaps(x)
    key = str(uuid4())
    if operation == "graph.gaps.review":
        checkpoint = {"reviews": {gap["gap_id"]: {"model_calls": 1, "outcome": "not_sent"}}}
    elif operation == "graph.gaps.inflight":
        key = sha(canonical([x.scope["graph_key"], gap["key"]]))
        checkpoint = {"state": "unconfirmed", "attempt": 1}
    else:
        checkpoint = {"state": "response_unavailable", "phase": "original", "usage_id": str(uuid4())}
    with x.s.db() as s:
        s.add(Idempotency(project_id=x.pid, actor_id=str(uuid4()), operation=operation,
                          key=key, payload_hash="0" * 64, response_json=checkpoint))
    assert review(x, gap).status_code == 409
    with pytest.raises(DomainError, match="未重复发送"):
        background(x, gap)()
    assert not x.calls
    held = blocked(x, gap, other)
    if operation == "evaluation.maintenance":
        # There is no graph identifier or reversible subject in this old format.
        assert set(held) == {gap["key"], other["key"]}
    else:
        assert set(held) == {gap["key"]}
        background(x, other)()
        assert len(x.calls) == 1


def test_interactive_charge_between_lookup_and_reservation_rolls_back_budget(x, monkeypatch):
    from vks_api.evaluation_dispatch import EvaluationDispatch

    gap = with_evidence(x, ANSWER)
    lookup = EvaluationDispatch.lookup

    def interleave(guard):
        result = lookup(guard)
        assert result is None
        assert review(x, gap).status_code == 200
        return result

    monkeypatch.setattr(EvaluationDispatch, "lookup", interleave)
    with pytest.raises(DomainError, match="未重复发送"):
        background(x, gap)()
    assert len(x.calls) == 1
    with x.s.db() as s:
        assert s.query(ai_gateway.ModelUsage).filter_by(project_id=x.pid).count() == 1
        assert not s.scalar(select(Idempotency).filter_by(project_id=x.pid, operation="evaluation.maintenance"))


@pytest.mark.parametrize("correct", [False, True])
def test_paid_background_result_invalidates_queued_review_and_replays(x, monkeypatch, correct):
    gap = with_evidence(x, ANSWER)
    op = {"operation_id": str(uuid4()), "gap_ids": [gap["gap_id"]]}
    token = data(x.w.post(x.path + "plan", headers=x.h, json={**x.scope, **op}))["operation_status"]["resume_token"]
    calls = model(monkeypatch, lambda item, n: [evidence("E1", "偏" * 425)] if correct and n == 1 else focused(item))
    send = background(x, gap)
    first = send()
    assert send()[gap["key"]]["quotes"] == first[gap["key"]]["quotes"]
    assert len(calls) == 1 + int(correct)
    assert not data(x.review(**op, status_only=True))["operation_status"].get("resume_token")
    assert x.review(**op, resume_token=token).status_code == 409
    with pytest.raises(DomainError, match="未重复发送"):
        background(x, gap)(binding="different", subject=str(uuid4()))
    assert len(calls) == 1 + int(correct)


def test_confirmed_not_sent_preserves_interactive_plan(x, monkeypatch):
    gap = with_evidence(x, ANSWER)
    op = {"operation_id": str(uuid4()), "gap_ids": [gap["gap_id"]]}
    token = data(x.w.post(x.path + "plan", headers=x.h, json={**x.scope, **op}))["operation_status"]["resume_token"]

    def not_sent(*args):
        raise ai_gateway.ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "not sent", 503)

    with monkeypatch.context() as patch:
        patch.setattr(ai_gateway, "request_model", not_sent)
        with pytest.raises(ai_gateway.ModelNotSent):
            background(x, gap)()
    assert not blocked(x, gap)
    assert x.review(**op, resume_token=token).status_code == 200 and len(x.calls) == 1


def test_missing_index_cannot_rebill(x):
    gap = with_evidence(x, ANSWER)
    background(x, gap)()
    with x.s.db() as s:
        s.delete(s.query(Idempotency).filter_by(project_id=x.pid, operation="evaluation.maintenance.result").one())
    with pytest.raises(DomainError, match="未重复发送"):
        background(x, gap)()
    assert len(x.calls) == 1


def test_unknown_maintenance_blocks_existing_queue_token(x, monkeypatch):
    gap = with_evidence(x, ANSWER)
    op = {"operation_id": str(uuid4()), "gap_ids": [gap["gap_id"]]}
    token = data(x.w.post(x.path + "plan", headers=x.h, json={**x.scope, **op}))["operation_status"]["resume_token"]

    def timeout(*args):
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "timeout", 503)

    with monkeypatch.context() as patch:
        patch.setattr(ai_gateway, "request_model", timeout)
        with pytest.raises(DomainError, match="timeout"):
            background(x, gap)()
    status = data(x.review(**op, status_only=True))["operation_status"]
    assert status["next_action"] == "reconcile_usage" and not status.get("resume_token")
    assert not status["safe_to_retry"] and not status["resume_gap_ids"]
    assert x.review(**op, resume_token=token).status_code == 409 and not x.calls


@pytest.mark.parametrize("slot_only", [True, False])
def test_background_reverse_check_uses_its_own_original_cursor(x, monkeypatch, slot_only):
    from vks_api.association_inference import response_for

    gap = with_evidence(x, ANSWER)
    calls = []

    def respond(config, body):
        calls.append(body)
        if len(calls) == 1:
            result = {"key": gap["key"], "answerability": "insufficient",
                      "reason": "没有渠道流水号回查原单的说明", "supports": []}
            return response_for({"decisions": [result]}, config["protocol"], (40, 55), ())
        assert "反向核对" in body["input"][0]["content"]
        return x.model(config, body)

    monkeypatch.setattr(ai_gateway, "request_model", respond)
    for _ in range(2):
        assert background(x, gap, slot_only=slot_only)()[gap["key"]]["answerability"] == "answerable"
    assert len(calls) == 2


def test_maintenance_executor_reuses_charge_after_new_snapshot(x):
    from types import SimpleNamespace

    from vks_api.knowledge_maintenance_run import MaintenanceExecutor, graph_question, resolve_scope

    gap = with_evidence(x, ANSWER)
    graph = x.scope["graph_key"]
    cfg = SimpleNamespace(actions={"collect_evidence", "reevaluate"},
                          conditions=SimpleNamespace(assessment_origin={"service_model"}))
    origin = {"rule_id": str(uuid4()), "rule_version": 1, "root_event_id": str(uuid4()),
              "origin_run_id": str(uuid4()), "input_fingerprint": "1" * 64}
    for name in ("first", "same-graph"):
        release = x.snapshot(name)
        with x.s.db() as s:
            _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})
            current, _ = graph_question(x.s, s, x.o, x.pid, release, graph, gap["key"])
        worker = MaintenanceExecutor(x.s, str(uuid4()), 1)
        worker.refresh_sources = True
        run = SimpleNamespace(id=origin["origin_run_id"], checkpoint_json={"evaluation_calls": {}})
        worker._fence = lambda s, lock=False, run=run: (None, run, x.o, cfg)
        worker._claim_model = lambda *args: True
        worker._record_step = lambda *args, **kwargs: None
        saved = worker._assessment(x.pid, x.aid, x.o, cfg, scope, {}, origin, (release, graph, current))
        assert saved and saved["answerability"] == "answerable"
        with x.s.db() as s:
            cursor = billing_cursors(s, x.pid, graph, [gap["gap_id"]])[gap["gap_id"]]
            receipt = s.query(Idempotency).filter_by(project_id=x.pid, operation="evaluation.maintenance.result").one()
            assert cursor == receipt.id
        if name == "first":
            # A document-only rule must not send or silently discard a proven result.
            worker.refresh_sources = False
            cfg.actions = {"prepare_document_changes"}
            replay = worker._assessment(x.pid, x.aid, x.o, cfg, scope, {}, origin, (release, graph, current))
            assert replay["assessment_id"] == saved["assessment_id"]
            cfg.actions = {"collect_evidence", "reevaluate"}
            original = saved["assessment_id"]
        else:
            assert saved["assessment_id"] == original
    assert len(x.calls) == 1
