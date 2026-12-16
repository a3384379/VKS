"""Independent audit scenarios, checked across review, replay and snapshot reads."""

from uuid import uuid4

import pytest

from tests.versioning import test_review_citations as fixtures
from tests.versioning.test_review_citations import ANSWER, SECOND, evidence, gap, model, overview

x, auto, pilot, materials = fixtures.x, fixtures.auto, fixtures.pilot, fixtures.materials


def prepare(x, original, question=None):
    ev, _ = x.add_doc(original)
    rid = x.snapshot("audit")

    def change(g):
        x.public(g)
        if question:
            g["gaps"][0]["question"] = question

    x.change(rid, change)
    row, _ = x.submit(rid, ev, reassess=False)
    return row


@gap
@pytest.mark.parametrize("case", ["duration", "procedure", "mixed", "unbound", "positive", "contradiction"])
def test_scope(x, monkeypatch, case):
    question = "审批退款超时后如何回查原单，间隔多少秒？" if case in ("duration", "mixed") else None
    if case == "procedure":
        question = "如何计算退款数量？"
    quotes = {
        "duration": ["审批退款超时后每隔30秒通过渠道流水号回查原单。"],
        "procedure": ["先查询原交易，再扣除已退数量并保存剩余可退数量。"],
        "mixed": [ANSWER, "回归测试共执行79项，全部通过。"],
        "unbound": ["提交申请前请先核对邮箱并保存通讯地址。"],
        "positive": [ANSWER],
        "contradiction": [ANSWER],
    }[case]
    original = "\n".join(quotes)
    if case == "contradiction":
        original += "\n超时后禁止通过渠道流水号回查原单的交易结果。"
    row = prepare(x, original, question)

    def choose(item, n):
        focus = next(v for v in item["focus"] if v["quote"] == original)
        return [dict(evidence(focus["id"], q), fact=q) for q in quotes]

    calls = model(monkeypatch, choose)
    response = x.review(gap_ids=[row["gap_id"]], operation_id=str(uuid4()))
    current = x.read()
    frozen = overview(x, x.snapshot("after"))["gaps"][0]
    actual = [v["status"] for v in (current, frozen)]
    assert len(calls) == 1
    assert response.status_code == (422 if case in ("mixed", "unbound") else 200)
    expected = case in ("duration", "procedure", "positive")
    assert all((status == "已核实") == expected for status in actual)


@gap
@pytest.mark.parametrize("case", ["missing_quote", "too_many", "invalid_id"])
def test_malformed_response(x, monkeypatch, case):
    row = prepare(x, ANSWER)

    def choose(item, n):
        focus = next(v for v in item["focus"] if v["quote"] == ANSWER)
        e = evidence(focus["id"])
        if case == "missing_quote":
            del e["quote"]
        if case == "too_many":
            return [e] * 13
        if case == "invalid_id":
            e["evidence_id"] = "E999"
        return [e]

    calls = model(monkeypatch, choose)
    args = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    first = x.review(**args)
    sent = len(calls)
    replay = x.review(**args)
    receipt = first.json()["error"]["details"]["review_receipt"]
    assert receipt["model_calls"] == sent == 2
    assert replay.json()["error"]["details"]["review_receipt"] == receipt
    assert len(calls) == sent and x.read()["status"] != "已核实"
    assert first.status_code == replay.status_code == 422 and receipt["outcome"] == "rejected"


@gap
def test_chapter_reference_identity(x, monkeypatch):
    row = prepare(x, ANSWER + "\n" + SECOND)

    def choose(item, n):
        focus = next(v for v in item["focus"] if v["quote"] == ANSWER + "\n" + SECOND)
        return [evidence(focus["chapter"], q) for q in (ANSWER, SECOND)]

    model(monkeypatch, choose)
    assert x.review(gap_ids=[row["gap_id"]]).status_code == 200
    frozen = overview(x, x.snapshot("after"))["gaps"][0]
    refs = frozen["verification_evidence"]
    assert refs == x.read()["verification_evidence"]
    assert [r["claim"] for r in refs] == [ANSWER, SECOND]
    assert len({r["citation_id"] for r in refs}) == 2


@pytest.mark.parametrize(
    ("question", "quote", "valid"),
    [
        ("如何查询历史账单？", "保存后查询申请人电子邮箱。", False),
        ("如何查询历史账单？", "提交后查询历史地址。", False),
        ("如何查询原单？", "通过物料编码查询原材料。", False),
        ("退款成功后如何通知用户？", "支付成功后通过邮件通知用户。", False),
        ("退款成功后如何通知用户？", "退款成功后通过邮件通知用户。", True),
        ("重试间隔多少秒？", "重试总耗时30秒。", False),
        ("同步间隔多少秒？", "系统每隔10秒同步。", True),
        ("同步间隔多少秒？", "每隔10秒写入日志。", False),
        ("开票后最多重试几次？", "开票后重试失败并记录打印次数3次。", False),
        ("测试通过率是多少？", "测试共执行36项。", False),
        ("测试通过率是多少？", "测试通过率达到90%。", True),
        ("审核失败后如何处理？", "审核成功后更新交易状态。", False),
        ("冻结前如何释放库存？", "冻结后由系统释放库存。", False),
        ("如何计算退款数量？", "可退数量为原订单数量减去已退款数量。", True),
        ("开票后最多重试几次？", "开票后已打印发票3次。", False),
        ("开票后最多重试几次？", "开票后最多允许重试三次。", True),
        ("超时后如何回查原单，间隔多少秒？", ANSWER + "输出报表耗时30秒。", False),
        ("超时后如何回查原单，间隔多少秒？", ANSWER + "每隔30分钟回查。", False),
        ("超时后如何回查原单，间隔多少秒？", ANSWER + "间隔为30秒。", True),
        ("最多重试几次，间隔多少秒？", "重试间隔为10秒。", False),
        ("最多重试几次，间隔多少秒？", "最多重试三次，间隔为10秒。", True),
    ],
)
def test_value_scope(question, quote, valid):
    from vks_api.graph_gap_rules import rejection

    assert (rejection(question, [quote]) is None) == valid


@pytest.mark.parametrize("fact", ["允许重试2次", "允许重试12秒", "禁止重试12次"])
def test_fact_cannot_replace_the_source(fact):
    from vks_api.graph_answer_coverage import grounded_fact

    assert not grounded_fact(fact, "允许重试12次。")


@gap
def test_invalid_model_document_is_terminal(x, monkeypatch):
    from vks_api import ai_gateway
    from vks_api.association_inference import response_for

    row = prepare(x, ANSWER)
    calls = []

    def invalid(config, body):
        calls.append(1)
        return response_for({"decisions": []}, config["protocol"], (9, 12), ())

    monkeypatch.setattr(ai_gateway, "request_model", invalid)
    args = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    for response in (x.review(**args), x.review(**args)):
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["code"] == "VKS_INVALID_INPUT"
        assert error["details"]["review_receipt"]["outcome"] == "rejected"
    assert calls == [1]
