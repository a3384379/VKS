import pytest
from vks_api.graph_gap_rules import conflicts_with_quotes, substantive_quote, target_conflict


@pytest.mark.parametrize("action", ["释放库存", "同步订单状态", "撤销支付申请"])
@pytest.mark.parametrize("modal", ["禁止", "不得", "严禁", "不允许"])
@pytest.mark.parametrize(
    "layout",
    [
        "冻结期间{modal}{action}。",
        "冻结期间，{modal}{action}，转入待处理。",
        "> 1. 冻结期间：{modal}{action}；通知管理员",
    ],
)
def test_rule_comparison_respects_condition_and_action(action, modal, layout):
    quote = "冻结期间" + action
    opposite = layout.format(action=action, modal=modal)
    assert conflicts_with_quotes([quote], [opposite])
    assert target_conflict({"action": opposite}, [quote])
    assert not conflicts_with_quotes([quote], [opposite.replace("冻结期间", "解冻后")])
    assert not conflicts_with_quotes([quote], [opposite.replace(action, "打印清单")])
    assert not conflicts_with_quotes([opposite], [opposite])


@pytest.mark.parametrize(
    "value", ["累计运行 13 个用例，全部通过。", "复核记录：共 45 条，均通过。", "已上传 8 份附件、2 张截图。"]
)
def test_statistics_require_matching_question(value):
    assert not substantive_quote(value, "订单状态怎样更新？")
    assert substantive_quote(value, "数量是多少？")
    assert substantive_quote(value + "确认后同步订单状态。", "订单状态怎样更新？")


@pytest.mark.parametrize(
    "value", ["提交退款申请", "订单确认后提交申请", "每笔业务必须上传 2 份附件", "运行 8 个用例，提交退款申请"]
)
def test_reporting_verbs_can_be_business_actions(value):
    assert substantive_quote(value, "如何申请退款？")


@pytest.mark.parametrize(
    "value", ["当日运行 12 项回归，全部通过", "超时用例共 16 个，均已通过", "已补充源码依据，已提交报告"]
)
def test_report_topics_do_not_establish_a_business_condition(value):
    assert not substantive_quote(value, "超时后怎样处理申请？")


def test_explicit_scopes_on_both_sides_and_unrelated_followup():
    quotes = ["冻结期间，释放库存，记录处理时间。"]
    assert conflicts_with_quotes(quotes, ["冻结期间不得释放库存，改为人工确认。"])
    assert not conflicts_with_quotes(quotes, ["解冻后不得释放库存。"])
    assert not conflicts_with_quotes(["收银员允许撤销申请。"], ["管理员禁止撤销申请。"])
