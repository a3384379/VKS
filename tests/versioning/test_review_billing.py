"""Paid model responses, private result reuse and durable batch exclusions."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.association_inference import response_for
from vks_api.business_graph_gap_ai import evaluate_gap_materials, gap_model_config
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_gap_review import GapReview, prepare
from vks_api.graph_review_dispatch import billing_cursors
from vks_api.knowledge_maintenance_run import MaintenanceExecutor, graph_question, resolve_scope
from vks_api.models import Idempotency
from vks_api.service import DomainError, canonical, sha

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_dispatch_interlock import background, review
from tests.versioning.test_gap_acceptance import prepare as with_evidence
from tests.versioning.test_gap_incremental import ANSWER, data
from tests.versioning.test_review_citations import evidence, focused, model

x, auto, materials, pilot, pytestmark = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark


def amounts(x, failed=0):
    with x.s.db() as s:
        charges = s.query(ai_gateway.ModelUsage).filter_by(project_id=x.pid).all()
        assert sorted(r.state for r in charges) == ["failed"] * failed + ["succeeded"] * (len(charges) - failed)
        ledger = s.query(ai_gateway.ModelLedger).filter_by(project_id=x.pid).one()
        assert ledger.reserved_tokens == ledger.reserved_cost_micro == 0
        assert ledger.spent_tokens == sum(r.input_tokens + r.output_tokens for r in charges)
        assert ledger.spent_cost_micro == sum(r.cost_micro for r in charges)
        return len(charges), ledger.spent_tokens


@pytest.mark.parametrize("origin", ["maintenance", "review"])
def test_paid_unknown_suppresses_implicit_batch_and_background_but_not_named_review(x, monkeypatch, origin):
    gap = with_evidence(x, ANSWER)
    calls = []

    def unknown(config, body):
        item, = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(item)
        result = {"key": item["key"], "answerability": "unknown", "reason": "需核对现场条件。", "supports": []}
        return response_for({"decisions": [result]}, config["protocol"], (40, 55), ())

    monkeypatch.setattr(ai_gateway, "request_model", unknown)
    if origin == "maintenance":
        background(x, gap)()
    else:
        data(review(x, gap))
    assert amounts(x) == (1, 95)
    x.snapshot("unrelated-save")
    with pytest.raises(DomainError, match="未重复发送"):
        background(x, gap)(binding="changed-source", subject=str(uuid4()))
    operation = str(uuid4())
    for result in (x.review(operation_id=operation), x.review(operation_id=operation, status_only=True)):
        body = data(result)
        status = body["operation_status"]
        assert status["gap_blockers"][gap["gap_id"]] == "already_evaluated"
        assert status["next_action"] == "inspect_history" and not status.get("resume_token")
        assert not status["safe_to_retry"] and not status["model_request_sent"]
        assert "未重复调用" in body["modules"][0]["gaps"][0]["review_notice"]
    assert len(calls) == 1 and amounts(x) == (1, 95)
    data(review(x, gap))
    assert len(calls) == 2 and amounts(x) == (2, 190)


def test_background_delivery_ignores_order_aliases_and_packaging_only_for_cost(x):
    gap = with_evidence(x, ANSWER)
    graph, key, identity = x.scope["graph_key"], gap["key"], gap["gap_id"]
    with x.s.db() as s:
        item = prepare(BusinessGraphService(x.s), s, x.o, x.pid, GapReview(**x.scope, gap_ids=[identity]),
                       gap_model_config(x.s, x.o, x.pid))[2][key]

    def send(material, binding):
        with x.s.db() as s:
            cursor = billing_cursors(s, x.pid, graph, [identity])[identity]
        return evaluate_gap_materials(
            x.s, x.o, x.pid, [material], structured=True, dispatch_context=(
                "maintenance", [x.aid, graph, key], binding, sha(canonical([graph, identity])), identity, cursor,
            ),
        )

    original = dict(item, key="q1", excerpts=[*item["excerpts"], "旧的对照材料。"])
    assert send(original, "A")["q1"]["answerability"] == "answerable"
    count = len(original["excerpts"])
    shuffled = dict(original, key=key, excerpts=[t.rstrip("\r\n") + "\r\n" for t in reversed(original["excerpts"])],
                    focus=[dict(f, chapter=f'C{count + 1 - int(f["chapter"][1:])}') for f in original["focus"]])
    with pytest.raises(DomainError, match="未重复发送"):
        send(shuffled, "B")
    assert amounts(x) == (1, 105)
    expanded = dict(original, excerpts=[*original["excerpts"], "新增业务规则和适用条件。"])
    assert send(expanded, "C")["q1"]["answerability"] == "answerable"
    # Old private bytes may still exist, but cannot take precedence over C.
    with pytest.raises(DomainError, match="未重复发送"):
        send(original, "A")
    assert len(x.calls) == 2 and amounts(x) == (2, 210)


def test_implicit_plan_excludes_paid_questions_before_leasing_and_resumes_only_remainder(x):
    fixtures.two(x)
    first, second = fixtures.gaps(x)
    background(x, first)()
    op = {"operation_id": str(uuid4())}
    status = data(x.w.post(x.path + "plan", headers=x.h, json={**x.scope, **op}))["operation_status"]
    assert status["resume_gap_ids"] == [second["gap_id"]]
    assert status["gap_blockers"][first["gap_id"]] == "already_evaluated"
    data(x.review(**op, resume_token=status["resume_token"]))
    assert [batch[0]["key"] for batch in x.calls] == [first["key"], second["key"]]
    assert amounts(x) == (2, 210)


@pytest.mark.parametrize("limit", [1, 2])
def test_correction_charges_its_own_maintenance_budget_and_cache_replay_is_free(x, monkeypatch, limit):
    from vks_api import knowledge_maintenance_run

    gap = with_evidence(x, ANSWER)
    calls = model(monkeypatch, lambda item, n: [evidence("E1", "偏" * 425)] if n == 1 else focused(item))
    graph = x.scope["graph_key"]
    release = x.snapshot("start")
    cfg = SimpleNamespace(actions={"collect_evidence", "reevaluate"}, limits=SimpleNamespace(max_model_calls=limit),
                          conditions=SimpleNamespace(assessment_origin={"service_model"}))
    origin = {"rule_id": str(uuid4()), "rule_version": 1, "root_event_id": str(uuid4()),
              "origin_run_id": str(uuid4()), "input_fingerprint": "1" * 64}
    with x.s.db() as s:
        _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})
        current, _ = graph_question(x.s, s, x.o, x.pid, release, graph, gap["key"])
    run = SimpleNamespace(id=origin["origin_run_id"], checkpoint_json={})
    worker = MaintenanceExecutor(x.s, str(uuid4()), 1)
    worker.refresh_sources = True
    worker._fence = lambda s, lock=False: (SimpleNamespace(), run, x.o, cfg)
    monkeypatch.setattr(knowledge_maintenance_run, "_root_budget",
                        lambda s, row, key, cap, amount: row.checkpoint_json.get(key, 0) + amount <= cap)

    def assess():
        return worker._assessment(x.pid, x.aid, x.o, cfg, scope, {}, origin, (release, graph, current))

    original = knowledge_maintenance_run.save_assessment
    if limit == 2:
        # Simulate a restart after the private receipt commit, before the assessment.
        def crash(*args, **kwargs):
            raise RuntimeError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(knowledge_maintenance_run, "save_assessment", crash)
            with pytest.raises(RuntimeError, match="interrupted"):
                assess()
        assert original is knowledge_maintenance_run.save_assessment
    else:
        assert assess() is None
    assert len(calls) == run.checkpoint_json["model_calls"] == limit
    assert amounts(x, failed=1) == (limit, 95 * limit)
    run.checkpoint_json = {}
    saved = assess()
    assert saved["answerability"] == "answerable"
    assert run.checkpoint_json.get("model_calls", 0) == 2 - limit
    with x.s.db() as s:
        rows = list(s.scalars(select(Idempotency).filter_by(project_id=x.pid, operation="evaluation.maintenance.result")))
        assert {r.response_json["phase"] for r in rows} == {"original", "correction"}
    assert len(calls) == 2 and amounts(x, failed=1) == (2, 190)


def test_queue_with_only_duplicates_is_complete_without_consumable_intent(x):
    gap = with_evidence(x, ANSWER)
    background(x, gap)()
    operation = str(uuid4())
    for _ in range(2):
        body = data(x.w.post(x.path + "plan", headers=x.h, json={**x.scope, "operation_id": operation}))
        status = body["operation_status"]
        assert status["status"] == "no_work" and status["scope_match"]
        assert status["gap_blockers"] == {gap["gap_id"]: "already_evaluated"}
        assert not status.get("resume_token") and not status["safe_to_retry"]
    assert len(x.calls) == 1 and amounts(x) == (1, 105)


def test_rejected_correction_is_not_sent_again_by_an_implicit_batch(x, monkeypatch):
    gap = with_evidence(x, ANSWER)
    calls = model(monkeypatch, lambda item, n: [evidence("E999")])
    assert x.review(operation_id=str(uuid4())).status_code == 422
    status = data(x.review(operation_id=str(uuid4())))["operation_status"]
    assert status["status"] == "no_work" and status["gap_blockers"] == {gap["gap_id"]: "already_evaluated"}
    with pytest.raises(DomainError, match="未重复发送"):
        background(x, gap)()
    assert len(calls) == 2 and amounts(x, failed=2) == (2, 190)


def test_pre_signature_maintenance_delivery_blocks_implicit_review_only_for_same_question(x):
    gap = with_evidence(x, ANSWER)
    background(x, gap, slot_only=True)()
    with x.s.db() as s:
        old = s.query(Idempotency).filter_by(project_id=x.pid, operation="evaluation.maintenance").one()
        assert "signature" not in old.response_json and old.response_json["state"] == "recorded"
    x.snapshot("after-old-delivery")
    result = data(x.review(operation_id=str(uuid4())))
    assert result["operation_status"]["gap_blockers"] == {gap["gap_id"]: "already_evaluated"}
    assert len(x.calls) == 1 and amounts(x) == (1, 105)
    assert x.read()["status"] != "已核实"


@pytest.mark.parametrize("legacy", [False, True])
def test_narrower_citation_policy_cannot_rebill_or_replay_previously_accepted_quotes(x, legacy):
    gap = with_evidence(x, ANSWER)
    graph, key, identity = x.scope["graph_key"], gap["key"], gap["gap_id"]
    first = background(x, gap, slot_only=legacy)()
    assert first[key]["answerability"] == "answerable"
    with x.s.db() as s:
        cursor = billing_cursors(s, x.pid, graph, [identity])[identity]
        item = prepare(BusinessGraphService(x.s), s, x.o, x.pid, GapReview(**x.scope, gap_ids=[identity]),
                       gap_model_config(x.s, x.o, x.pid))[2][key]
    restricted = [f"C{i+1}" for i, text in enumerate(item["excerpts"]) if ANSWER in text]
    assert restricted
    with pytest.raises(DomainError, match="未重复发送"):
        evaluate_gap_materials(
            x.s, x.o, x.pid, [dict(item, context_only=restricted)], structured=True,
            dispatch_context=("maintenance", [x.aid, graph, key], "binding",
                              sha(canonical([graph, identity])), identity, cursor),
        )
    assert amounts(x) == (1, 105) and len(x.calls) == 1
    assert x.read()["status"] != "已核实"


@pytest.mark.parametrize("fault", [None, "archive"])
def test_paid_input_can_only_recover_from_intact_history_in_implicit_batch(x, fault):
    from tests.versioning.test_graph_review_recovery import lose_decision

    fixtures.direct(x)
    verified = x.read()
    lose_decision(x, verified["key"], fault)
    assert x.read()["status"] != "已核实"
    result = data(x.review(operation_id=str(uuid4())))
    if fault:
        assert result["operation_status"]["gap_blockers"] == {verified["gap_id"]: "already_evaluated"}
        assert x.read()["status"] != "已核实"
    else:
        gap = result["modules"][0]["gaps"][0]
        assert gap["review_receipt"]["model_calls"] == 0
        assert gap["status"] == "已核实" and gap["verification_evidence"] == verified["verification_evidence"]
    assert len(x.calls) == 1 and amounts(x) == (1, 105)
