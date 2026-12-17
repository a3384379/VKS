"""Cross-check source selection, model corrections, writeback and frozen state."""
import json
from uuid import uuid4

import pytest
from vks_api import ai_gateway
from vks_api.association_inference import response_for
from vks_api.graph_review_citations import CitationError, Support, resolve

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import ANSWER, data, overview

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot
gap = fixtures.pytestmark
SECOND = "回查成功后保留原单流水号，并更新交易状态。"


def evidence(ref, quote=""):
    return {"evidence_id": ref, "fact": "核对交易结果", "quote": quote}


def model(monkeypatch, select):
    calls = []

    def answer(config, body):
        item, = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(item)
        judgment = {"key": item["key"], "answerability": "answerable", "reason": "依据覆盖回查规则",
                    "supports": select(item, len(calls))}
        return response_for({"decisions": [judgment]}, config["protocol"], (40, 55), ())

    monkeypatch.setattr(ai_gateway, "request_model", answer)
    return calls


def focused(item):
    return [evidence(r["id"]) for r in item["focus"] if r["quote"] in (ANSWER, SECOND)]


@gap
def test_focus_changes_for_same_chapter_and_round_trips(x, monkeypatch):
    ev, _ = x.add_doc(ANSWER + "\n" + SECOND)
    rid = x.snapshot("base")
    x.change(rid, x.public)
    calls = model(monkeypatch, lambda item, n: focused(item))
    first, _ = x.submit(rid, dict(ev, claim=ANSWER))
    assert first["status"] == "已核实", first.get("review_notice")
    assert [v["claim"] for v in first["evidence"] if v["key"] == "receipt"] == [ANSWER]
    second, _ = x.submit(rid, dict(ev, claim=SECOND, key="second"))
    assert second["gap_id"] == first["gap_id"] and second["key"] == first["key"]
    assert len(calls) == 2 and calls[0]["excerpts"] == calls[1]["excerpts"]
    assert len(focused(calls[0])) == 1 and len(focused(calls[1])) == 2
    receipt = second["review_receipt"]
    assert receipt["outcome"] == "written" and receipt["model_calls"] == 1
    assert receipt["focused_references"] == len(calls[1]["focus"])
    assert not receipt["auto_evolution_triggered"]
    frozen = overview(x, x.snapshot("verified"))["gaps"][0]
    for row in (second, x.read(), frozen):
        same_section = [v for v in row["evidence"] if v["section_revision_id"] == ev["section_revision_id"]]
        assert [(v["key"], v["claim"]) for v in same_section] == [("receipt", ANSWER), ("second", SECOND)]
        assert (row["gap_id"], row["key"]) == (first["gap_id"], first["key"])
        assert row["status"] == "已核实"
        assert {v["key"]: v["claim"] for v in row["verification_evidence"]} == {"receipt": ANSWER, "second": SECOND}
        state = row["assessment_state"]
        assert (state["origin"], state["validity"], state["answerability"]) == ("service_model", "current", "answerable")


@gap
@pytest.mark.parametrize("correct", [False, True])
def test_correct_once_never_replay_or_write_invalid_source(x, monkeypatch, correct):
    ev, _ = x.add_doc()
    rid = x.snapshot("base")
    x.change(rid, x.public)
    first, _ = x.submit(rid, ev, reassess=False)
    calls = model(monkeypatch, lambda item, n: focused(item) if n == 2 and correct else [evidence("E999")])
    args = {"gap_ids": [first["gap_id"]], "operation_id": str(uuid4())}
    result, replay = x.review(**args), x.review(**args)
    assert len(calls) == 2 and calls[0] == calls[1]
    for response in (result, replay):
        if correct:
            row = data(response)["modules"][0]["gaps"][0]
            receipt = row["review_receipt"]
            assert receipt["outcome"] == "written" and row["status"] == "已核实"
        else:
            assert response.status_code == 422, response.text
            receipt = response.json()["error"]["details"]["review_receipt"]
            assert receipt["outcome"] == "rejected" and receipt["citation_issue"] == "unknown_id"
            assert ANSWER not in response.text and x.read()["status"] != "已核实"
        assert receipt["model_calls"] == 2 and receipt["operation_id"] == args["operation_id"]
        assert receipt["first_issue"] == "unknown_id"


@gap
def test_correction_rechecks_scope_before_dispatch(x, monkeypatch):
    ev, _ = x.add_doc()
    rid = x.snapshot("base")
    x.change(rid, x.public)
    first, _ = x.submit(rid, ev, reassess=False)

    def invalidate(item, n):
        x.change(rid, lambda graph: graph.update(title="范围变更"))
        return [evidence("C1", "这句话不在任何一段原文中。")]

    calls = model(monkeypatch, invalidate)
    args = {"gap_ids": [first["gap_id"]], "operation_id": str(uuid4())}
    for result in (x.review(**args), x.review(**args)):
        assert result.status_code == 412
        error = result.json()["error"]
        assert error["code"] == "VKS_VERSION_CONFLICT"
        receipt = error["details"]["review_receipt"]
        assert receipt["outcome"] == "rejected" and receipt["model_calls"] == 1
        assert receipt["citation_issue"] == "not_found"
    assert len(calls) == 1
    assert x.read()["status"] != "已核实"


@pytest.mark.parametrize(("refs", "issue"), [
    ([evidence("E1", SECOND)], "not_found"),
    ([evidence("C2", ANSWER)], "not_found"),
    ([evidence("E1"), evidence("C1", ANSWER[1:])], "overlap"),
    ([evidence("C2", SECOND)], "ambiguous"),
    ([evidence("C1", "短")], "length"),
    ([evidence("C1", "项目闭环状态：已核实")], "metadata"),
    ([evidence("C3", ANSWER)], "unknown_id"),
])
def test_fail_closed_on_unbound_quotes(refs, issue):
    item = {"excerpts": [ANSWER + SECOND, SECOND * 2], "question": "如何回查？", "missing": "",
            "focus": [{"id": "E1", "chapter": "C1", "quote": ANSWER}]}
    with pytest.raises(CitationError) as failure:
        resolve(item, [Support(**ref) for ref in refs])
    assert failure.value.details["citation_issue"] == issue


def test_distinct_revisions_with_identical_text_and_filtered_supplement():
    from vks_api.graph_review_citations import CitationIndex

    index = CitationIndex()
    index.add("first", "revision-1", ANSWER, claim=ANSWER)
    index.add("second", "revision-2", ANSWER, claim=ANSWER)
    index.add("filtered", "revision-3", ANSWER + SECOND, original=ANSWER + "\n- 处理结果：待验证\n" + SECOND)
    item = {"excerpts": index.excerpts, "focus": index.focus, "question": "", "missing": ""}
    for ref in (evidence("C2", ANSWER), evidence("E2")):
        assert index.members(resolve(item, [Support(**ref)])) == ["second"]
    legacy = dict(item, excerpts=index.excerpts[:2])
    assert index.members(resolve(legacy, [ANSWER])) == ["first"]
    assert set(index.inputs) == {"first", "second", "filtered"}
    with pytest.raises(CitationError, match="多个章节"):
        resolve(item, [ANSWER])
    with pytest.raises(CitationError, match="不连续"):
        index.members(resolve(item, [Support(**evidence("C3", ANSWER + SECOND))]))


def test_combined_business_rule_and_measurement_require_both_dimensions():
    from vks_api.graph_gap_rules import rejection

    question = "渠道超时如何处理，通过了多少项测试？"
    metric = "回归测试中共执行 36 项测试，全部通过。"
    assert rejection(question, [metric, ANSWER]) is None
    assert rejection(question, [metric]) == rejection(question, [ANSWER]) == "insufficient"
    assert rejection("渠道超时如何处理？", [metric]) == "insufficient"


@gap
def test_failed_followup_keeps_saved_evidence_and_first_send(x, monkeypatch):
    ev, _ = x.add_doc()
    rid = x.snapshot("base")
    x.change(rid, x.public)

    def wrong(item, n):
        if n == 2:
            raise ai_gateway.ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "无法发送", 503)
        return [evidence("C999", ANSWER)]

    calls = model(monkeypatch, wrong)
    result, _ = x.submit(rid, ev)
    assert len(calls) == 2
    assert result["review_receipt"]["model_calls"] == 1
    assert result["review_receipt"]["outcome"] == "rejected"
    assert result["review_receipt"]["citation_issue"] == "unknown_id"
    assert result["status"] != "已核实" and "证据已保存" in result["review_notice"]
    assert any(e["key"] == ev["key"] for e in x.read()["evidence"])


@gap
def test_multi_chapter_evidence_survives_background_scan(x, monkeypatch):
    from vks_api.models import Job

    from tests.versioning.test_graph_auto_evolution import import_document

    chapters = [
        [ANSWER, "回查前必须核对原交易渠道。", "如果渠道流水号缺失则使用原订单编号查询。", "查询失败后进入重试队列。"],
        [SECOND, "回查失败后记录失败原因。", "结果不明确时保留原交易状态。", "交易已撤销时同步撤销标记。"],
    ]
    refs = []
    for i, lines in enumerate(chapters):
        ev, _ = x.add_doc("\n".join(lines), filename=f"rule-{i}.md")
        refs.extend(dict(ev, key=f"rule_{i}_{j}", claim=line) for j, line in enumerate(lines))
    rid = x.snapshot("two-chapters")
    x.change(rid, x.public)
    expected = {r["key"]: r["claim"] for r in refs}
    calls = model(monkeypatch, lambda item, n: [
        evidence(row["id"]) for row in reversed(item["focus"]) if row["quote"] in expected.values()
    ])
    first, _ = x.submit(rid, refs[0], evidence=refs)
    assert first["status"] == "已核实", first.get("review_notice")
    assert len(calls) == 1 and len({r["chapter"] for r in calls[0]["focus"] if r["quote"] in expected.values()}) == 2
    frozen = x.snapshot("joined")
    job = import_document(x.auto, "# 其他说明\n\n查询历史报表需要选择会计月份。\n", filename="history.md")
    x.s.process_job(job)
    with x.s.db() as session:
        assert session.get(Job, job).state == "succeeded"
    for row in (first, x.read(), overview(x, frozen)["gaps"][0]):
        assert row["gap_id"] == first["gap_id"] and row["status"] == "已核实"
        assert {v["key"]: v["claim"] for v in row["verification_evidence"]} == expected
        assert row["assessment_state"]["validity"] == "current"
    assert len(calls) == 1


@gap
def test_open_gap_lists_each_same_chapter_reference_without_reassessment(x):
    ev, _ = x.add_doc(ANSWER + "\n" + SECOND)
    rid = x.snapshot("base")
    x.change(rid, x.public)
    before = x.read()
    refs = [dict(ev, key="first", claim=ANSWER), dict(ev, key="second", claim=SECOND)]
    submitted, _ = x.submit(rid, ev, evidence=refs, reassess=False)
    workspace = overview(x)["gaps"][0]
    frozen = overview(x, x.snapshot("supplemented"))["gaps"][0]
    expected = [(v["key"], v["claim"]) for v in before["evidence"] + refs]
    for row in (submitted, x.read(), workspace, frozen):
        assert row["status"] != "已核实"
        assert (row["gap_id"], row["key"]) == (before["gap_id"], before["key"])
        assert [(v["key"], v["claim"]) for v in row["evidence"]] == expected
    assert not x.calls
