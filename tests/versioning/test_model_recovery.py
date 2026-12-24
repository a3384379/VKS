"""Only a positively unsent request can be resumed."""
import ssl
from types import SimpleNamespace
from uuid import uuid4

import pytest
from vks_api import ai_gateway
from vks_api import model_recovery as recovery

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_gap_incremental import ANSWER, data, gaps, two

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot
gap = fixtures.pytestmark


def outage():
    return ai_gateway.ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "断线", 503,
                                   details={"failure_class": "connect_timeout"}, retryable=True)


def test_half_open_is_exclusive_and_scoped(monkeypatch):
    now = [100]
    monkeypatch.setattr(recovery, "time", SimpleNamespace(monotonic=lambda: now[0]))
    breaker = recovery.Breakers()
    for _ in range(4):
        breaker.finish("a", *breaker.enter("a"), failed=True)
    with pytest.raises(ai_gateway.ModelNotSent):
        breaker.enter("a")
    breaker.enter("b")
    now[0] += recovery.COOLDOWN
    probe = breaker.enter("a")
    assert probe[1]
    with pytest.raises(ai_gateway.ModelNotSent):
        breaker.enter("a")
    breaker.finish("a", *probe)
    assert not breaker.enter("a")[1]
    assert not recovery.connection_failure(ssl.SSLCertVerificationError())[1]


def test_no_replay_after_dispatch(monkeypatch):
    attempts = []
    def send(*args):
        attempts.append(True)
        raise TimeoutError
    monkeypatch.setattr(ai_gateway, "request_model", send)
    with pytest.raises(TimeoutError):
        recovery.request_with_recovery("a", {}, {}, pytest.fail)
    assert attempts == [True]


@gap
def test_batch_resume_only_unsent_suffix(x, monkeypatch):
    two(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in gaps(x)]}
    original = ai_gateway.request_model
    attempts = []

    def send(*params):
        attempts.append(True)
        if len(attempts) in (1, 2, 4, 5, 6, 7):
            raise outage()
        return original(*params)

    monkeypatch.setattr(recovery, "time", SimpleNamespace(monotonic=lambda: 100, sleep=lambda _: None))
    monkeypatch.setattr(ai_gateway, "request_model", send)
    state = data(x.review(**args))["operation_status"]
    assert state["connection_attempts"] == 4 and state["result_persisted"]
    assert not state["safe_to_retry"] and len(x.calls) == 1
    resume = dict(args, resume_token=state["resume_token"])
    assert x.review(**resume).status_code == 503
    assert data(x.review(**args))["operation_status"]["resume_token"] == state["resume_token"]
    from datetime import UTC, datetime, timedelta

    from vks_api import graph_review_resume

    monkeypatch.setattr(graph_review_resume, "datetime", SimpleNamespace(
        fromisoformat=datetime.fromisoformat, now=lambda tz: datetime.now(UTC) + timedelta(minutes=1)))
    monkeypatch.setattr(recovery, "BREAKERS", recovery.Breakers())
    data(x.review(**resume))
    assert x.review(**resume).status_code == 409
    data(x.review(**args))
    assert len(x.calls) == 2 and len(attempts) == 8


@gap
def test_resume_refuses_changed_inputs(x, monkeypatch):
    row = prepare(x, ANSWER)
    args = {"operation_id": str(uuid4()), "gap_ids": [row["gap_id"]]}
    def send(*params):
        raise outage()
    monkeypatch.setattr(recovery, "COOLDOWN", 0)
    monkeypatch.setattr(recovery, "time", SimpleNamespace(monotonic=lambda: 100, sleep=lambda _: None))
    monkeypatch.setattr(ai_gateway, "request_model", send)
    assert x.review(**args).status_code == 503
    status = data(x.review(**args, status_only=True))["operation_status"]
    x.change(x.snapshot("before"), lambda graph: graph.update(title="新标题"))
    monkeypatch.setattr(ai_gateway, "request_model", pytest.fail)
    assert x.review(**args, resume_token=status["resume_token"]).status_code == 412


def test_failed_responses_trip_breaker_without_replaying(monkeypatch):
    from vks_api.service import DomainError

    posts = []

    def send(*args):
        posts.append(True)
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "busy", 503,
                          details={"upstream_status": 503}, retryable=True)

    monkeypatch.setattr(recovery, "BREAKERS", recovery.Breakers())
    monkeypatch.setattr(ai_gateway, "request_model", send)
    for _ in range(4):
        with pytest.raises(DomainError) as error:
            recovery.request_with_recovery("p", {}, {}, pytest.fail)
        assert error.value.details["upstream_status"] == 503
    with pytest.raises(ai_gateway.ModelNotSent) as error:
        recovery.request_with_recovery("p", {}, {}, pytest.fail)
    assert error.value.details["failure_class"] == "circuit_open"
    assert len(posts) == 4


@gap
def test_rejection_diagnostics_survive_batch_replay(x, monkeypatch):
    from tests.versioning.test_review_citations import evidence, model

    two(x)
    quote = "系统将仓库库存和出库记录写入物流台账。"
    ref, _ = x.add_doc(quote)

    def edit(graph):
        graph["evidence"].append(ref)
        for gap in graph["gaps"]:
            gap["evidence_keys"].append(ref["key"])

    x.change(x.snapshot("extra evidence"), edit)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in gaps(x)]}
    calls = model(monkeypatch, lambda item, n: [evidence(r["id"]) for r in item["focus"] if r["quote"] == quote])
    result = data(x.review(**args))
    rows = result["modules"][0]["gaps"]
    assert len(calls) == 2
    diagnostics = result["operation_status"]["citation_diagnostics"]
    assert diagnostics
    for row in rows:
        if row["gap_id"] in diagnostics:
            failure = diagnostics[row["gap_id"]]
            assert failure["citation_issue"] == "insufficient_support"
            assert failure["selected_references"][0]["evidence"].startswith("E")
            assert failure["selected_references"][0]["chapter"].startswith("C")
    assert data(x.review(**args, status_only=True))["operation_status"]["citation_diagnostics"] == diagnostics
    assert data(x.review(**args))["operation_status"]["citation_diagnostics"] == diagnostics
    assert len(calls) == 2


@gap
def test_resume_quarantines_changed_question_without_resending(x, monkeypatch):
    from vks_api import graph_gap_review as review

    two(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in gaps(x)]}
    original = ai_gateway.request_model
    monkeypatch.setattr(recovery, "COOLDOWN", 0)
    monkeypatch.setattr(recovery, "time", SimpleNamespace(monotonic=lambda: 100, sleep=lambda _: None))
    monkeypatch.setattr(ai_gateway, "request_model", lambda *_: (_ for _ in ()).throw(outage()))
    pause = data(x.review(**args))["operation_status"]
    assert not x.calls and pause["resume_token"]
    monkeypatch.setattr(ai_gateway, "request_model", original)
    monkeypatch.setattr(recovery, "BREAKERS", recovery.Breakers())
    plan = review.plan
    first, second = args["gap_ids"]
    monkeypatch.setattr(review, "plan", lambda *a: {**plan(*a), first: "changed"})
    result = data(x.review(**args, resume_token=pause["resume_token"]))
    rows = {r["gap_id"]: r for r in result["modules"][0]["gaps"]}
    assert rows[first]["review_notice"] and rows[second]["review_receipt"]["outcome"] == "written"
    for view in [result, data(x.review(**args, status_only=True)), data(x.review(**args))]:
        assert view["operation_status"]["gap_blockers"] == {first: "inputs_changed"}
        assert not view["operation_status"]["safe_to_retry"]
    assert len(x.calls) == 1


@gap
def test_unsent_correction_pauses_only_later_questions(x, monkeypatch):
    from tests.versioning.test_review_citations import model, evidence

    two(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in gaps(x)]}
    accepted = []
    original = ai_gateway.request_model

    def wrong(item, n):
        if n > 1:
            raise outage()
        accepted.append(item["key"])
        return [evidence("unknown")]

    model(monkeypatch, wrong)
    monkeypatch.setattr(recovery, "time", SimpleNamespace(monotonic=lambda: 100, sleep=lambda _: None))
    monkeypatch.setattr(recovery, "COOLDOWN", 0)
    paused = data(x.review(**args))
    rows = paused["modules"][0]["gaps"]
    failed = next(row for row in rows if row.get("review_receipt"))
    assert failed["review_receipt"]["model_calls"] == 1
    assert failed["review_receipt"]["outcome"] == "rejected"
    status = paused["operation_status"]
    assert set(status["resume_gap_ids"]) == set(args["gap_ids"]) - {failed["gap_id"]}
    monkeypatch.setattr(recovery, "BREAKERS", recovery.Breakers())
    monkeypatch.setattr(ai_gateway, "request_model", original)
    data(x.review(**args, resume_token=status["resume_token"]))
    assert len(x.calls) == 1 and x.calls[0][0]["key"] != accepted[0]
    assert data(x.review(**args, status_only=True))["operation_status"]["gap_blockers"][failed["gap_id"]]
