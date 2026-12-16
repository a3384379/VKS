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


@pytest.mark.parametrize("operation", ["再次扣款", "自动恢复库存", "重复创建订单"])
@pytest.mark.parametrize("negative", ["不", "不再", "不得", "不允许", "禁止", "不能"])
def test_polarity_and_scopes(operation, negative):
    constraint = f"失败后，核对记录且不得{operation}"
    assert not conflicts_with_quotes([f"失败后，{negative}{operation}"], [constraint])
    assert conflicts_with_quotes([f"失败后，{operation}"], [constraint])
    assert not conflicts_with_quotes([f"成功后，{operation}"], [constraint])
    assert conflicts_with_quotes([f"失败后，{negative}{operation}"], [f"失败后，允许{operation}"])


def test_branch_conflict_is_scoped_to_the_changed_region():
    from types import SimpleNamespace

    from vks_api.graph_gap_rules import validate_branches
    from vks_api.service import DomainError

    class Fact(SimpleNamespace):
        def model_dump(self):
            return vars(self)

    def sample(action):
        begin = Fact(key="start", label="申请", evidence_keys=[])
        end = Fact(key="end", action=action, evidence_keys=[])
        edge = Fact(key="retry", kind="conditional", from_step="start", to_step="end", evidence_keys=[],
                    condition="失败后", outcome="再次扣款")
        return Fact(steps=[begin, end], transitions=[edge], scenarios=[], evidence=[])

    previous = sample("失败后禁止再次扣款")
    unchanged = sample("失败后禁止再次扣款")
    unchanged.title = "无关修改"
    validate_branches(unchanged, previous)
    with pytest.raises(DomainError) as error:
        validate_branches(sample("失败后不得再次扣款"), previous)
    assert error.value.details == {"branch_key": "retry", "from_step": "start", "to_step": "end",
                                   "conflicting_target": "end"}
    validate_branches(sample("失败后允许再次扣款"), previous)


def test_structured_branch_preserves_negation_after_non_temporal_condition():
    from vks_api.graph_gap_rules import branch_claim

    claim = branch_claim("账户异常", "不重复发放权益")
    assert not conflicts_with_quotes([claim], ["核对状态且不得重复发放权益"])
    assert conflicts_with_quotes([claim], ["允许重复发放权益"])
