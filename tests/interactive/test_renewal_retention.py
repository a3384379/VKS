"""A valid selection can still omit an independently protected passage."""

import pytest
from vks_api.association_grounding import render_article, source_index, verify_article
from vks_api.association_lineage import retained_codes
from vks_api.service import DomainError


def chapter(content, rid="r"):
    return {"revision_id": rid, "name": "规则", "content": "## 规则\n\n" + content}


def selection(rows, *parts):
    order = [r["revision_id"] for r in rows]
    index = source_index(rows)
    article = render_article({f"s{i}": f"@{ids} [{i}]" for i, ids in enumerate(parts, 1)}, order, index)
    verify_article(article, order, index)
    return article


@pytest.mark.parametrize(("rule", "substitute"), [
    ("允许退款。", "不允许退款。"),
    ("不得退款。", "仅在封存后不得退款。"),
    ("每批最多3件。", "临时人员每批最多3件。"),
])
def test_a_valid_longer_passage_cannot_retain_a_shared_suffix(rule, substitute):
    rows = [chapter(rule + "\n\n" + substitute)]
    assert retained_codes(rule + "[1]", selection(rows, "1"), ["r"], rows)
    assert not retained_codes(rule + "[1]", selection(rows, "2"), ["r"], rows)
    assert not retained_codes(rule + "[1]", rule, ["r"], rows)


def test_row_and_header_must_come_from_the_same_table():
    first = "| 品类 | 上限 |\n|---|---|\n| 甲 | 10元 |\n| 乙 | 20元 |"
    second = "| 品类 | 下限 |\n|---|---|\n| 甲 | 10元 |"
    rows = [chapter(first + "\n\n" + second)]
    prior = first.rsplit("\n", 1)[0]
    assert retained_codes(prior, selection(rows, "1,2"), ["r"], rows)
    assert not retained_codes(prior, selection(rows, "2,3"), ["r"], rows)


def test_same_rule_under_another_scope_cannot_fill_a_gap():
    rows = [chapter("### 仅限夜班\n\n必须核验。\n\n可以离开。\n\n### 仅限白班\n\n必须核验。")]
    prior = "### 仅限夜班\n\n必须核验。[1]"
    assert retained_codes(prior, selection(rows, "2,5"), ["r"], rows)
    assert not retained_codes(prior, selection(rows, "3,5"), ["r"], rows)


def test_one_qualified_occurrence_cannot_also_be_a_standalone_rule():
    rows = [chapter("必须核验。\n\n### 仅限夜班\n\n可以离开。\n\n必须核验。")]
    old = "必须核验。[1]"
    assert retained_codes(old, selection(rows, "1,3,4"), ["r"], rows)
    assert not retained_codes(old, selection(rows, "3,4"), ["r"], rows)


def test_supplementary_chapters_cannot_supply_a_missing_rule_even_with_the_same_title():
    rows = [chapter("可以离开。\n\n禁止拆卸。"), chapter("禁止拆卸。", "other")]
    order = ["r", "other"]
    old = "不得拆卸。[1]"
    slots = source_index([*rows, chapter("无关资料。", "unused")])
    assert retained_codes(old, selection(rows, "2", "1"), ["r"], rows, ordered=order, index=slots)
    assert not retained_codes(old, selection(rows, "1", "1"), ["r"], rows, ordered=order, index=slots)
    assert not retained_codes(old, selection(rows, "2", "1"), ["r"], rows, ordered=order[::-1], index=slots)


def test_explicit_enumeration_survives_a_code_block():
    intro = "以下两项均为禁止操作："
    rows = [chapter(intro + "\n\n```\nignored\n```\n\n直接提交。\n\n绕过复核。")]
    text = selection(rows, "3")
    assert intro in text and "直接提交。" in text and "绕过复核。" in text


@pytest.mark.parametrize("indent", ["    ", "\t"])
def test_another_valid_citation_cannot_make_an_indented_code_block_citable(indent):
    rows = [chapter("总则。\n\n必须核验。")]
    text = selection(rows, "1,2").replace("必须核验。", indent + "必须核验。")
    with pytest.raises(DomainError):
        verify_article(text, ["r"], source_index(rows))
    assert not retained_codes("必须核验。[1]", text, ["r"], rows)


def test_legacy_comparison_cannot_substitute_for_a_required_source_or_citation():
    rule = "必须核验。"
    rows = [chapter(rule)]
    assert retained_codes(rule, rule, ["r"], rows)
    assert not retained_codes(rule, rule, ["r"], rows, ordered=["r"])
    assert not retained_codes(rule + "[1]", selection(rows, "1"), ["missing"], rows)
    assert not retained_codes(rule, rule, ["missing"], rows, ordered=["missing"])


def test_repeating_a_scoped_sibling_cannot_recover_an_earlier_standalone_rule():
    rows = [chapter("必须核验。\n\n### 仅限夜班\n\n可以离开。\n\n必须核验。")]
    scoped = selection(rows, "3,4")
    assert retained_codes("### 仅限夜班\n\n必须核验。[1]", scoped, ["r"], rows)
    assert not retained_codes("必须核验。[1]", scoped + "\n\n必须核验。 [1]", ["r"], rows)


@pytest.mark.parametrize("note", [
    "上述规则仅限夜班。", "此项要求不适用于夜班。", "但临时件可以跳过。",
    "该条已失效。", "临时件除外。", "例外：临时件。", "以上均为错误示例。",
    "前述要求已撤销。", "本规定只对晚班生效。",
])
def test_postscript_constrains_the_preceding_passage(note):
    rule = "操作员在封存之前须核对编号。"
    rows = [chapter(rule + "\n\n" + note)]
    article = selection(rows, "1")
    assert note in article
    assert retained_codes(article, article, ["r"], rows)
    assert not retained_codes("封存前，操作员必须核对编号。[1]", article, ["r"], rows)
    with pytest.raises(DomainError):
        verify_article(article.replace(note, ""), ["r"], source_index(rows))


@pytest.mark.parametrize("intro", [
    "以下要求已经废止。", "注意，只限夜班。", "错误说法。", "注意：",
])
def test_qualifying_preface_is_not_neutral_text(intro):
    rows = [chapter("总则。\n\n" + intro + "\n\n操作员在封存之前须核对编号。")]
    text = selection(rows, "3")
    assert intro in text
    assert retained_codes(text, text, ["r"], rows)
    assert not retained_codes("封存前，操作员必须核对编号。[1]", text, ["r"], rows)
    with pytest.raises(DomainError):
        verify_article(text.replace(intro + " [1]\n\n", ""), ["r"], source_index(rows))


@pytest.mark.parametrize("extra", ["另有通知。", "上述仅描述页面。", "以上仅介绍流程。"])
def test_neutral_following_paragraph_can_stay_outside_the_selection(extra):
    rows = [chapter("操作员在封存之前须核对编号。\n\n" + extra)]
    text = selection(rows, "1")
    assert extra not in text
    assert retained_codes("封存前，操作员必须核对编号。[1]", text, ["r"], rows)
