from types import SimpleNamespace

import pytest
from vks_api.graph_reading import bulk_source, check_new_notes
from vks_api.service import DomainError


def node(text):
    note = SimpleNamespace(kind="rule", text=text, condition=None)
    return SimpleNamespace(key="step", action="核对收款", knowledge=[note])


@pytest.mark.parametrize("text", [
    "| 栏目 | 说明 |\n|---|---|\n| 金额 | 本金 |",
    "待技术确认：回调失败后是否自动重试",
    "为什么不能修改订单？",
    "~~~mermaid\nflowchart LR\nA --> B\n~~~",
])
def test_new_source_dump_rejected_without_blocking_old_graph(text):
    old = node(text)
    changed = node(text)
    changed.action = "人工调整后的说明"
    check_new_notes([changed], [old])
    with pytest.raises(DomainError) as failure:
        check_new_notes([changed])
    assert failure.value.details == {"step_key": "step", "field": "knowledge", "index": 0}


def test_single_fact_and_single_row_are_valid():
    assert not bulk_source("| 跨日 | 审批退款时必须核对原实收单。 |")
    check_new_notes([node("审批退款时必须核对原实收单。")])


def test_table_cannot_combine_independent_steps():
    from vks_api.graph_reading import focused_table

    table = "| 条件 | 操作 |\n|---|---|\n| 跨日 | 核对原单时检查日期 |"
    assert focused_table(table, "核对原单")
    assert not focused_table(table + "\n| 月末 | 汇总报表 |", "核对原单")
