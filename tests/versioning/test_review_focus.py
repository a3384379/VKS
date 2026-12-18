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
