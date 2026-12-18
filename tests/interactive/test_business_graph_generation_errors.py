"""Model output failures remain visible without replacing a saved graph."""

import json

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.ai_gateway import ModelUsage
from vks_api.business_graph_generation import PASSAGE_SIZE, model_body, model_schema, source_passages

from tests.interactive import test_business_graphs as graph_fixtures

materials = graph_fixtures.materials
pilot = graph_fixtures.pilot


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_model_citation_options_are_bounded_to_passages_of_this_request(protocol):
    original = ("2026 年新增月卡，生效日期晚于当前日期。\n" * 32) + "办理月卡须核对车牌。"
    passages = source_passages("source-2", original)
    assert len(passages) > 1
    assert "".join(row["text"] for row in passages).replace("\n", "") == original.replace("\n", "")
    assert all(8 <= len(row["text"]) <= PASSAGE_SIZE and row["text"] in original for row in passages)
    assert not source_passages("source-3", " \n ")
    source = {"document_title": "月卡", "section_title": "开通", "passages": passages}
    config = {"model_id": "example", "protocol": protocol, "max_output_tokens": 800}
    draft_schema = model_schema()
    body = model_body(config, "账单中心", "月卡开通", [source], draft_schema)
    format_ = body["text"]["format"] if protocol == "responses" else body["response_format"]["json_schema"]
    schema = format_["schema"]
    assert schema["$defs"]["EvidencePassageKey"]["enum"] == [row["key"] for row in passages]
    assert all(
        definition["properties"]["evidence_keys"]["items"] == {"$ref": "#/$defs/EvidencePassageKey"}
        for definition in schema["$defs"].values() if "evidence_keys" in definition.get("properties", {})
    )
    assert schema["$defs"]["GraphKnowledgeEntry"]["properties"]["evidence_key"] == {
        "$ref": "#/$defs/EvidencePassageKey"
    }
    assert "EvidencePassageKey" not in draft_schema["$defs"]


@pytest.mark.parametrize(
    ("reason", "message", "reports_usage"),
    [
        ("incomplete", "没有生成完整图谱", False),
        ("response_format", "无法解析为图谱数据", True),
        ("response_schema", "缺少图谱字段", True),
        ("knowledge", "规则引用须属于该步骤", True),
        ("extra", "包含未定义字段", True),
        ("graph_structure", "未通过结构校验", True),
        ("invalid_usage", "未返回有效用量", False),
    ],
)
def test_generation_reports_invalid_provider_output(pilot, monkeypatch, reason, message, reports_usage):
    headers = graph_fixtures.configure_graph_model(pilot)
    original = pilot["path"].read_bytes()
    call_count = 0

    def model(_config, body):
        nonlocal call_count
        call_count += 1
        response = graph_fixtures.graph_model_response(body)
        if not reports_usage:
            response["usage"] = None
        output = response["output"][0]["content"][0]
        graph = json.loads(output["text"])
        if reason == "incomplete":
            response["status"] = "incomplete"
        elif reason == "response_format":
            output["text"] = "{'private malformed output'"
        elif reason == "response_schema":
            graph.pop("steps")
            output["text"] = json.dumps(graph)
        elif reason == "knowledge":
            graph["steps"][0]["knowledge"] = [{"kind": "rule", "text": "private malformed output",
                                               "evidence_key": "other"}]
            output["text"] = json.dumps(graph)
        elif reason == "extra":
            graph["steps"][0]["private malformed output"] = "secret"
            output["text"] = json.dumps(graph)
        elif reason == "graph_structure":
            graph["scenarios"][0]["path"] = [{
                "key": "advance", "to_step": "undefined-step", "kind": "next",
                "condition": "Ready to proceed", "outcome": "Next",
                "evidence_keys": graph["steps"][0]["evidence_keys"],
            }]
            output["text"] = json.dumps(graph)
        return response

    monkeypatch.setattr(ai_gateway, "request_model", model)
    response = pilot["web"].post(f"{pilot['prefix']}/example/generation", json=pilot["scope"], headers=headers)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VKS_INVALID_INPUT"
    if reason in ("knowledge", "extra"):
        assert error["details"]["diagnosis"].startswith("steps[0]")
        reason = "response_schema"
    assert error["details"]["reason"] == reason
    assert message in error["message"]
    if reason == "graph_structure":
        assert error["details"]["diagnosis"] == "主流程引用了未定义的步骤"
    assert "private malformed output" not in response.text
    assert call_count == 1
    assert pilot["path"].read_bytes() == original
    with pilot["service"].db() as session:
        usage = session.scalar(select(ModelUsage))
        assert usage.state == "failed"
        if reports_usage:
            assert (usage.input_tokens, usage.output_tokens) == (100, 200)
        else:
            assert usage.input_tokens + usage.output_tokens == usage.reservation_tokens


@pytest.mark.parametrize("scene_key", [None, "active"])
def test_model_prompt_preserves_supported_forks_and_reuses_join(scene_key):
    config = {"model_id": "example", "protocol": "responses", "max_output_tokens": 800}
    sources = [{"passages": [{"key": "source-1-1", "text": "启用审核时需要通过审核"}]}]
    body = model_body(config, "收款", "调整流程", sources, model_schema(scene_key=scene_key))
    rules = body["input"][0]["content"]
    assert "同一步分流" in rules and "复用同一 to_step" in rules and "仅当原文支持" in rules
    assert ("重新生成仅限当前场景" in rules) == bool(scene_key)
