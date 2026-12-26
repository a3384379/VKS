from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Obj
from uuid import uuid4

import pytest
from vks_api import ai_gateway
from vks_api import graph_gap_review as gr
from vks_api import graph_review_dispatch as dsp
from vks_api import graph_review_resume as rr
from vks_api.association_inference import response_for

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_graph_review_dispatch import (
    ANSWER,
    WorkerExit,
    data,
    exit_worker,
    fixture,
    prepare,
)
from tests.versioning.test_review_resume_binding import interrupt

x, auto, materials, pilot, pytestmark = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
    fixtures.pytestmark,
)


def skip(*a, **kw):
    raise WorkerExit


def advance(m, hrs=2):
    for mod in [gr, rr, dsp]:
        m.setattr(
            mod,
            "datetime",
            Obj(fromisoformat=datetime.fromisoformat, now=lambda tz: datetime.now(UTC) + timedelta(hours=hrs)),
        )


def reject(c, b):
    return response_for({"decisions": []}, c["protocol"], (45, 60), ())


@pytest.mark.parametrize("mode", ["default", "explicit"])
def test_intent_older_than_billed(x, monkeypatch, mode):
    row = prepare(x, ANSWER)
    ids = [row["gap_id"]]
    a = {"operation_id": str(uuid4()), "gap_ids": [] if mode == "default" else ids}
    with monkeypatch.context() as m:
        m.setattr(gr, "_reassess", skip)
        exit_worker(x, a)
    calls = []

    def denied(c, b):
        calls.append(b)
        return reject(c, b)

    monkeypatch.setattr(ai_gateway, "request_model", denied)
    assert x.review(operation_id=str(uuid4()), gap_ids=ids).status_code == 422
    assert len(calls) == 1
    advance(monkeypatch)
    st = data(x.review(**a, status_only=True))["operation_status"]
    r = x.review(**a)
    assert len(calls) == 1 and r.status_code == 409
    assert st["next_action"] == "reload_scope"


def test_lease_after_mixed_terminal(x, monkeypatch):
    fixture.two(x)
    args = {"operation_id": str(uuid4()), "gap_ids": [g["gap_id"] for g in fixture.gaps(x)]}
    sent = []

    def mix(c, b):
        sent.append(1)
        return reject(c, b) if len(sent) == 1 else x.model(c, b)

    monkeypatch.setattr(ai_gateway, "request_model", mix)
    orig = gr._reassess

    def worker(*a):
        orig(*a)
        raise WorkerExit

    with monkeypatch.context() as m:
        m.setattr(gr, "_reassess", worker)
        exit_worker(x, args)
    advance(monkeypatch)
    st = data(x.review(**args, status_only=True))["operation_status"]
    assert st["status"] != "unconfirmed" and st["next_action"] != "reconcile_usage"


def test_paid_known_rejection_lease(x, monkeypatch):
    row = prepare(x, ANSWER)
    args = {"operation_id": str(uuid4()), "gap_ids": [row["gap_id"]]}
    monkeypatch.setattr(ai_gateway, "request_model", reject)
    orig = dsp.release_slot

    def worker(s, key):
        orig(s, key)
        raise WorkerExit

    with monkeypatch.context() as m:
        m.setattr(dsp, "release_slot", worker)
        exit_worker(x, args)
    advance(monkeypatch)
    st = data(x.review(**args, status_only=True))["operation_status"]
    assert st["status"] == "rejected"


def test_paid_cursor_after_pause(x, monkeypatch):
    row = prepare(x, ANSWER)
    args, tok = interrupt(x, monkeypatch, [row["gap_id"]])
    monkeypatch.setattr(ai_gateway, "request_model", reject)
    assert x.review(operation_id=str(uuid4()), gap_ids=args["gap_ids"]).status_code == 422
    st = data(x.review(**args, status_only=True))["operation_status"]
    r = x.review(**args, resume_token=tok)
    assert r.status_code == 409
    assert not st.get("resume_token") and st["next_action"] != "resume_unsent"


def test_same_question_still_written_after_policy_change(x, monkeypatch):
    row = prepare(x, ANSWER)
    args = {"operation_id": str(uuid4()), "gap_ids": [row["gap_id"]]}
    data(x.review(**args))
    st = data(x.review(**args, status_only=True))["operation_status"]
    assert st["effective_now"]
    from vks_api.ai_gateway import ModelPolicy

    with x.s.db() as s:
        p = s.query(ModelPolicy).filter_by(project_id=x.pid).one()
        p.settings = {**p.settings, "model_id": "changed-version"}
    result = data(x.review(**args, status_only=True))
    st = result["operation_status"]
    gap = result["modules"][0]["gaps"][0]
    assert gap["status"] == "已核实" and not st["policy_match"] and not st["effective_now"]


def test_frozen_queue_once(x):
    row = prepare(x, ANSWER)
    op = {"operation_id": str(uuid4()), "gap_ids": [row["gap_id"]]}

    def stage():
        return data(x.w.post(x.path + "plan", headers=x.h, json={**x.scope, **op}))["operation_status"]

    first = stage()
    assert first["resume_token"] == stage()["resume_token"] and not x.calls
    assert first["next_action"] == "resume_unsent"
    assert x.review(**op, resume_token=first["resume_token"]).is_success
    assert x.review(**op, resume_token=first["resume_token"]).status_code == 409
    assert len(x.calls) == 1


@pytest.mark.parametrize("backfill", [True, False])
def test_untracked_graph(x, backfill):
    from copy import deepcopy

    from vks_api.graph_review_maintenance import reconcile_reviews
    from vks_api.versioning.graphs import graph_read_root, update_graph_workspace
    from vks_api.versioning.state_tree import StateTree

    row = prepare(x, ANSWER)
    with x.s.db() as s:
        t = StateTree.for_read(x.s.objects, s)
        old = deepcopy(t.record(t.find(x.pid, graph_read_root(s, x.pid, None, x.aid), "graphs", "example")))
        old.pop("gap_ids")
        old.pop("previous_graph_ref", None)
        update_graph_workspace(x.s, s, x.pid, x.o.id, [old], kind="graph.gap_status")
    current = x.read()
    assert current["key"] == row["key"]
    if backfill:
        preview = reconcile_reviews(x.s, repair_identities=True)
        applied = reconcile_reviews(x.s, repair_identities=True, apply=True, expect_plan=preview["plan_digest"])
        assert applied["identities_repaired"] == 1
        assert not reconcile_reviews(x.s, repair_identities=True, apply=True).get("identities_repaired")
        assert current == x.read() and not x.calls
    args = {"operation_id": str(uuid4()), "gap_ids": [current["gap_id"]]}
    assert x.review(**args).is_success
    assert data(x.review(**args, status_only=True))["operation_status"]["result_persisted"]
    assert x.read()["gap_id"] == current["gap_id"] and len(x.calls) == 1
