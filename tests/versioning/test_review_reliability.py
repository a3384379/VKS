"""Per-question concurrency, dispatch uncertainty and chapter corrections."""

import json
from uuid import uuid4

import pytest
from vks_api import ai_gateway
from vks_api.association_inference import response_for
from vks_api.graph_gap_review import review_log
from vks_api.graph_review_citations import CitationError, Support, resolve

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_gap_incremental import ANSWER, data, gaps, two
from tests.versioning.test_review_citations import evidence

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot
gap = fixtures.pytestmark


def request(row):
    return {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}


@gap
def test_concurrent_questions_keep_both_writes(x, monkeypatch):
    two(x)
    first, second = map(request, gaps(x))
    calls = []

    def nested(config, body):
        item, = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(item["key"])
        if len(calls) == 1:
            data(x.review(**second))
        result = {"key": item["key"], "answerability": "insufficient", "reason": "待补" + item["question"], "supports": []}
        return response_for({"decisions": [result]}, config["protocol"], (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", nested)
    data(x.review(**first))
    for args in first, second:
        assert data(x.review(**args, status_only=True))["operation_status"]["result_persisted"]
        data(x.review(**args))
    assert len(calls) == 2
    assert all(row["review_detail"] == "待补" + row["question"] for row in gaps(x))


@gap
@pytest.mark.parametrize("failure", ["scope", "unexpected"])
def test_dispatch_failure_is_not_a_new_send(x, monkeypatch, failure):
    args = request(prepare(x, ANSWER))
    rid = fixtures.overview(x)["source_release_id"]
    calls = []

    def send(config, body):
        calls.append(True)
        if failure == "unexpected":
            raise RuntimeError("sensitive gateway text")
        x.change(rid, lambda g: g.update(title="新业务范围"))
        return x.model(config, body)

    monkeypatch.setattr(ai_gateway, "request_model", send)
    response = x.review(**args)
    assert response.status_code == (412 if failure == "scope" else 500)
    assert "sensitive gateway text" not in response.text
    result = data(x.review(**args, status_only=True))
    state = result["operation_status"]
    receipt = result["modules"][0]["gaps"][0]["review_receipt"]
    assert state["status"] == receipt["outcome"] == ("failed" if failure == "scope" else "unconfirmed")
    assert state["model_request_sent"] is (True if failure == "scope" else None)
    assert receipt["model_calls"] == 1 and not state["safe_to_retry"] and not state["result_persisted"]
    assert x.review(**args).status_code == (412 if failure == "scope" else 409)
    assert len(calls) == 1 and x.read()["status"] != "已核实"


def test_old_checkpoint_normalization_is_read_only():
    log = {"reviews": {"id": {"model_calls": 1, "outcome": "not_sent"}}}
    assert review_log(log)["id"]["outcome"] == "unconfirmed"
    assert log["reviews"]["id"]["outcome"] == "not_sent"
    log.update(code="VKS_VERSION_CONFLICT")
    assert review_log(log)["id"]["outcome"] == "failed"


def test_empty_chapter_cannot_borrow_focus():
    item = {"excerpts": [ANSWER], "focus": [{"chapter": "C1", "id": "E1", "quote": ANSWER}], "question": "", "missing": ""}
    with pytest.raises(CitationError) as err:
        resolve(item, [Support(**evidence("C1"))])
    assert err.value.details["actual_length"] == 0
    assert resolve(item, [Support(**evidence("E1"))])[0][-1] == ANSWER


@gap
@pytest.mark.parametrize("focus", [False, True])
def test_correction_schema_matches_source_type(x, monkeypatch, focus):
    args = request(prepare(x, ANSWER))
    calls = []

    def respond(config, body):
        item, = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(item["key"])
        if len(calls) == 2:
            fields = body["text"]["format"]["schema"]["$defs"]["Support"]["properties"]
            if focus:
                assert fields["quote"]["enum"] == [""]
                assert fields["evidence_id"]["enum"] == [e["id"] for e in item["focus"]]
            else:
                assert fields["quote"]["minLength"] == 8 and fields["quote"]["maxLength"] == 400
                assert fields["evidence_id"]["enum"][0] == "C1"
        d = {"key": item["key"], "answerability": "unknown", "reason": "尚需核对", "supports": []}
        if len(calls) == 1:
            d.update(answerability="answerable", supports=[evidence("C1")])
        return response_for({"decisions": [d]}, config["protocol"], (45, 60), ())

    if not focus:
        from vks_api import graph_gap_review
        original = graph_gap_review.evaluate_gap_materials

        def chapters(service, actor, pid, materials, **kwargs):
            return original(service, actor, pid, [dict(m, focus=[]) for m in materials], **kwargs)

        monkeypatch.setattr(graph_gap_review, "evaluate_gap_materials", chapters)
    monkeypatch.setattr(ai_gateway, "request_model", respond)
    row = data(x.review(**args))["modules"][0]["gaps"][0]
    assert row["review_receipt"]["first_issue"] == "length" and len(calls) == 2
    assert row["status"] != "已核实"


@gap
def test_empty_chapter_then_version_change_never_counts_an_unsent_correction(x, monkeypatch):
    args = request(prepare(x, ANSWER))
    rid = fixtures.overview(x)["source_release_id"]
    calls = []

    def change_before_correction(config, body):
        item, = json.loads(body["input"][1]["content"])["gaps"]
        calls.append(item["key"])
        x.change(rid, lambda g: g.update(title="更新适用范围"))
        result = {"key": item["key"], "answerability": "answerable", "reason": "检查范围",
                  "supports": [evidence("C1")]}
        return response_for({"decisions": [result]}, config["protocol"], (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", change_before_correction)
    for response in (x.review(**args), x.review(**args)):
        assert response.status_code == 412, response.text
        details = response.json()["error"]["details"]
        assert details["correction_attempted"] is False
        assert details["correction_failure_reason"] == "VKS_VERSION_CONFLICT"
        assert details["review_receipt"]["model_calls"] == 1
    state = data(x.review(**args, status_only=True))["operation_status"]
    assert state["status"] == "rejected" and not state["result_persisted"]
    assert state["model_request_sent"] and len(calls) == 1


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_chapter_only_constraints_start_with_first_request(protocol):
    from vks_api.business_graph_gap_ai import _model_body

    config = {"model_id": "unit", "protocol": protocol, "max_output_tokens": 1200}
    body = _model_body(config, [{"excerpts": [ANSWER, "额外的完整原文段落。"], "focus": []}], structured=True)
    schema = body["text"]["format"] if protocol == "responses" else body["response_format"]["json_schema"]
    fields = schema["schema"]["$defs"]["Support"]["properties"]
    assert fields["evidence_id"]["enum"] == ["C1", "C2"]
    assert fields["quote"]["minLength"] == 8 and fields["quote"]["maxLength"] == 400
