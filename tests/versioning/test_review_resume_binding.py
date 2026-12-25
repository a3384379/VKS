"""A review token authorizes only the original unsent questions and inputs."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from vks_api import ai_gateway, graph_review_resume, model_recovery
from vks_api.graph_gap_review import ReviewRun
from vks_api.models import Idempotency
from vks_api.service import DomainError

from tests.interactive.test_business_graph_authoring import authoring
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_gap_incremental import ANSWER, data, gaps, overview, two
from tests.versioning.test_model_recovery import outage

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot


def interrupt(x, monkeypatch, ids):
    args = {"operation_id": str(uuid4()), "gap_ids": ids}

    def fail(*_):
        raise outage()

    with monkeypatch.context() as m:
        m.setattr(model_recovery, "time", SimpleNamespace(monotonic=lambda: 100, sleep=lambda _: None))
        m.setattr(model_recovery, "COOLDOWN", 0)
        m.setattr(model_recovery, "BREAKERS", model_recovery.Breakers())
        m.setattr(ai_gateway, "request_model", fail)
        response = x.review(**args)
        assert response.status_code == (503 if len(ids) == 1 else 200)
        state = data(x.review(**args, status_only=True))["operation_status"]
    assert not state["safe_to_retry"] and set(state["resume_gap_ids"]) == set(ids)
    assert not x.calls
    return args, state["resume_token"]


@fixtures.pytestmark
def test_resume_ignores_only_equivalent_cache_and_progress(x, monkeypatch):
    row = prepare(x, ANSWER)
    args, token = interrupt(x, monkeypatch, [row["gap_id"]])
    rid = x.snapshot("paused")
    x.change(rid, lambda graph: graph["gaps"][0].update(progress_note="已核对"))
    data(x.review(**args, resume_token=token))
    assert x.review(**args, resume_token=token).status_code == 409
    status = data(x.review(**args, status_only=True))["operation_status"]
    assert status["effective_now"] and status["result_persisted"] and len(x.calls) == 1


@fixtures.pytestmark
def test_missing_question_in_resume_is_not_a_wildcard(x, monkeypatch):
    two(x)
    args, token = interrupt(x, monkeypatch, [g["gap_id"] for g in gaps(x)])
    x.change(x.snapshot("paused"), lambda graph: graph["gaps"].pop())
    deleted, = set(args["gap_ids"]) - {g["gap_id"] for g in gaps(x)}
    response = x.review(**args, resume_token=token)
    data(response)
    assert deleted not in response.text and len(x.calls) == 1
    query = x.review(**args, status_only=True)
    assert data(query)["operation_status"]["result_persisted"] and deleted not in query.text


@fixtures.pytestmark
def test_operation_history_not_attached_after_question_change(x, monkeypatch):
    from vks_api import graph_gap_review

    row = prepare(x, ANSWER)
    operation = {"operation_id": str(uuid4())}
    args = {**operation, "gap_ids": [row["gap_id"]]}
    data(x.review(**args))
    assert x.review(**args, status_only=True, graph_key="another").status_code == 404
    assert x.review(**args, status_only=True, analysis_set_id=str(uuid4())).status_code == 404
    assert x.review(**operation, status_only=True, gap_ids=["a" * 64]).status_code == 404
    assert data(x.review(**operation, status_only=True))["operation_status"]["effective_now"]
    original = graph_gap_review.prepare

    def changed_revision(*pos, **kwargs):
        current = original(*pos, **kwargs)
        index = current[3][row["key"]]
        key = next(iter(index.revisions))
        index.revisions[key] = (str(uuid4()), str(uuid4()))
        return current

    with monkeypatch.context() as m:
        m.setattr(graph_gap_review, "prepare", changed_revision)
        lookup = data(x.review(**operation, status_only=True))
        assert not lookup["operation_status"]["effective_now"]
        assert "review_receipt" not in lookup["modules"][0]["gaps"][0]

    rid = overview(x)["source_release_id"]
    ctx = authoring(x.p, x.h, rid)
    data(x.w.put(x.p["prefix"] + "/example/authoring", headers=x.h, json={
        "release_id": rid, "base_graph_version": ctx["graph_version"],
        "patch": {"gap_edits": {row["gap_id"]: {"question": "回查失败后如何通知用户？"}}},
    }))
    for reply in [x.review(**args), x.review(**operation, status_only=True)]:
        result = data(reply)
        status = result["operation_status"]
        assert status["result_persisted"] and not status["effective_now"]
        assert status["next_action"] == "inspect_history"
        gap = result["modules"][0]["gaps"][0]
        assert gap["gap_id"] == row["gap_id"] and gap["key"] != row["key"]
        assert "review_receipt" not in gap
    assert len(x.calls) == 1


@fixtures.pytestmark
def test_interrupted_claim_keeps_only_unsent_plan(x, monkeypatch):
    row = prepare(x, ANSWER)
    args, token = interrupt(x, monkeypatch, [row["gap_id"]])
    # Simulate a process exit after claiming and committing, before dispatch.
    with x.s.db() as s:
        entry = s.query(Idempotency).filter_by(operation="graph.gaps.review", key=args["operation_id"]).one()
        graph_review_resume.claim(entry, token)
        old = ReviewRun(args["operation_id"])
        old.generation = entry.response_json["generation"]
    assert x.review(**args, resume_token=token).status_code == 409
    assert "resume_token" not in data(x.review(**args, status_only=True))["operation_status"]
    monkeypatch.setattr(graph_review_resume, "datetime", SimpleNamespace(
        fromisoformat=datetime.fromisoformat, now=lambda tz: datetime.now(UTC) + timedelta(hours=2)))
    status = data(x.review(**args, status_only=True))["operation_status"]
    assert status["resume_token"] != token and status["next_action"] == "resume_unsent"
    data(x.review(**args, resume_token=status["resume_token"]))
    assert len(x.calls) == 1
    with x.s.db() as s:
        entry = s.query(Idempotency).filter_by(operation="graph.gaps.review", key=args["operation_id"]).one()
        with pytest.raises(DomainError):
            old.ensure_owner(entry)


def test_no_lease_recovery_for_unconfirmed_dispatch():
    lease = graph_review_resume.lease({"pending": "a", "sent": "b"})
    lease["after"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    record = {"state": "running", "lease": lease,
              "reviews": {"sent": {"outcome": "unconfirmed", "model_calls": 1}}}
    assert not graph_review_resume.recovery_status(record)
    record["reviews"]["sent"]["outcome"] = "written"
    assert graph_review_resume.resumable(record)["remaining"] == {"pending": "a"}


@fixtures.pytestmark
def test_recovered_before_resume_is_not_a_second_write(x, monkeypatch):
    from vks_api import graph_gap_review
    from vks_api.graph_review_maintenance import reconcile_reviews

    from tests.versioning.test_graph_review_recovery import lose_decision

    two(x)
    first = prepare(x, ANSWER)
    data(x.review(operation_id=str(uuid4()), gap_ids=[first["gap_id"]]))
    assert x.read()["status"] == "已核实"
    lose_decision(x, first["key"])
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in gaps(x)]}
    calls = len(x.calls)

    def stop_before_evaluation(*unused):
        error = outage()
        error.details["retry_after_seconds"] = 0
        raise error

    with monkeypatch.context() as m:
        m.setattr(graph_gap_review, "_evaluate_one", stop_before_evaluation)
        token = data(x.review(**args))["operation_status"]["resume_token"]
    assert reconcile_reviews(x.s, apply=True)["restored"] == 1
    assert len(x.calls) == calls
    response = data(x.review(**args, resume_token=token))
    for view in (response, data(x.review(**args, status_only=True))):
        assert view["operation_status"]["item_outcomes"] == {first["gap_id"]: "satisfied_by_restore"}
        restored = next(g for g in view["modules"][0]["gaps"] if g["gap_id"] == first["gap_id"])
        assert restored["status"] == "已核实" and "review_receipt" not in restored
    assert len(x.calls) == calls + 1 and x.calls[-1][0]["key"] != first["key"]
