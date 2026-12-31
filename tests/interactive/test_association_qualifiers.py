"""Source conditions survive passage recovery, confirmation and incremental retrieval."""

import pytest
from vks_api.association_expansion import expansion
from vks_api.association_grounding import indexed_chapter, render_article, source_index, verify_article
from vks_api.association_lineage import retained_codes
from vks_api.service import DomainError, sha


def chapter(text, key="r"):
    return {"revision_id": key, "name": "退款", "content": "## 退款\n\n" + text}


@pytest.mark.parametrize("claim", ["无需审核即可退款。", "- 无需审核即可退款。\n- 无需核对收款人。"])
@pytest.mark.parametrize("qualifier", ["以下为错误示例：", "**仅适用于演示环境：**"])
def test_only_whole_qualified_facts_can_be_restored_or_quoted(claim, qualifier):
    old = f"支持原路退款。\n\n{qualifier}\n\n{claim}"
    src = chapter(old)
    slots = source_index([src])
    prompt = indexed_chapter(src, slots)
    assert prompt["paragraph_count"] == 3 and "@3 " + claim in prompt["content"]
    for selection, prior in [("@1 [1]", old), ("@3 [1]", ""), (claim + " [1]", "")]:
        text = render_article({"s1": selection}, ["r"], slots, baseline=prior, required=["r"])
        assert f"{qualifier} [1]\n\n{claim} [1]" in text
        for edited in (
            text.replace(f"{qualifier} [1]\n\n", ""),
            text.replace(f"{qualifier} [1]", f"{qualifier} [1]\n\n支持原路退款。 [1]"),
            text.replace(f"{qualifier} [1]", f"{qualifier} [1]\n\n## 退款"),
        ):
            with pytest.raises(DomainError):
                verify_article(edited, ["r"], slots)


def test_nested_intro_precedes_exactly_the_chosen_table_rows():
    intro = "仅适用于试点：\n\n以下为错误示例："
    table = "| 操作 | 限制 |\n|---|---|\n| 新增 | 无需核实 |\n| 修改 | 无需审批 |\n| 删除 | 无需登录 |"
    slots = source_index([chapter(intro + "\n\n" + table)])
    article = render_article({"s1": "@4,5 [1]"}, ["r"], slots)
    assert "仅适用于试点：" in article and "以下为错误示例：" in article
    assert "新增" not in article and "修改" in article and "删除" in article
    with pytest.raises(DomainError):
        verify_article(article.replace("仅适用于试点： [1]\n\n", ""), ["r"], slots)


def test_no_prefix_jump_across_non_prose_blocks():
    src = chapter("错误示例：\n\n```\nignored\n```\n\n必须复核。")
    slots = source_index([src])
    assert render_article({"s1": "@2 [1]"}, ["r"], slots) == "## 退款\n\n必须复核。 [1]"


@pytest.mark.parametrize("marker", ["- ", "* ", "+ ", "> ", "1. ", "> 2) ", "  - > "])
def test_markdown_prefix_does_not_hide_a_retained_limit(marker):
    fact = "金额上限 5000 元，超过必须复核。"
    old = f"{marker}支持原路退款。\n{marker}{fact} [1]"
    sources = [chapter("支持原路退款。\n\n" + fact)]
    slots = source_index(sources)
    text = render_article({"s1": "@1 [1]"}, ["r"], slots, baseline=old, required=["r"])
    assert fact in text
    assert not retained_codes(old, text.replace(fact, ""), ["r"], sources)


@pytest.mark.parametrize(("original", "novel"), [
    ("上限为 1.0 万元", "上限为 10 万元"),
    ("金额>300元", "金额<300元"),
    ("金额 300 元", "金额 30 元"),
    ("金额为-50", "金额为+50"),
    ("金额为500", "金额为50"),
    ("上限为 3 万元", "上限为 3 美元"),
    ("单价×件数", "单价÷件数"),
])
def test_business_operators_do_not_collapse_in_retrieval(original, novel):
    rows = [
        chapter("退款审批" + original),
        chapter("退款审批" + original.replace(" ", ""), "same"),
        chapter("退款审批" + novel, "new"),
    ]
    assert expansion(rows, [sha("r")], {"r"}, "退款审批", [], authorized=rows) == [rows[0], rows[2]]


@pytest.mark.parametrize("intro", ["以下两项均为禁止操作：", "**下列 2 项禁止：**", "以下操作均不允许："])
def test_multi_paragraph_scope_survives_selection_and_confirmation(intro):
    slots = source_index([chapter(f"{intro}\n\n直接扣款。\n\n跳过复核。\n\n正常查询。")])
    for selection in ("@3 [1]", "@2,3 [1]", "跳过复核。 [1]"):
        text = render_article({"s1": selection}, ["r"], slots)
        assert intro in text
        with pytest.raises(DomainError):
            verify_article(text.replace(intro + " [1]\n\n", ""), ["r"], slots)
    if "两" in intro or "2" in intro:
        assert intro not in render_article({"s1": "@4 [1]"}, ["r"], slots)
