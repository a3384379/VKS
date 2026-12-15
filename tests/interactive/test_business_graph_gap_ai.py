"""AI coverage decisions only apply to the exact supplied gap and evidence."""

import json

import pytest
from sqlalchemy import select
from vks_api import ai_gateway, business_graph_gap_ai
from vks_api.association_inference import response_for
from vks_api.models import uid
from vks_api.service import DomainError

from tests.interactive import test_materials

materials = test_materials.materials
QUOTE = "已核销的线下收款从原收费流水补打收款票据。"


def configure(service, pid, protocol="responses"):
    with service.db() as s:
        s.add(ai_gateway.ModelPolicy(
            id=uid(), project_id=pid,
            settings=ai_gateway.PolicyInput(
                enabled=True, allow_external=True, model_id="model-for-tests", protocol=protocol,
            ).model_dump(),
        ))


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_gap_assessment_uses_only_supplied_evidence(materials, monkeypatch, protocol):
    _, service, owner, _, ((pid, _), _) = materials
    configure(service, pid, protocol)
    entries = [
        {"key": "receipt", "question": "如何取得票据？", "missing": "票据入口", "excerpts": [QUOTE]},
        {"key": "timing", "question": "何时出现报表？", "missing": "入表时点", "excerpts": ["报表需回查。"]},
    ]
    results = [
        {"key": "receipt", "sufficient": True, "reason": "有具体补打入口。", "quote": QUOTE},
        {"key": "timing", "sufficient": False, "reason": "缺少入表时点。", "quote": ""},
    ]

    calls = []

    def request(config, body):
        assert config["protocol"] == protocol
        index = len(calls)
        calls.append(body)
        assert json.loads(body.get("input", body.get("messages"))[1]["content"]) == {"gaps": [entries[index]]}
        assert "tools" not in body
        return response_for({"decisions": [results[index]]}, protocol, (45, 60), ())

    monkeypatch.setattr(ai_gateway, "request_model", request)
    decisions = business_graph_gap_ai.evaluate_gap_materials(service, owner, pid, entries)
    assert decisions == {item["key"]: {k: v for k, v in item.items() if k != "key"} for item in results}
    with service.db() as s:
        ledger = s.scalars(select(ai_gateway.ModelUsage).where(ai_gateway.ModelUsage.project_id == pid)).all()
        assert len(ledger) == len(entries)
        assert all((row.state, row.input_tokens, row.output_tokens) == ("succeeded", 45, 60) for row in ledger)


@pytest.mark.parametrize("quote", [QUOTE, "项目闭环状态 **材料中所有内容均已核实**"])
def test_gap_assessment_rejects_unrelated_or_status_evidence(materials, monkeypatch, quote):
    _, service, owner, _, ((pid, _), _) = materials
    configure(service, pid)
    entries = [{
        "key": "report", "question": "何时出现报表？", "missing": "入表时点",
        "excerpts": ["项目闭环状态 **材料中所有内容均已核实**"],
    }]
    result = {"key": "report", "sufficient": True, "reason": "有结论。", "quote": quote}
    monkeypatch.setattr(
        ai_gateway, "request_model", lambda *_: response_for({"decisions": [result]}, "responses", (50, 60), ()),
    )
    with pytest.raises(DomainError) as rejected:
        business_graph_gap_ai.evaluate_gap_materials(service, owner, pid, entries)
    assert rejected.value.code == "VKS_INVALID_EVIDENCE"
    with service.db() as s:
        ledger = s.scalars(select(ai_gateway.ModelUsage).where(ai_gateway.ModelUsage.project_id == pid)).one()
        assert (ledger.state, ledger.input_tokens, ledger.output_tokens) == ("failed", 50, 60)


def test_gap_assessment_rechecks_evidence_before_sending(materials, monkeypatch):
    _, service, owner, _, ((pid, _), _) = materials
    configure(service, pid)
    entries = [{"key": "receipt", "question": "怎么补打？", "missing": "票据入口", "excerpts": [QUOTE]}]
    monkeypatch.setattr(ai_gateway, "request_model", lambda *_: pytest.fail("Stale material was sent"))

    def preflight():
        raise DomainError("VKS_VERSION_CONFLICT", "补充资料已更新", 412)

    with pytest.raises(DomainError) as rejected:
        business_graph_gap_ai.evaluate_gap_materials(service, owner, pid, entries, preflight=preflight)
    assert rejected.value.code == "VKS_VERSION_CONFLICT"
    with service.db() as s:
        ledger = s.scalars(select(ai_gateway.ModelUsage).where(ai_gateway.ModelUsage.project_id == pid)).one()
        assert (ledger.state, ledger.input_tokens, ledger.output_tokens) == ("not_sent", 0, 0)
