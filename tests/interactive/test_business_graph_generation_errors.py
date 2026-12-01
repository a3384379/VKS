"""Model output failures remain visible without replacing a saved graph."""

import json

import pytest
from sqlalchemy import select

from tests.interactive.test_business_graphs import configure_graph_model, graph_model_response
from tests.interactive.test_business_graphs import materials as materials
from tests.interactive.test_business_graphs import pilot as pilot
from vks_api import ai_gateway
from vks_api.ai_gateway import ModelUsage


@pytest.mark.parametrize(
    ("reason", "message", "reports_usage"),
    [
        ("incomplete", "没有生成完整图谱", False),
        ("response_format", "无法解析为图谱数据", True),
        ("response_schema", "缺少图谱字段", True),
        ("graph_structure", "未通过结构校验", True),
        ("invalid_usage", "未返回有效用量", False),
    ],
)
def test_generation_reports_invalid_provider_output(pilot, monkeypatch, reason, message, reports_usage):
    headers = configure_graph_model(pilot)
    original = pilot["path"].read_bytes()
    call_count = 0

    def model(_config, body):
        nonlocal call_count
        call_count += 1
        response = graph_model_response(body)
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
        elif reason == "graph_structure":
            graph["default_scenario_key"] = "missing-scenario"
            output["text"] = json.dumps(graph)
        return response

    monkeypatch.setattr(ai_gateway, "request_model", model)
    response = pilot["web"].post(f"{pilot['prefix']}/example/generation", json=pilot["scope"], headers=headers)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VKS_INVALID_INPUT"
    assert error["details"]["reason"] == reason
    assert message in error["message"]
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
