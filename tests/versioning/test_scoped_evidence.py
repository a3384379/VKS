"""Only direct source statements may satisfy enumerated deployment requirements."""

import pytest
from vks_api.graph_answer_coverage import scoped_requirements
from vks_api.graph_gap_rules import rejection

MISSING = "待补该租户的出库规则、库存更新时间。"
RULE = "该租户出库规则要求先扫码"
WHEN = "库存更新时间为发货后一分钟"


@pytest.mark.parametrize("citation", [
    RULE + "，库存更新时间已配置。",
    RULE + "，库存更新时间为一个字段。",
    RULE + "，库存更新时间格式为09:30。",
    RULE + "，库存更新时间为重试3次。",
    RULE + "，库存更新时间为待确认。",
    RULE + "，库存更新时间为定时。",
    RULE + "，库存更新时间不是发货后一分钟。",
    RULE + "，库存更新时间不在09:30。",
    RULE + "，库存更新时间需在1天后补充。",
    RULE + "，库存更新时间的登记期限为3天。",
    RULE + "，若库存更新时间为10:30则发出通知。",
    "该租户出库规则为暂缺，" + WHEN,
    RULE + "，其他公司" + WHEN,
    RULE + "，库存更新时间说明。",
    RULE + "，查询库存更新时间。",
    RULE + "，其他项目" + WHEN,
    RULE + "，该环境" + WHEN,
    RULE + "，外部租户" + WHEN,
    RULE + "，不属于该租户的" + WHEN,
    RULE + "，与另一租户共用的" + WHEN,
    RULE + "。" + WHEN,
    RULE + "；" + WHEN,
    RULE + "\n" + WHEN,
    RULE + "。\n# 该租户" + WHEN,
    RULE + "。该租户" + WHEN + "？",
    RULE + "。\n核对进度：该租户" + WHEN,
    "该租户出库规则说明，" + WHEN,
    "该租户出库规则：出库规则，" + WHEN,
    "该租户查看出库规则，" + WHEN,
    "该租户出库规则：，" + WHEN,
    "该租户出库规则已上传，" + WHEN,
    "并非该租户出库规则要求先扫码，" + WHEN,
])
def test_unproven_sibling(citation):
    assert not scoped_requirements(MISSING, [citation])
    assert rejection("出库规则是什么？", [citation], missing=MISSING) == "insufficient"


@pytest.mark.parametrize("quotes", [
    [RULE + "，" + WHEN],
    [RULE + "，库存更新在发货后一分钟。"],
    ["该租户出库规则要求双人确认，" + WHEN],
    [RULE, "当前租户" + WHEN],
    ["本租户的出库规则：先扫码，库存的更新时间是每日 09:30。"],
    ["该租户的出库规则为先扫码，发货后立即更新库存。"],
    ["对于该租户，出库时必须先扫码，库存更新时间为发货时。"],
    ["该租户出库规则禁止跳过扫码。", "本租户库存更新时间：14:30。"],
])
def test_scoped_values_can_be_joint_or_separate(quotes):
    assert rejection("出库规则是什么？", quotes, missing=MISSING) is None


@pytest.mark.parametrize("description", [
    "需要补充", "为不确定", "是由仓管负责维护", "需确认", "要求尚在讨论", "为草案", "应当制定",
])
def test_editing_or_pending_a_rule_does_not_establish_the_rule(description):
    evidence = "该租户出库规则" + description + "，" + WHEN
    assert not scoped_requirements(MISSING, [evidence])


def test_keep_the_requested_scope_of_each_item():
    missing = "待补该租户出库规则及目标环境的库存更新时间"
    wrong = RULE + "，" + WHEN
    assert not scoped_requirements(missing, [wrong])
    assert scoped_requirements(missing, [RULE, "本环境" + WHEN])
    assert not scoped_requirements(MISSING, [RULE, WHEN])
    assert scoped_requirements("其他一般说明", [WHEN])


def test_scope_does_not_override_conflict_or_question_checks():
    quote = "该租户出库规则必须先扫码，" + WHEN
    assert rejection("出库规则是什么？", [quote], missing=MISSING,
                     passages=["该租户出库规则禁止先扫码。"]) == "conflict"
    assert rejection("重试间隔多少秒？", [quote], missing=MISSING) == "insufficient"


@pytest.mark.parametrize("quote", [
    "Shipping interval.",
    "Shipping interval code is optional.",
    "Alternate shipping interval is weekly.",
    "Shipping is weekly.",
    "The interval is weekly.",
    "Shipping interval is pending confirmation.",
    "Shipping interval is not yet known.",
    "Shipping interval must be determined.",
    "Shipping interval is not weekly.",
    "Shipping interval is to be decided.",
    "Shipping interval is\nweekly.",
    "Shipping interval is weekly? Check with the carrier.",
    "# Shipping interval is weekly\nThe carrier has changed.",
    "Shipping interval is unavailable. Invoicing is monthly.",
])
def test_multiword_subject_needs_a_direct_statement(quote):
    assert rejection("Shipping interval?", [quote]) == "insufficient"


def test_direct_multiword_subject_is_checked_before_spaces_are_removed():
    quote = "The shipping interval is weekly."
    assert rejection("Shipping interval?", [quote]) is None
    assert rejection("Shipping interval?", [quote], missing=MISSING) == "insufficient"
