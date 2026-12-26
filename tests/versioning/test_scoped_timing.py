"""A schedule must prove the requested predicate for the named object and scope."""

from types import SimpleNamespace as Row

import pytest
from vks_api.graph_answer_coverage import requirements, scoped_requirements
from vks_api.graph_gap_context import inheritance_view
from vks_api.graph_gap_rules import rejection

QUESTION = "签收后，什么时候能在回执和台账中看到结果？"
MISSING = "待补该租户的回执触发规则、对应台账口径和同步时点。"
TRIGGER = "该租户回执触发规则要求签收成功后立即生成回执。"
BASIS = "该租户台账口径为只统计已签收的运单。"
SCHEDULE = "该租户每日09:30同步台账。"


@pytest.mark.parametrize("when", [
    "台账同步时点为每日09:30。",
    "台账每日09:30同步。",
    "每日09:30同步台账。",
    "在签收成功后的次日09:30同步台账。",
    "台账在签收成功后的次日09:30同步。",
    "签收成功后1至3分钟内同步台账。",
    "台账在签收后立即同步。",
    "台账同步时间为签收后。",
])
def test_subject_action_time_and_scope(when):
    quotes = [TRIGGER, BASIS, "本租户" + when]
    assert scoped_requirements(MISSING, quotes)
    assert rejection(QUESTION, quotes, missing=MISSING) is None
    assert rejection(QUESTION, ["".join(quotes)], missing=MISSING) is None


@pytest.mark.parametrize("when", [
    "该租户运单同步时点为每日09:30。",
    "该租户每日09:30同步回执。",
    "该租户旧台账每日09:30同步。",
    "该租户台账同步时间格式为每日09:30。",
    "该租户台账口径为已签收单且运单同步时点为每日09:30。",
    "该租户每日09:30刷新台账。",
    "该租户台账同步失败后一分钟重试。",
    "该租户台账同步时点未确认。",
    "该租户台账同步时点不是每日09:30。",
    "该租户台账同步时点为每日09:70。",
    "该租户台账同步时点为每日25:00。",
    "该租户台账同步时点为每日。",
    "该租户台账同步时点为每日09:30，仍待核对。",
    "该租户台账每日09:30同步，仅为观察到的样本。",
    "该租户现场实测台账09:30同步。",
    "该租户本次台账同步时点为09:30。",
    "该租户台账同步时点为每日09:30？",
    "其他租户每日09:30同步台账。",
    "目标项目每日09:30同步台账。",
    "每日09:30同步台账。",
    "该租户每日09:30同步。",
    "该租户台账同步时点为登记后一分钟。",
    "该租户台账同步时点为签收失败后一分钟。",
    "该租户台账同步时点为签收前一分钟。",
    "该租户签收前，立即同步台账。",
    SCHEDULE + "该租户台账每日10:30同步。",
])
def test_wrong_or_unresolved_predicate_cannot_borrow_timing(when):
    details = {}
    assert rejection(QUESTION, [TRIGGER, BASIS, when], missing=MISSING, diagnostics=details) == "insufficient"
    assert details["coverage_issue"] in {"scope_requirement", "unsupported_quote"}


def test_ellipsis_is_local_to_one_named_facet():
    joined = BASIS[:-1] + "，每日09:30同步。"
    assert rejection(QUESTION, [TRIGGER, joined], missing=MISSING) is None
    assert rejection(QUESTION, [TRIGGER, BASIS, "每日09:30同步。"], missing=MISSING)
    assert rejection(QUESTION, [TRIGGER, joined.replace("运单", "运单和入库单")], missing=MISSING)
    assert rejection(QUESTION, [TRIGGER, joined.replace("，", "。")], missing=MISSING)
    assert rejection(QUESTION, [TRIGGER, joined.replace("，", "，该环境")], missing=MISSING)


def test_each_requested_event_is_bound_to_its_outcome():
    timings = [r for r in requirements(QUESTION) if r.kind == "timing"]
    assert [(r.scope, r.subject, r.action) for r in timings] == [
        ("签收后", "回执", "可见"), ("签收后", "台账", "可见"),
    ]
    for wrong in ["签收失败后立即生成回执", "退货成功后立即生成回执", "签收成功后立即生成订单", "签收成功后重试"]:
        trigger = TRIGGER.replace("签收成功后立即生成回执", wrong)
        assert rejection(QUESTION, [trigger, BASIS, SCHEDULE], missing=MISSING)
    assert rejection(QUESTION, [TRIGGER, BASIS, SCHEDULE], missing=MISSING.replace("回执触发规则、", ""))
    assert rejection(QUESTION, [TRIGGER, SCHEDULE], missing=MISSING)


def test_bare_time_question_requires_an_event_and_a_value():
    for q in ("发货后，库存什么时候更新？", "发货后，何时更新库存？", "发货后什么时候更新库存？"):
        assert rejection(q, ["发货成功后立即更新库存。"]) is None
        assert rejection(q, ["发货成功后，库存一分钟内更新。"]) is None
        for wrong in ["发货后请查询库存更新记录。", "发货后立即更新运单。", "发货前立即更新库存。",
                      "故障后立即更新库存。", "库存更新时间参见文档。", "发货后一分钟重试。"]:
            assert rejection(q, [wrong]) == "insufficient"
    assert rejection("什么时候同步名单？", ["每日16:00同步名单。"]) is None
    assert rejection("什么时候同步名单？", ["每日16:00同步黑名单。"]) == "insufficient"


def test_when_question_protects_observations_on_an_incident_path():
    class Graph(Row):
        def model_copy(self, *, update):
            return Graph(**(vars(self) | update))

    def step(key, *refs):
        return Graph(key=key, evidence_keys=list(refs), knowledge=[], action="生成回执")

    edge = Row(kind="conditional", from_step="a", to_step="b", key="flow")
    gap = Row(question=QUESTION, target_key="a")
    before = Graph(steps=[step("a"), step("b")], evidence=[], gaps=[gap], transitions=[edge],
                   data_objects=[], effects=[], impacts=[], scenarios=[])
    record = Row(key="sample", claim="设备7751的采集时间为09:32:18。")
    after = before.model_copy(update={"evidence": [record], "steps": [step("a"), step("b", "sample")]})
    assert inheritance_view(before, after).steps == after.steps
    gap.question = "如何查询签收结果？"
    assert inheritance_view(before, after).steps == before.steps


@pytest.mark.parametrize("prefix,suffix", [
    ("", "，暂未生效。"),
    ("", "，具体时点未知。"),
    ("", "，待核对。"),
    ("", "，仅为一次观测样本。"),
    ("", "，不适用于本租户。"),
    ("", "，这是旧版规则。"),
    ("", "。该租户每日10:30同步台账。"),
    ("", "？"),
    ("其他租户称", "。"),
    ("待核对：", "。"),
    ("例子：", "。"),
    ("这只是观测样本，", "。"),
    ("仅一次观察到，", "。"),
    ("仅供参考，", "。"),
    ("若", "。"),
    ("旧规则中", "。"),
])
def test_a_resolved_substring_cannot_omit_a_qualifier(prefix, suffix):
    from vks_api.graph_review_citations import Support, resolve

    quotes = [TRIGGER, BASIS, SCHEDULE[:-1]]
    passages = [TRIGGER + BASIS + prefix + SCHEDULE[:-1] + suffix]
    item = {"question": QUESTION, "missing": MISSING, "excerpts": passages}
    assert len(resolve(item, [Support(evidence_id="C1", fact=q, quote=q) for q in quotes])) == 3
    assert rejection(QUESTION, quotes, missing=MISSING, passages=passages) == "insufficient"


def test_context_may_disprove_but_cannot_supply_a_missing_assertion():
    passage = TRIGGER + BASIS + "\n- " + SCHEDULE + "该租户每日10:30同步明细。"
    quotes = [TRIGGER, BASIS, SCHEDULE[:-1]]
    assert rejection(QUESTION, quotes, missing=MISSING, passages=[passage]) is None
    assert rejection(QUESTION, quotes[:2], missing=MISSING, passages=[passage]) == "insufficient"


@pytest.mark.parametrize("condition", ["若退款失败", "当签收失败", "的当签收失败", "如果签收失败", "假如改派", "若拒收，联系承运方"])
def test_conditional_scope_does_not_turn_into_an_unconditional_schedule(condition):
    conditional = SCHEDULE.replace("该租户", "该租户" + condition + "，")
    assert rejection(QUESTION, [TRIGGER, BASIS, conditional], missing=MISSING) == "insufficient"


@pytest.mark.parametrize("value", ["3至1分钟", "三至一分钟", "1.2到1.1小时", "上午15点", "下午18:30", "凌晨二十三时", "二十九时"])
def test_invalid_range_or_clock(value):
    assert rejection(QUESTION, [TRIGGER, BASIS, SCHEDULE.replace("每日09:30", value)],
                     missing=MISSING) == "insufficient"


@pytest.mark.parametrize("value", ["1至3分钟", "一至三分钟", "1.1到1.2小时", "上午九点", "下午6:30", "凌晨一时"])
def test_valid_range_or_clock(value):
    assert rejection(QUESTION, [TRIGGER, BASIS, SCHEDULE.replace("每日09:30", value)], missing=MISSING) is None


def test_a_named_inclusion_is_a_counting_basis():
    basis = "该租户台账口径包含已签收的运单。"
    assert rejection(QUESTION, [TRIGGER, basis, SCHEDULE], missing=MISSING) is None


@pytest.mark.parametrize("value", ["发票", "凭证", "未知", "未定义", "旧版规则", "错误"])
def test_scope_requires_an_actual_counting_basis(value):
    assert rejection(QUESTION, [TRIGGER, f"该租户台账口径为{value}。", SCHEDULE], missing=MISSING)


@pytest.mark.parametrize("outcome", ["销毁回执", "删除回执", "查旧回执", "生成旧回执", "停止显示回执", "生成回执记录"])
def test_trigger_requires_a_positive_predicate_and_whole_object(outcome):
    trigger = TRIGGER.replace("生成回执", outcome)
    assert rejection(QUESTION, [trigger, BASIS, SCHEDULE], missing=MISSING) == "insufficient"


def test_compact_outcome_needs_a_matching_explicit_label():
    for subject, accepted in (("票据", True), ("发票", False), ("选票", False), ("旧票", False)):
        question = QUESTION.replace("回执", subject)
        missing = MISSING.replace("回执", subject)
        trigger = TRIGGER.replace("生成回执", "出票").replace("回执", subject)
        assert (rejection(question, [trigger, BASIS, SCHEDULE], missing=missing) is None) == accepted
