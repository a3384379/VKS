"""Checks for review dispatch, policy boundaries and source roles."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from vks_api import ai_gateway
from vks_api.graph_auto_evolution import _rank
from vks_api.graph_gap_rules import conflicts_with_quotes
from vks_api.graph_review_policy import contains_excluded, optional_annotations, prune_annotations
from vks_api.service import DomainError

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_gap_incremental import ANSWER, data
from tests.versioning.test_review_citations import evidence, focused, model

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot
gap = fixtures.pytestmark


@pytest.mark.parametrize("prompt", ["为何不能", "什么情况下不能", "是否允许", "如何"])
def test_faq_and_conditional_headings(prompt):
    assert not conflicts_with_quotes(["允许取消预约。"], [f"**问：已有预约，{prompt}取消预约**"])
    assert conflicts_with_quotes(["已过期的预约允许撤销。"], ["### 已过期的预约禁止撤销。"])


def test_nested_policy_keeps_mandatory_references():
    ref = "evolution-" + "1" * 64
    note = {"text": "禁止外发内容", "evidence_key": ref}
    context = {"paths": [{"source": {"knowledge": [note]}, "destination": {}, "transition": {}}]}
    assert optional_annotations(context, {ref}) == {}
    assert optional_annotations(context, set()) == {ref: note["text"]}
    prune_annotations(context, {ref})
    assert not contains_excluded(context, [note["text"]])
    assert contains_excluded([context, "正文重复禁止外发内容。"], [note["text"]])


@pytest.mark.parametrize("quote", [
    "待业务确认：核对订单后写入交易记录。",
    "[核对订单超时异常](file:///tmp/guide.html#abc)",
    "仅适用于仓库出库，核对订单后返回。",
    "核对订单后为什么不能提交？",
])
def test_generated_knowledge_needs_facts_in_scope(quote):
    target = SimpleNamespace(step_key="order", step_label="核对订单", scenario_key="trade",
                             scenario_label="下单", graph_key="sales")
    index = [(target, {"订单"}, {"下单"}, ("销售", {"核对"}))]
    def rank(value):
        note = SimpleNamespace(quote=value, subject=None)
        return _rank(index, note, "销售下单")
    assert rank(quote) is None
    assert rank("核对订单后返回交易结果。") == target


@gap
@pytest.mark.parametrize("known", [False, True])
def test_operation_lookup_does_not_resend(x, monkeypatch, known):
    row = prepare(x, ANSWER)
    args = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    calls = []

    def disconnect(*_):
        calls.append(True)
        state = data(x.review(**args, status_only=True))["operation_status"]
        assert state["status"] == "running" and not state["safe_to_retry"]
        raise (ai_gateway.ModelNotSent if known else DomainError)("VKS_DEPENDENCY_UNAVAILABLE", "断线", 503)

    monkeypatch.setattr(ai_gateway, "request_model", disconnect)
    assert x.review(**args).status_code == 503
    state = data(x.review(**args, status_only=True))["operation_status"]
    assert state["status"] == ("failed" if known else "unconfirmed")
    assert state["safe_to_retry"] is known
    assert not state["result_persisted"]
    assert x.review(**args).status_code == (503 if known else 409)
    assert len(calls) == 1


@gap
def test_lost_response_and_length_correction(x, monkeypatch):
    row = prepare(x, ANSWER)
    args = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    calls = model(monkeypatch, lambda item, n: [evidence("E1", "偏" * 425)] if n == 1 else focused(item))
    data(x.review(**args))
    status = data(x.review(**args, status_only=True))["operation_status"]
    assert status["status"] == "written" and status["result_persisted"]
    result = data(x.review(**args))["modules"][0]["gaps"][0]
    assert result["review_receipt"]["first_issue"] == "length"
    assert result["status"] == "已核实" and len(calls) == 2


@gap
def test_repeated_length_error_does_not_create_proof(x, monkeypatch):
    row = prepare(x, ANSWER)
    calls = model(monkeypatch, lambda item, n: [evidence("E1", "错" * 431)])
    result = data(x.review(gap_ids=[row["gap_id"]], operation_id=str(uuid4())))["modules"][0]["gaps"][0]
    assert len(calls) == 2 and result["status"] == "待验证"
    assert "431" in result["review_detail"] and not result.get("verification_evidence")


def test_quality_preview_is_version_bound_and_reversible():
    from scripts.audit_graph_annotations import preview

    fact = {"kind": "rule", "text": "出库前请核对仓库状态", "evidence_key": "a"}
    copy = dict(fact, evidence_key="b")
    graph = {"steps": [{"key": "s", "knowledge": [fact, copy]}], "evidence": [{"key": "a"}, {"key": "b"}]}
    ctx = {"graph_version": "v1", "graph": graph}
    report = preview(ctx)
    assert "patch" not in report
    key = report["issues"][0]["confirmation"]
    result = preview(ctx, [key])
    assert result["patch"]["upsert"]["steps"]["s"]["knowledge"] == [fact]
    assert result["rollback_patch"]["upsert"]["steps"]["s"]["knowledge"] == [fact, copy]
    with pytest.raises(ValueError):
        preview(dict(ctx, graph_version="v2"), [key])


@gap
def test_late_model_reply_cannot_replace_newer_review(x, monkeypatch):
    from sqlalchemy import select
    from vks_api.models import Idempotency

    row = prepare(x, ANSWER)
    ids = [row["gap_id"]]
    old, new = str(uuid4()), str(uuid4())

    def respond(item, n):
        if n == 1:
            with x.s.db() as db:
                slot = db.scalar(select(Idempotency).filter_by(project_id=x.pid, operation="graph.gaps.inflight"))
                slot.created_at = "2000-01-01T00:00:00Z"
            # Aging a reserved dispatch can no longer authorize a second send.
            assert x.review(gap_ids=ids, operation_id=str(uuid4())).status_code == 409
            # Simulate out-of-band loss of the slot to keep testing late reply fencing.
            with x.s.db() as db:
                db.delete(db.scalar(select(Idempotency).filter_by(project_id=x.pid, operation="graph.gaps.inflight")))
            data(x.review(gap_ids=ids, operation_id=new))
        return focused(item)

    calls = model(monkeypatch, respond)
    assert x.review(gap_ids=ids, operation_id=old).status_code == 409
    assert len(calls) == 2
    assert data(x.review(operation_id=new, status_only=True))["operation_status"]["status"] == "written"
    assert not data(x.review(operation_id=old, status_only=True))["operation_status"]["result_persisted"]
    assert x.read()["status"] == "已核实"


def test_comparison_needs_both_business_objects():
    from vks_api.graph_answer_coverage import covers

    question = "当前项目运输记录与签收明细如何对齐？"
    first = "按包裹编号查询运输记录。"
    assert not covers(question, [first])
    assert covers(question, [first, "通过同一包裹编号查询签收明细。"])


def test_link_with_revision_footer_is_not_knowledge():
    from vks_api.graph_source_text import non_fact

    link = f"[核对订单失败](file:///manual.html)（章节修订 {uuid4()}，文档修订 {uuid4()}）。"
    assert non_fact(link) == "navigation"
    assert non_fact("确认发货后允许核对订单。" + link) is None


def test_non_sendable_annotation_requires_an_exact_optional_binding_and_independent_proof(monkeypatch):
    from vks_api.business_graph_supplements import GraphSupplements
    from vks_api.graph_review_policy import annotation_exclusion

    note = {"kind": "output", "text": "核对成功后输出交易编号。", "evidence_key": "evolution-" + "a" * 64}
    target = {"knowledge": [note]}
    ref = SimpleNamespace(key=note["evidence_key"], claim=note["text"])
    doc, section = SimpleNamespace(project_id="p"), SimpleNamespace(project_id="p")
    monkeypatch.setattr(GraphSupplements, "_may_send", staticmethod(lambda s, pid, row, allowed: row is doc))

    def check(*, required=False, independent=True):
        optional = optional_annotations(target, {ref.key} if required else set())
        return annotation_exclusion(None, "p", doc, section, ref, optional, target,
                                    allow_source=True, independent=independent)

    assert check() == "restricted"
    assert check(required=True) == check(independent=False) == "blocked"
    ref.claim = "另一个章节"
    assert check() == "blocked"
    ref.claim = note["text"]
    note["kind"] = "rule"
    assert check() == "blocked"
    note["kind"] = "output"
    section.project_id = "another"
    assert check() == "blocked"
