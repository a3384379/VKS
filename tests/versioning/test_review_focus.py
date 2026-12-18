"""Review history survives independent measurements. A denial cannot certify a fact."""

import json
from uuid import uuid4

import pytest
from vks_api import ai_gateway
from vks_api.association_inference import response_for
from vks_api.graph_review_focus import prioritized

from tests.versioning import test_review_citations as fixtures
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_review_citations import ANSWER, data, evidence, gap, overview

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot


def test_priority_preserves_chapter_ids_and_all_originals():
    focus = [
        {"id": "E1", "chapter": "C1", "quote": "核对收件单据"},
        {"id": "E2", "chapter": "C2", "quote": "日志 15:42:21 收件单据已签收"},
        {"id": "E3", "chapter": "C3", "quote": "归档说明"},
        {"id": "E4", "chapter": "C2", "quote": "查询结果为已送达"},
    ]
    item = {"key": "a", "question": "收件单据如何查询？", "focus": focus, "excerpts": ["a", "b", "c"]}
    ordered = prioritized(item)
    assert ordered["focus"] == [focus[1], focus[3], focus[0], focus[2]]
    assert ordered["excerpts"] == item["excerpts"] and item["focus"][0]["id"] == "E1"


@gap
@pytest.mark.parametrize("case", ["confirmed", "partial", "denied", "forged"])
def test_reverse_check_is_bounded_and_requires_verified_quotes(x, monkeypatch, case):
    row = prepare(x, ANSWER)
    calls = []

    def reply(config, body):
        (item,) = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(item)
        result = {
            "key": item["key"],
            "answerability": "insufficient",
            "reason": "没有渠道流水号回查原单的说明",
            "supports": [],
        }
        if len(calls) == 2:
            ref = next(r["id"] for r in item["focus"] if r["quote"] == ANSWER)
            assert "反向核对" in body["input"][0]["content"] and ref in body["input"][0]["content"]
            if case == "confirmed":
                result.update(answerability="answerable", reason="已说明回查方法", supports=[evidence(ref)])
            elif case == "partial":
                result.update(reason="已说明回查方法，缺少适用地区", supports=[evidence(ref)])
            elif case == "forged":
                result.update(answerability="answerable", supports=[evidence(ref, "不存在的凭空生成的原文内容")])
        return response_for({"decisions": [result]}, config["protocol"], (40, 55), ())

    monkeypatch.setattr(ai_gateway, "request_model", reply)
    args = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    response = x.review(**args)
    assert len(calls) == 2 and calls[0] == calls[1]
    if case == "forged":
        assert response.json()["error"]["code"] == "VKS_INVALID_EVIDENCE"
        assert x.read()["status"] != "已核实"
    else:
        data(response)
        saved = x.read()
        assert saved["status"] == {"confirmed": "已核实", "partial": "待补资料", "denied": "待验证"}[case]
        assert saved["first_issue"] == "missing_fact_check"
        if case == "partial":
            assert saved["verification_evidence"] and "适用地区" in saved["review_detail"]
        data(x.review(**args))
    assert len(calls) == 2


@gap
@pytest.mark.parametrize(
    "text,keep,question",
    [
        ("设备 7751 的采集时间为 09:32:18，任务 2034 创建于 09:32:25。", True, None),
        ("当班操作员禁止按照原渠道回查原单。", False, None),
        ("仅允许在每日截止时间为 09:32:18", False, None),
        ("任务2034创建于2026-12-17 09:32:25", False, "任务2034的创建日期是什么？"),
    ],
)
def test_reviewed_step_append_and_snapshot(x, monkeypatch, text, keep, question):
    original = "任务2034的创建日期为2026-12-16 09:32:25" if question else ANSWER
    row = prepare(x, original, question)
    if question:
        def choose(item, n):
            ref = next(r for r in item["focus"] if r["quote"] == original)
            return [dict(evidence(ref["id"]), fact=original)]

        fixtures.model(monkeypatch, choose)
    data(x.review(gap_ids=[row["gap_id"]]))
    assert x.read()["status"] == "已核实"
    ev, _ = x.add_doc(text)
    rid = x.snapshot("observation")

    def append(graph):
        step = next(step for step in graph["steps"] if step["key"] == row["target_key"])
        graph["evidence"].append({**ev, "key": "extra"})
        step["evidence_keys"].append("extra")
        step.setdefault("knowledge", []).append({"kind": "rule", "text": text, "evidence_key": "extra"})

    x.change(rid, append)
    after = x.snapshot("stored")
    for current in (x.read(), overview(x, after)["gaps"][0]):
        assert (current["status"] == "已核实") == keep
        assert current["gap_id"] == row["gap_id"] and current["key"] == row["key"]
    assert overview(x, rid)["gaps"][0]["status"] == "已核实"


@gap
def test_repeated_unfounded_denial_does_not_replace_verified_answer(x, monkeypatch):
    row = prepare(x, ANSWER)
    data(x.review(gap_ids=[row["gap_id"]]))
    before = x.read()
    assert before["status"] == "已核实"
    calls = []

    def deny(config, body):
        calls.append(body)
        result = {
            "key": row["key"],
            "answerability": "insufficient",
            "reason": "缺少渠道流水号回查说明",
            "supports": [],
        }
        return response_for({"decisions": [result]}, config["protocol"], (40, 55), ())

    monkeypatch.setattr(ai_gateway, "request_model", deny)
    response = x.review(gap_ids=[row["gap_id"]], operation_id=str(uuid4()))
    assert response.json()["error"]["details"]["citation_issue"] == "missing_fact_check"
    assert len(calls) == 2 and x.read() == before


@gap
@pytest.mark.parametrize("issue", ["unsupported_fact", "invalid_response"])
@pytest.mark.parametrize("verified", [False, True])
def test_reverse_failure_keeps_only_validated_inputs(x, monkeypatch, issue, verified):
    row = prepare(x, ANSWER)
    if verified:
        data(x.review(gap_ids=[row["gap_id"]]))
    calls = []

    def reply(config, body):
        item, = json.loads(body["input"][1]["content"])["gaps"]
        ref = next(r["id"] for r in item["focus"] if r["quote"] == ANSWER)
        calls.append(ref)
        result = {"key": item["key"], "answerability": "insufficient",
                  "reason": "缺少渠道流水号回查原单的说明", "supports": []}
        if len(calls) == 2:
            result.update(answerability="answerable", reason="错误结论",
                          supports=[dict(evidence(ref), fact="核对交易结果需要9999秒")])
        rows = [] if issue == "invalid_response" and len(calls) == 2 else [result]
        return response_for({"decisions": rows}, config["protocol"], (40, 55), ())

    monkeypatch.setattr(ai_gateway, "request_model", reply)
    args = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    response = x.review(**args)
    saved = x.read()
    assert len(calls) == 2
    if verified:
        assert response.status_code == 422 and saved["status"] == "已核实"
        details = response.json()["error"]["details"]
        assert details["citation_issue"] == issue
        if issue == "unsupported_fact":
            assert details["citation_index"] == 1 and details["evidence_id"] == calls[1]
    else:
        data(response)
        assert saved["status"] == "待验证" and not saved.get("verification_evidence")
        assert "反向核对未完成" in saved["review_detail"] and "9999" not in saved["review_detail"]
        if issue == "unsupported_fact":
            assert calls[1] in saved["review_detail"] and "第 1 条" in saved["review_detail"]
        data(x.review(**args))
    status = data(x.review(**args, status_only=True))["operation_status"]
    info = status["citation_diagnostics"][row["gap_id"]]
    assert info["citation_issue"] == issue and info["first_issue"] == "missing_fact_check"
    if issue == "unsupported_fact":
        assert info["fact_issue"] == "measurement" and info["citation_index"] == 1
        assert info["measurement_index"] == 1 and info["measurement_kind"] == "quantity"
        assert info["quote_end"] - info["quote_start"] == len(ANSWER)
        assert info["chapter_id"].startswith("C")
    assert "9999秒" not in str(info) and "错误结论" not in str(info)
    assert len(calls) == 2


@pytest.mark.parametrize("suffix", ["\n", "\r\n", "\n\n"])
def test_rebound_background_preserves_only_equivalent_chapters(suffix):
    from types import SimpleNamespace as Row

    from vks_api.business_graph_generation import retained_gap_proofs
    from vks_api.business_graphs import graph_gap_key

    gap = Row(target_key="step", question="如何查询订单？", missing_evidence="凭据", evidence_keys=["p", "ctx"])
    proofs = {graph_gap_key("orders", gap): "p"}
    rows = {}
    session = Row(get=lambda model, rid: rows.get(rid))

    def graph(version, ending):
        rows["doc" + version] = Row(entity_id="doc", project_id="project", name="操作", metadata_json={}, locator={})
        refs = []
        for key in ["p", "ctx"]:
            rid = key + version
            rows[rid] = Row(id=rid, entity_id=key, project_id="project", name=key, metadata_json={"scope": "one"},
                            content="请按原订单号查询记录。" + ending, content_sha256=rid)
            refs.append(Row(key=key, claim="请按原订单号查询记录。", section_revision_id=rid,
                            document_revision_id="doc" + version, content_sha256=rid))
        return Row(graph_key="orders", evidence=refs, gaps=[gap], steps=[Row(key="step", evidence_keys=["p"])], transitions=[], effects=[],
                   scenarios=[], data_objects=[], impacts=[])

    before, after = graph("a", ""), graph("b", suffix)
    assert retained_gap_proofs(before, after, proofs, session=session) == proofs
    for field, value in (("metadata_json", {"scope": "other"}), ("content_sha256", "wrong"),
                         ("entity_id", "other"), ("content", "禁止按原订单号查询记录。")):
        prior = getattr(rows["ctxb"], field)
        setattr(rows["ctxb"], field, value)
        assert not retained_gap_proofs(before, after, proofs, session=session)
        setattr(rows["ctxb"], field, prior)


@gap
def test_invalid_reverse_keeps_only_checked_first_pass_citations(x, monkeypatch):
    first = "业务系统保留原单交易凭据。"
    ev, _ = x.add_doc(first + "\n" + ANSWER)
    rid = x.snapshot("base")
    x.change(rid, x.public)
    row, _ = x.submit(rid, dict(ev, claim=first), reassess=False)
    x.submit(rid, dict(ev, claim=ANSWER, key="other"), reassess=False)
    calls = []

    def reply(config, body):
        item, = json.loads(body["input"][1]["content"])["gaps"]
        ref = next(r["id"] for r in item["focus"] if r["quote"] == first)
        calls.append(ref)
        result = {"key": item["key"], "answerability": "insufficient",
                  "reason": "缺少渠道流水号回查原单的说明", "supports": [dict(evidence(ref), fact=first)]}
        return response_for({"decisions": [result] if len(calls) == 1 else []}, config["protocol"], (40, 55), ())

    monkeypatch.setattr(ai_gateway, "request_model", reply)
    data(x.review(gap_ids=[row["gap_id"]]))
    saved = x.read()
    assert len(calls) == 2 and saved["status"] == "待验证"
    assert [e["claim"] for e in saved["verification_evidence"]] == [first]
    assert "缺少渠道流水号" not in saved["review_detail"]


def test_failure_position_does_not_echo_untrusted_identifier():
    from vks_api.graph_review_citations import CitationError, Support, resolve

    item = {"question": "如何查询？", "missing": "查询规则", "excerpts": [ANSWER]}
    valid = Support(evidence_id="C1", quote=ANSWER, fact=ANSWER)
    with pytest.raises(CitationError) as error:
        resolve(item, [valid, valid.model_copy(update={"evidence_id": "untrusted"})])
    assert error.value.details == {"citation_index": 2, "citation_issue": "unknown_id"}


@pytest.mark.parametrize(("fact", "quote", "supported"), [
    ("核对日期2026年1月4日", "核对日期2026-01-04", True),
    ("核对时间2026年12月16日16时54分12秒", "核对时间2026-12-16 16:54:12", True),
    ("核对时间2026年12月16日16时54分13秒", "核对时间2026-12-16 16:54:12", False),
    ("更新于9时08分02秒", "更新于09:08:02", True),
    ("已退0.1元", "已退0.10 元", True),
    ("到账1条", "到账一条", True),
    ("0.10元退款", "0.1元退款", True),
    ("核对日期2026年1月5日", "核对日期2026-01-04，另有5笔", False),
    ("核对日期2026年2月30日", "核对日期2026-02-30", False),
    ("更新于09:08:02", "更新于09:02:08", False),
    ("更新于09:08", "更新于09:08:02", False),
    ("已退0.1万元", "已退0.10元", False),
    ("已退0.1元", "已退-0.10元", False),
    ("0.12元退款", "1.12元退款", False),
    ("尾号4017", "尾号04017", False),
    ("审核开关=1", "审核开关=0，退款开关=1", False),
    ("退款1元", "退款1笔", False),
    ("共有三个配置项", "a=1、b=1、c=1", False),
    ("申请尾号1234", "申请尾号4321，订单尾号1234", False),
])
def test_fact_value_equivalence(fact, quote, supported):
    from vks_api.graph_answer_coverage import fact_issue

    assert fact_issue(fact, quote) == (None if supported else "measurement")


@gap
def test_measurement_correction_and_rejected_replay(x, monkeypatch):
    row = prepare(x, ANSWER)
    before = x.read()
    prompts = []

    def reply(config, body):
        item, = json.loads(body["input"][1]["content"])["gaps"]
        ref = next(r["id"] for r in item["focus"] if r["quote"] == ANSWER)
        prompts.append(body["input"][0]["content"])
        result = {"key": item["key"], "answerability": "answerable", "reason": "已核对",
                  "supports": [dict(evidence(ref), fact="核对交易结果需要9999秒")]}
        return response_for({"decisions": [result]}, config["protocol"], (40, 55), ())

    monkeypatch.setattr(ai_gateway, "request_model", reply)
    args = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    for _ in range(2):
        response = x.review(**args)
        assert response.status_code == 422
        details = response.json()["error"]["details"]
        assert details["measurement_index"] == 1 and details["measurement_mismatch"] == "value"
        assert details["quote_end"] - details["quote_start"] == len(ANSWER)
    assert len(prompts) == 2 and "9999" not in prompts[1]
    assert all(key in prompts[1] for key in ("measurement_index", "chapter_id", "quote_start"))
    assert x.read() == before
