"""Whole-source equivalence and counterexamples for automatic association renewal."""

import pytest
from vks_api.association_grounding import protected_passages, render_article, source_index
from vks_api.association_lineage import retained_codes
from vks_api.service import DomainError


def _row(content, rid="r"):
    return {"revision_id": rid, "name": "样本", "content": "## 样本\n\n总则。\n\n" + content}


def _renew(old, source):
    rows = [_row(source)]
    article = render_article({"s1": "@1 [1]"}, ["r"], source_index(rows), baseline=old, required=["r"])
    assert retained_codes(old, article, ["r"], rows)
    assert not retained_codes(old, "## 样本\n\n总则。 [1]", ["r"], rows)
    return article


@pytest.mark.parametrize(("old", "source"), [
    ("封存前，操作员必须核对编号。", "操作员在封存之前须核对编号。"),
    ("在交接之后，仓管员必须提交凭证。", "仓管员在交接后必须提交凭证。"),
    ("每批不得低于30件且不超过80件。", "每批至少30件且至多80件。"),
    ("若压力不超过3千帕，严禁开盖，紧急检修除外。", "如果压力≤3千帕，禁止开盖，紧急检修除外。"),
    ("每台仅允许登记1次。", "每台只允许登记1次。"),
])
def test_whole_authorized_passage_is_restored(old, source):
    text = _renew(old + "[1]", source + "请保存收据。")
    assert source + "请保存收据。 [1]" in text and old not in text


@pytest.mark.parametrize("replacement", [
    "仓管员", "封存后", "无需核对", "必须核对编号及姓名", "仅在封存前",
])
def test_moved_time_does_not_change_actor_condition_or_modality(replacement):
    old = "封存前，操作员必须核对编号。"
    source = "操作员在封存前须核对编号。"
    target = "操作员" if replacement == "仓管员" else "封存前" if "封存" in replacement else "须核对编号"
    with pytest.raises(DomainError):
        _renew(old, source.replace(target, replacement))


@pytest.mark.parametrize(("part", "changed"), [
    ("如果", "只有"), ("如果", "除非"), ("压力", "压差"), ("≤", "≥"), ("≤", "低于"),
    ("3", "3.0"), ("千帕", "帕"), ("禁止", "允许"), ("紧急检修", "任何检修"),
    ("，紧急检修除外", ""), ("，禁止开盖", "。禁止开盖"), ("开盖", "关盖"),
])
def test_condition_exception_quantity_and_direction_are_preserved(part, changed):
    old = "若压力不超过3千帕，严禁开盖，紧急检修除外。"
    source = "如果压力≤3千帕，禁止开盖，紧急检修除外。"
    with pytest.raises(DomainError):
        _renew(old, source.replace(part, changed))


def test_equivalent_rule_requires_the_original_source_position_and_scope():
    rule = "每班不超过3人。"
    slots = source_index([_row("仅限乙组：\n\n" + rule), _row("仅限甲组：\n\n" + rule, "other")])
    context = [{"position": 1, "revision_id": "r"}, {"position": 2, "revision_id": "other"}]
    old = "仅限甲组：\n\n每班至多3人。"
    with pytest.raises(DomainError):
        protected_passages(old + "[1]", list(slots), slots, revision_context=context)
    assert protected_passages(old + "[2]", list(slots), slots, revision_context=context) == {"other": {3}}


_OLD = "| 类别 | 公式 | 条件 | 单位 |\n|---|---|---|---|\n| 甲 | A×b | 重量至少3千克 | 元 [1] |"
_SOURCE = "| 类别 | 条件 | 计算式 | 单位 |\n|---|---|---|---|\n| 甲 | 重量不低于3千克 | A×b | 元 |"


def test_unique_column_reordering_retains_source_header_and_complete_row():
    text = _renew(_OLD, _SOURCE)
    assert _SOURCE.replace("元 |", "元 [1] |") in text


@pytest.mark.parametrize(("part", "replacement"), [
    ("条件", "例外"), ("甲", "乙"), ("元", "美元"), ("A×b", "A÷b"), ("A×b", "A×B"),
    ("A×b", "A×b+1"), ("不低于", "不高于"), ("千克", "克"), ("单位", "条件"),
])
def test_table_never_combines_or_weakens_cells(part, replacement):
    with pytest.raises(DomainError):
        _renew(_OLD, _SOURCE.replace(part, replacement))


@pytest.mark.parametrize(("old", "source"), [
    ("审核员须把进度设置为完成。", "审核员必须将进度设置为完成。"),
    ("如实登记后，操作员需核对凭证，且必须提交记录。", "操作员在如实登记后需要核对凭证并且须提交记录。"),
    ("若库存少于5件则必须补货。", "如果库存低于5件，必须补货。"),
    ("操作员在交接前必须核对编号。破损件除外。", "交接前，操作员须核对编号。破损件除外。"),
    ("费用=`A[1]×B`。向下取整。", "费用=`A[1]×B`。向下取整。"),
])
def test_combined_rule_keeps_all_actions_in_order(old, source):
    assert source in _renew(old + "[1]", source)


@pytest.mark.parametrize(("old", "source"), [
    ("操作员须核对凭证并且必须提交记录。", "操作员必须核对凭证或须提交记录。"),
    ("操作员须核对凭证并且必须提交记录。", "操作员必须提交记录且须核对凭证。"),
    ("审核员须把进度设置为完成。", "审核员须将完成设置为进度。"),
    ("费用=A[1]×B。", "费用=A×B。"),
    ("费用=`A[1]×B`。", "费用=`A×B`。"),
    ("费用=`A[1]×B`。", "费用=`A[2]×B`。"),
    ("费用=单价×数量。向下取整。", "费用=单价×数量。向上取整。"),
    ("费用=单价×数量。", "费用=单价×数量。向上取整。"),
    ("允许退款。破损商品除外。", "允许退款。生鲜商品除外。\n\n允许退货。破损商品除外。"),
    ("允许退款。破损商品除外。", "允许退款。\n\n允许退货。破损商品除外。"),
    ("允许提款。", "以下说法均错误。允许提款。"),
    ("允许提款。", "以下规则已作废。允许提款。"),
    ("允许提款。", "允许提款。该说法不成立。"),
    ("允许提款。", "允许提款。本条已废止。"),
    ("每次需核实。", "每次免核实。"),
    ("审核后方能提款。", "审核前即可提款。"),
    ("每次限三件。", "每次限八件。"),
    ("有效期三十日。", "有效期三日。"),
    ("费用=$2。", "费用=2。"),
    ("### 适用范围：夜班人员\n\n必须复核。", "### 适用范围：白班人员\n\n必须复核。"),
    ("### 试运行\n\n必须复核。", "### 生产环境\n\n必须复核。"),
])
def test_regressions_for_bound_qualifiers_and_formula_indices(old, source):
    with pytest.raises(DomainError):
        _renew(old + "[1]", source)


def test_plain_numeric_table_and_adjacent_exceptions_stay_bound():
    with pytest.raises(DomainError):
        _renew("| 参数 | 数量 |\n|---|---|\n| 样品 | 17 [1] |", "| 参数 | 数量 |\n|---|---|\n| 样品 | 18 |")
    slots = source_index([_row("允许退款。破损商品除外。"), _row("允许退货。", "other")])
    with pytest.raises(DomainError):
        protected_passages("允许退款。[1]破损商品除外。[2]", list(slots), slots)
    with pytest.raises(DomainError):
        protected_passages("允许退货。\n操作员。[1]", list(slots), slots)


@pytest.mark.parametrize(("old", "source"), [
    ("费用=数量[1]。[1]", "费用=数量。"),
    ("费用=数量[1]。[1]", "费用=数量[2]。"),
    ("费用=单价×数量。四舍五入。[1]", "费用=单价×数量。"),
    ("温度上限为20。单位：摄氏度。[1]", "温度上限为20。单位：华氏度。"),
    ("质量=毛重-皮重。以克为单位。[1]", "质量=毛重-皮重。以千克为单位。"),
])
def test_trailing_indices_units_and_rounding_are_protected(old, source):
    with pytest.raises(DomainError):
        _renew(old, source)


def test_scope_citation_cannot_be_borrowed_from_a_different_source():
    slots = source_index([_row("仅限甲组：\n\n必须复核。"), _row("仅限乙组：\n\n必须复核。", "other")])
    with pytest.raises(DomainError):
        protected_passages("仅限甲组： [2]\n\n必须复核。[1]", list(slots), slots)


def test_sequence_number_does_not_turn_descriptive_text_into_a_rule():
    from vks_api.association_protection import has_rules

    assert not has_rules("## 界面说明\n\n| 序号 | 位置 |\n|---|---|\n| 1 | 右侧 |")
    assert has_rules("| 序号 | 数量 |\n|---|---|\n| 1 | 17 |")


@pytest.mark.parametrize(("old", "source"), [
    ("", "咖啡样本可免检。"),
    ("", "仅适用于夜班。"),
    ("临时件可免检。", ""),
    ("仅适用于夜班。", ""),
    ("", "但临时件可跳过。"),
    ("临时编号不适用。", "\n\n允许登记。临时编号不适用。"),
])
def test_paraphrase_cannot_escape_an_adjacent_qualification(old, source):
    with pytest.raises(DomainError):
        _renew("封存前，操作员必须核对编号。" + old + "[1]", "操作员在封存之前须核对编号。" + source)


@pytest.mark.parametrize(("old", "source"), [
    ("### 夜班人员", "### 日班人员"),
    ("### 班组\n\n#### 零件", "### 班组\n\n#### 箱体"),
    ("限夜班。", "限白班。"),
    ("", "此项约定已取消。"),
])
def test_paraphrase_compares_all_parent_labels_and_local_scope(old, source):
    sep = "\n\n" if old.startswith("#") else ""
    with pytest.raises(DomainError):
        _renew(old + sep + "封存前，操作员必须核对编号。[1]", source + sep + "操作员在封存之前须核对编号。")


@pytest.mark.parametrize("suffix", ["[1][2]", "\n单据。[1]\n库存。[2]", "\n\n单据。[1]", "[1](../manual)"])
def test_paraphrase_never_borrows_one_of_multiple_possible_sources(suffix):
    slots = source_index([_row("单据。"), _row("操作员在封存之前须核对编号。", "other")])
    with pytest.raises(DomainError):
        protected_passages("封存前，操作员必须核对编号。" + suffix, list(slots), slots)


@pytest.mark.parametrize("headings", ["", "### 仅夜班\n\n", "### 仅夜班\n\n#### 危险品\n\n"])
def test_generated_title_and_attributed_heading_chain_round_trip(headings):
    old = source_index([_row(headings + "封存前，操作员必须核对编号。")])
    part = f"@{len(old['r'].blocks)} [1]"
    prior = render_article({"s1": part}, ["r"], old)
    source = headings + "操作员在封存之前须核对编号。"
    article = _renew(prior, source)
    assert "操作员在封存之前须核对编号。" in article
    if headings:
        with pytest.raises(DomainError):
            _renew(prior, source.replace("夜班", "白班"))
    if "危险品" in headings:
        with pytest.raises(DomainError):
            _renew(prior, source.replace("危险品", "普通品"))


def test_generated_heading_preserves_the_whole_source_table():
    old = source_index([_row(_OLD.replace(" [1]", ""))])
    prior = render_article({"s1": "@2 [1]"}, ["r"], old)
    assert _SOURCE.replace("元 |", "元 [1] |") in _renew(prior, _SOURCE)


@pytest.mark.parametrize("label", ["危险品", "非生产环境", "限夜班", "适用对象：夜班", "不再生效"])
def test_rendered_heading_must_still_be_present_in_the_same_source(label):
    original = "封存前，操作员必须核对编号。"
    revised = "操作员在封存之前须核对编号。"
    heading = f"### {label}\n\n"
    old = source_index([_row(heading + original)])
    prior = render_article({"s1": "@3 [1]"}, ["r"], old)
    assert revised in _renew(prior, heading + revised)
    for changed in (revised, original, "### 白班\n\n" + revised):
        with pytest.raises(DomainError):
            _renew(prior, changed)


def test_rendered_subheading_separates_its_table_from_an_unqualified_copy():
    heading = "### 危险品\n\n"
    old = source_index([_row(heading + _OLD.replace(" [1]", ""))])
    prior = render_article({"s1": "@3 [1]"}, ["r"], old)
    assert "危险品" in _renew(prior, heading + _SOURCE)
    with pytest.raises(DomainError):
        _renew(prior, _SOURCE)


def test_generated_rule_cannot_move_to_sibling_despite_identical_words():
    heading = "### 危险品\n\n"
    rule = "操作员必须核对编号。"
    old = source_index([_row(heading + rule)])
    prior = render_article({"s1": "@3 [1]"}, ["r"], old)
    assert rule in _renew(prior, heading + rule)
    with pytest.raises(DomainError):
        _renew(prior, heading + "简介。\n\n### 普通品\n\n" + rule)
