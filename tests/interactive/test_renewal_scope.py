"""Adversarial renewal selections, confirmed against the authorized source again."""

import pytest
from vks_api.association_grounding import protected_passages, render_article, source_index, verify_article
from vks_api.association_lineage import retained_codes
from vks_api.association_text import contains_formula, formula_anchors, formula_key
from vks_api.service import DomainError


def chapter(content, rid="r"):
    return {"revision_id": rid, "name": "样本", "content": "## 样本\n\n" + content}


def quote(source, selection, old=""):
    slots = source_index([chapter(source)])
    return render_article({"s1": selection + " [1]"}, ["r"], slots, baseline=old, required=["r"])


@pytest.mark.parametrize("end", ["。", "：", ""])
def test_scope_counts_list_items_and_ends_at_a_new_rule(end):
    intro = "以下两项均为禁止操作" + end
    for items in ("注销标记。\n\n跳过复核。", "- 注销标记。\n- 跳过复核。", "1. 注销标记。\n2. 跳过复核。"):
        source = f"{intro}\n\n{items}\n\n允许查询。"
        text = quote(source, "@3" if "\n\n" in items else "@2")
        assert intro in text and "跳过复核" in text
        with pytest.raises(DomainError):
            verify_article(text.replace(intro + " [1]\n\n", ""), ["r"], source_index([chapter(source)]))
        assert intro not in quote(source, "允许查询。")


def test_headings_notes_and_table_boundaries_survive_confirmation():
    source = ("### 仅适用于试运行\n\n#### 低温环境\n\n"
              "| 动作 | 说明 |\n|---|---|\n| 冷藏 | 允许存放 |\n| 冷冻 | 允许存放 |\n\n"
              "> 注：破损样品除外。\n\n### 正式运行\n\n允许查询。")
    slots = source_index([chapter(source)])
    position = next(i for i, block in enumerate(slots["r"].blocks, 1) if "冷冻" in block)
    text = quote(source, f"@{position}")
    for term in ("仅适用于试运行", "低温环境", "破损样品除外。", "| 动作 | 说明 |"):
        assert term in text
        with pytest.raises(DomainError):
            verify_article(text.replace(term, ""), ["r"], slots)
    last = quote(source, "允许查询。")
    assert "正式运行" in last and "仅适用于试运行" not in last


@pytest.mark.parametrize("altered", [
    "金额×费率+手续费", "系数×金额×费率", "金额×费率/100", "金额×费率²", "金额×费率元",
    "金额×费率，向下取整", "金额×费率（保留2位小数）", "金额×费率-1", "(金额×费率)×系数", "金额×费率**2",
])
def test_formula_is_a_complete_expression(altered):
    assert not contains_formula(formula_key(altered), formula_key("金额×费率"))
    assert contains_formula(formula_key("金额 * 费率。"), formula_key("金额×费率"))


def test_formula_case_function_and_precision():
    assert not contains_formula(formula_key("f(x)÷N"), formula_key("F(x)÷N"))
    old = "公式为 `ROUND(质量×系数, 2)`。"
    assert len(formula_anchors(old)) == 1
    [key] = formula_anchors(old)
    assert contains_formula(formula_key(old), key)
    assert not contains_formula(formula_key(old.replace(", 2", ", 3")), key)


def test_protected_restatement_requires_whole_authorized_rule():
    source = "查询样品。\n\n若温度超过 30 ℃，禁止入库，密封样本除外。"
    old = "如果温度超过30℃，不得入库，密封样本除外。[1]"
    text = quote(source, "@1", old)
    assert "密封样本除外" in text
    assert not retained_codes(old, quote(source, "@1"), ["r"], [chapter(source)])
    for changed in ("禁止", "30", "密封样本", "温度"):
        with pytest.raises(DomainError):
            quote(source.replace(changed, "错误值"), "@1", old)


def test_protected_fact_must_map_back_to_its_own_position():
    old = "不得开箱。[1]"
    index = source_index([chapter("允许开箱。"), chapter("禁止开箱。", "other")])
    context = [{"position": 1, "revision_id": "r"}, {"position": 2, "revision_id": "other"}]
    with pytest.raises(DomainError):
        protected_passages(old, list(index), index, revision_context=context)
    context[1]["position"] = 1
    assert protected_passages(old, list(index), index, revision_context=context) == {"other": {1}}


def test_uncertain_restatement_is_not_retired_silently():
    with pytest.raises(DomainError):
        quote("启动后将设备送检。", "@1", "启动后不允许直接送检。[1]")


def test_split_sources_keep_every_calculation_row_or_refuse_replacement():
    header = "| 编码 | 计算式 | 条件 |\n|---|---|---|\n"
    rows = [f"| {300000 + i} | 质量×系数 | 低温时，取整到{i}位 |" for i in range(40)]
    sources = [chapter("总则。\n\n" + header + "\n".join(rows[i::17]), str(i)) for i in range(17)]
    context = [{"position": i % 12 + 1, "revision_id": str(i)} for i in range(17)]
    old = "## 公式\n\n" + header + "\n".join(rows)
    ordered = [item["revision_id"] for item in sources]
    parts = {f"s{i+1}": f"@1 [{i+1}]" for i in range(17)}
    text = render_article(parts, ordered, source_index(sources), baseline=old, required=ordered, revision_context=context)
    assert all(row[:-1] in text for row in rows)
    assert retained_codes(old, text, ordered, sources, revision_context=context)
    for changed in ("×", "质量", "低温", "取整到0位", "300000"):
        altered = text.replace(changed, "替换", 1)
        assert not retained_codes(old, altered, ordered, sources, revision_context=context)
    sources[0]["content"] = sources[0]["content"].replace("质量×系数", "质量×系数+1")
    with pytest.raises(DomainError):
        render_article(parts, ordered, source_index(sources), baseline=old, required=ordered, revision_context=context)


def test_sibling_citations_do_not_license_cross_source_rules():
    first, second = chapter("不得开启。"), chapter("允许查阅。", "o")
    slots = source_index([first, second])
    assert protected_passages("禁止开启。[1]允许查阅。[2]", list(slots), slots) == {"r": {1}, "o": {1}}
    with pytest.raises(DomainError):
        protected_passages("禁止开启。[2]允许查阅。[1]", list(slots), slots)


def test_retained_intro_cannot_be_dropped_or_replaced_by_a_different_scope():
    source = "仅适用于演练：\n\n禁止拆卸。\n\n仅适用于正式运行：\n\n禁止拆卸。"
    article = quote(source, "@2")
    alternative = quote(source, "@4")
    assert retained_codes(article, article, ["r"], [chapter(source)])
    assert not retained_codes(article, alternative, ["r"], [chapter(source)])


def test_all_explicit_siblings_are_indivisible_on_confirmation():
    source = "以下两项均禁止。\n\n启动。\n\n关闭。"
    article = quote(source, "@2")
    assert "关闭。" in article
    with pytest.raises(DomainError):
        verify_article(article.replace("\n\n关闭。 [1]", ""), ["r"], source_index([chapter(source)]))


def test_only_nonassertive_writing_advice_is_ignored():
    old = "现有资料未说明可用条件。编写时不应仅凭名称补写规则。[1]"
    assert "打开。" in quote("打开。", "@1", old)
    with pytest.raises(DomainError):
        quote("打开。", "@1", "现有资料未说明可用条件，但访客不得打开。[1]")


@pytest.mark.parametrize(("old", "source"), [
    ("当气压大于12千帕时，严禁开阀。", "若气压超过12千帕，禁止开阀。"),
    ("仅限复核员，操作前务必确认。", "仅限复核员，操作前必须确认。"),
    ("如果在库，则不需要签收。", "若在库，无需签收。"),
    ("每台至多3个。", "每台不得超过3个。"),
])
def test_supported_restatement_restores_source_only(old, source):
    result = quote("总则。\n\n" + source, "@1", old + "[1]")
    assert source in result and old not in result


@pytest.mark.parametrize("old", ["不能申请。", "只读。", "请勿开盖。", "除临时人员外均可进入。"])
def test_protected_negation_and_exceptions_require_positive_support(old):
    with pytest.raises(DomainError):
        quote("总则。", "@1", old)


def test_formula_typography_does_not_erase_operators_currency_or_indices():
    assert formula_key("a**2**3") != formula_key("a23")
    assert formula_key("单价×$2") != formula_key("单价×2")
    assert formula_key("A[1]×B") != formula_key("A[2]×B")


@pytest.mark.parametrize("rule", ["仅值班员可以换班。", "非管理员无法修改。", "低温样本须冷藏。", "毛重-皮重。"])
def test_short_qualifiers_and_subtraction_are_not_dropped(rule):
    assert rule in quote("总则。\n\n" + rule, "@1", rule + "[1]")


@pytest.mark.parametrize("intro,divider", [("禁止操作：", ""), ("以下两项均为禁止操作。", "---\n\n")])
def test_prohibition_survives_dividers_and_uncounted_lists(intro, divider):
    source = intro + "\n\n注销标记。\n\n" + divider + "跳过复核。\n\n允许查阅。"
    assert intro in quote(source, "@3")
    assert intro not in quote(source, "@4")


def test_prior_condition_preserves_automatic_outcome():
    rule = "关闭账户后，系统自动清理临时文件。"
    assert rule in quote("总则。\n\n" + rule, "@1", rule + "[1]")
