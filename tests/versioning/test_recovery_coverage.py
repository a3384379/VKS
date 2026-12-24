"""Scope, polarity and citation boundaries for recovery evidence."""
import pytest
from vks_api.graph_gap_rules import rejection

QUESTION = "服务端处理与异常回查"
WRITE = "服务端在事务内保存包裹批次和包裹明细。"


def check(*quotes, subject="包裹"):
    diagnostics = {}
    issue = rejection(QUESTION, list(quotes), target={"menu": subject}, diagnostics=diagnostics)
    return issue, diagnostics


@pytest.mark.parametrize("proof", [
    "包裹发送失败后，核对包裹批次的状态和回执。",
    "包裹发送失败。核对包裹批次的状态和回执。",
    "包裹发送失败。核对原批次的明细发送状态和回执。",
    "### 包裹无法发送\n\n按以下顺序检查：\n\n1. 包裹批次明细和渠道日志；\n2. 包裹发送状态。",
])
def test_same_incident_with_adjacent_instructions(proof):
    assert check(WRITE, proof) == (None, {})


@pytest.mark.parametrize("quotes", [
    ["发票开具失败后，核对发票明细和开票记录。"],
    ["包裹发送失败。核对发票明细和开票记录。"],
    ["包裹发送失败。不要核对包裹状态。"],
    ["包裹发送失败。核对包裹状态？"],
    ["包裹发送失败。", "核对原批次的包裹明细。"],
    ["包裹发送失败。测试通过。核对包裹明细。"],
    ["### 包裹无法发送\n按以下顺序检查：\n2. 包裹明细记录。"],
    ["### 包裹无法发送\n按以下顺序检查：\n1. 禁止核对包裹明细记录。"],
])
def test_context_cannot_cross_boundary(quotes):
    issue, info = check(WRITE, *quotes)
    assert issue == "insufficient"
    if info["coverage_issue"] != "unsupported_quote":
        assert info["missing_checks"] == ["failure_lookup"]


def test_missing_scope_and_unrelated_backend():
    read = "包裹超时后核对包裹轨迹。"
    assert check(WRITE, read, subject="")[1]["missing_checks"] == ["business_subject"]
    assert check("服务端写入发票记录。", read)[1]["missing_checks"] == ["server_action"]
