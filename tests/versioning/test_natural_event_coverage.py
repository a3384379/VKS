"""Equivalent expressions still bind the event, scope, target and timing."""

import pytest
from vks_api.graph_answer_coverage import coverage_issue, requirements, scope_labels
from vks_api.graph_gap_rules import rejection

QUESTION = "签收后，什么时候能在回执和台账中看到结果？"
MISSING = "待补该租户的回执触发规则、对应台账口径和同步时点。"
BASIS = "本租户台账只统计已签收的运单。"
WHEN = "本租户台账每日08:30同步。"
RULE = "本租户签收成功后立即生成回执。"


def check(rule, question=QUESTION, missing=MISSING, *, other=()):
    quotes = [rule, BASIS, WHEN]
    return rejection(question, quotes, missing=missing, passages=[*quotes, *other],
                     quote_positions=[(i, 0) for i in range(3)])


@pytest.mark.parametrize("term", [
    "签收后立即生成回执", "签收成功后生成回执", "签收完成后系统会立即生成回执",
    "签收后，系统立即生成回执", "签收后，回执立即生成", "签收后即时生成回执",
    "在签收成功后即可查看回执", "签收成功后回执立即可见", "回执在签收成功后立即生成",
    "签收后立即可见回执", "签收后1至3分钟内生成回执", "回执于签收后自动生成",
])
def test_positive_trigger_can_be_an_assertion_without_a_rule_heading(term):
    assert check("该租户" + term + "。") is None


@pytest.mark.parametrize("term", [
    "签收后，不能生成回执", "签收成功后未生成回执", "签收失败后生成回执", "签收前生成回执",
    "签收后生成旧回执", "签收成功后生成回执摘要", "签收后，尝试生成回执",
    "签收后可能生成回执", "签收后只开放生成回执入口", "签收后，回执尚不可见", "签收后销毁回执",
    "签收成功后立即撤销回执", "签收时立即生成回执", "签收成功后，其他租户立即生成回执",
    "签收后。立即生成回执", "签收成功后自动生成回执，此为旧版规则", "签收后3至1分钟内生成回执",
    "签收后立即生成回执，仅供参考", "签收后生成回执？", "签收后立即生成回执，但仍待确认",
    "签收后生成回执失败", "签收后生成回执的时间未知", "签收失败后，系统会立即生成回执",
])
def test_natural_phrasing_does_not_prove_wrong_or_unresolved_outcome(term):
    assert check("该租户" + term + "。") == "insufficient"


@pytest.mark.parametrize("other", [
    "该租户签收成功后不生成回执。", "该租户签收成功后，回执不会立即生成。",
    "该租户回执在签收成功后不会生成。", "该租户签收成功后1小时生成回执。",
    "该租户回执触发规则要求签收成功后禁止生成回执。",
])
def test_an_opposing_claim_can_veto_an_equivalent_positive(other):
    assert check(RULE, other=[other])


def test_equivalent_outcomes_are_not_competing_schedules():
    assert check(RULE, other=["该租户回执触发规则要求签收成功后立即生成回执。",
                              "该租户回执在签收成功后立即生成。",
                              "该租户退货成功后不生成回执。"]) is None


@pytest.mark.parametrize("question", [
    "签收后，回执与台账何时可见？", "签收后，什么时候在回执、台账中可见？",
    "签收后何时可见回执和台账？", "签收后，回执和台账什么时候能看到？",
    "签收后，什么时候能看到回执、台账？",
])
def test_each_asked_object_survives_reordered_timing_questions(question):
    assert [(r.subject, r.scope, r.action) for r in requirements(question)] == [
        ("回执", "签收后", "可见"), ("台账", "签收后", "可见"),
    ]
    assert check(RULE, question) is None
    assert rejection(question, [RULE, BASIS], missing=MISSING) == "insufficient"


def test_compact_outcome_stays_bound_to_the_exact_requested_object():
    for target in ("票据", "发票", "电子票据", "选票"):
        question, missing = (value.replace("回执", target) for value in (QUESTION, MISSING))
        issue = check("该租户签收成功后立即出票。", question, missing)
        assert (issue is None) == (target == "票据")
    assert check("该租户签收成功后立即生成票据。", QUESTION.replace("回执", "票据"),
                 MISSING.replace("回执", "票据")) is None


def test_natural_form_cannot_omit_a_trailing_qualifier():
    quotes = [RULE[:-1], BASIS, WHEN]
    assert coverage_issue(QUESTION, quotes, missing=MISSING, passages=[quotes[0] + "，仅为示例。", BASIS, WHEN],
                          quote_positions=[(0, 0), (1, 0), (2, 0)]) == "scope_requirement"


@pytest.mark.parametrize("missing", [
    "仓库处理流程。具体租户的出库规则、库存更新时间尚未纳入当前证据。",
    "指定租户尚未提供出库规则、库存更新时间。",
    "特定租户的出库规则、库存更新时间待核实。",
])
def test_prose_gap_requires_each_explicit_deployment_fact(missing):
    rule = "出库规则要求先扫码。"
    time = "库存更新时间为发货后一分钟。"
    question = "出库规则是什么？"
    details = {}
    assert rejection(question, [rule, time], missing=missing, diagnostics=details) == "insufficient"
    assert details["missing_scope_requirements"] == ["出库规则", "库存更新时间"]
    assert scope_labels(question, missing, [1, 2]) == ["出库规则", "库存更新时间"]
    assert rejection(question, ["本租户" + rule, "该租户" + time], missing=missing) is None
    for wrong in ("具体租户", "其他租户", "该项目"):
        assert rejection(question, ["本租户" + rule, wrong + time], missing=missing)


@pytest.mark.parametrize("facet, subject, action, wrong", [
    ("生成规则", "配送单", "生成", "显示"),
    ("生效条件", "保险单", "生效", "生成"),
    ("触发策略", "送达通知", "生成", "撤销"),
])
def test_named_rule_constrains_the_actual_outcome(facet, subject, action, wrong):
    question = f"出库后什么时候能看到{subject}？"
    missing = f"待补该项目{subject}{facet}。"
    source = f"该项目出库完成后{subject}立即{action}。"
    assert rejection(question, [source], missing=missing) is None
    assert rejection(question, [source.replace(action, wrong)], missing=missing) == "insufficient"
    assert rejection(question, [source.replace("出库完成", "入库完成")], missing=missing) == "insufficient"


def test_project_requirements_survive_a_generic_gap_status_summary():
    missing = "这里是常规业务说明。具体项目的数据权限、异常恢复及服务端写入验证尚未纳入本图谱证据。"
    assert scope_labels("查询流程", missing, [1, 2, 3]) == ["数据权限", "异常恢复", "服务端写入验证"]
    assert rejection("查询流程", ["查询流程要求先核对权限，失败时执行恢复并校验服务端写入。"],
                     missing=missing) == "insufficient"


@pytest.mark.parametrize("question", [
    "该租户的库存什么时候更新？", "对于指定租户，何时更新库存？", "请问当前租户库存何时更新？",
    "本租户发货后，什么时候更新库存？",
])
def test_an_explicit_scope_in_the_question_is_preserved_without_a_gap_label(question):
    fact = "发货后立即更新库存。"
    assert rejection(question, ["本租户" + fact]) is None
    for scope in ("", "该项目", "其他租户", "特定租户"):
        assert rejection(question, [scope + fact]) == "insufficient"
    assert rejection(question, ["本项目" + fact], missing="待补该项目库存更新时间。") == "insufficient"


@pytest.mark.parametrize("status", [
    "未执行", "未验证", "未发生", "未核对", "未完成", "没有实际执行过", "通用说明", "一般规则",
])
def test_an_assigned_status_cannot_prove_a_missing_deployment_fact(status):
    missing = "具体站点的发运验证尚未纳入当前资料。"
    question = "发运验证内容是什么？"
    positive = "该站点发运验证为按运单逐项核对出库流水"
    assert rejection(question, [positive], missing=missing) is None
    assert rejection(question, ["该站点发运验证为" + status], missing=missing) == "insufficient"
    assert rejection(question, [positive + "，" + status], missing=missing) == "insufficient"


@pytest.mark.parametrize("conjunction", ["与", "和"])
def test_mapping_is_a_single_relation_with_both_original_diagnostic_positions(conjunction):
    missing = f"当前租户中各列{conjunction}来源字段的映射、明细更新时间以及回单规则尚未逐项确认。"
    question = "如何关联数据？"
    relation = "各列与来源字段映射"
    assert scope_labels(question, missing, [1, 2, 3, 4]) == [relation, "明细更新时间", "回单规则"]
    assert scope_labels(question, missing, [2]) == [relation]
    assert scope_labels(question, missing, [3]) == ["明细更新时间"]
    assert scope_labels(question, "本租户的运单规则与通知触发策略及同步时点待确认。", [1, 2, 3]) == [
        "运单规则", "通知触发策略", "同步时点"
    ]


def test_relational_scope_needs_real_linkage_between_the_requested_endpoints():
    from vks_api.graph_answer_coverage import scoped_requirements

    missing = "当前租户中各列与来源字段的映射尚未逐项确认。"
    good = "本租户中各列和来源字段的映射为按运单编号逐条绑定。"
    assert scoped_requirements(missing, [good])
    for bad in (
        good.replace("本租户", "另一租户"), good.replace("来源字段", "配置字段"), good.replace("各列", "索引"),
        good.replace("按运单编号逐条绑定", "已完成"), good.replace("按运单编号", "不按运单编号"),
        "本租户各列为运单列表。本租户来源字段映射为按运单编号逐条绑定。",
    ):
        assert not scoped_requirements(missing, [bad])


@pytest.mark.parametrize("lookup", ["先查", "再查", "立即查"])
def test_short_lookup_requires_original_record_and_proven_incident(lookup):
    question = "服务端处理与异常回查"
    write = "服务端在事务内保存包裹批次和明细。"
    valid = f"提交超时{lookup}原包裹明细。"
    target = {"menu": "包裹"}
    assert rejection(question, [write, valid], target=target) is None
    for bad in (
        valid.replace("包裹", "合同"), valid.replace(lookup, "不能" + lookup),
        valid.replace("超时", "成功"), valid.replace("原包裹明细", "原包裹"),
        valid.replace("明细", "明细失败"), valid.replace("提交", "售后合同提交"),
    ):
        assert rejection(question, [write, bad], target=target) == "insufficient"


COMPARISON = "当前租户仓管员的入库与出库记录范围是否一致？"
ENDPOINTS = "该租户仓管员的入库与出库记录范围"


@pytest.mark.parametrize("result", ["一致", "相同", "完全一致", "不一致", "不同", "不完全一致", "有差异"])
def test_a_scoped_comparison_can_have_either_conclusion(result):
    quote = ENDPOINTS.replace("与", "和") + result + "。"
    assert rejection(COMPARISON, [quote], missing="需核对原始授权。") is None


@pytest.mark.parametrize("quote", [
    "遇到仓管员的入库与出库记录范围导致差异，先移除筛选再咨询运营。",
    "本租户遇到差异请检查仓管员的入库与出库记录范围。",
    "本租户请确认仓管员的入库与出库记录范围是否一致。",
    "本租户若仓管员的入库与出库记录范围不一致，先检查原始授权。",
    ENDPOINTS + "差异待核。",
    ENDPOINTS + "必须保持一致。",
    ENDPOINTS + "一致，尚未核实。",
    ENDPOINTS + "一致，差异待核。",
    ENDPOINTS + "一致吗？",
    ENDPOINTS.replace("该租户", "") + "一致。",
    ENDPOINTS.replace("该租户", "本项目") + "一致。",
    ENDPOINTS.replace("仓管员", "管理员") + "一致。",
    ENDPOINTS.replace("出库", "配送") + "一致。",
    ENDPOINTS.replace("入库与", "") + "一致。",
    "该租户仓管员拥有查询权限。仓管员的入库与出库记录范围一致。",
])
def test_advice_or_a_different_scope_cannot_resolve_a_comparison(quote):
    assert rejection(COMPARISON, [quote], missing="需要实际对照记录。") == "insufficient"


def test_a_scoped_comparison_needs_one_unambiguous_answer_even_without_a_gap_label():
    pos, neg = ENDPOINTS + "一致。", ENDPOINTS + "不一致。"
    assert rejection(COMPARISON, [ENDPOINTS + "差异待核。" + pos]) is None
    assert rejection(COMPARISON, [pos, neg]) is not None
    assert rejection(COMPARISON, [pos], passages=[pos, neg]) is not None
    assert rejection(COMPARISON, [pos], passages=["若" + pos]) == "insufficient"
    assert rejection(COMPARISON, [pos], passages=[pos, neg.replace("出库", "发货")]) is None
    question = "库存金额与明细金额是否相同？"
    assert rejection(question, ["库存金额与明细金额不同。"]) is None
    assert rejection(question, ["先查询库存金额与明细金额，再交财务复核。"]) == "insufficient"


@pytest.mark.parametrize("question, claim", [
    ("本租户库存通知发给谁？", "库存通知发给仓库管理员。"),
    ("本租户库存保存多少天？", "库存保存三十天。"),
])
def test_named_facts_and_measurements_cannot_borrow_a_scope_from_a_different_statement(question, claim):
    assert rejection(question, ["该租户" + claim]) is None
    assert rejection(question, [claim]) == "insufficient"
    assert rejection(question, ["本租户会导入员工。", claim]) == "insufficient"
    assert rejection(question, ["本项目" + claim]) == "insufficient"
