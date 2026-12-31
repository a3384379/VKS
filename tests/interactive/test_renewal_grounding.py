"""Keep source, business claim, and number aligned through renewal and confirmation."""

import pytest
from vks_api.association_grounding import missing_slots, render_article, source_index, verify_article
from vks_api.association_lineage import anchored_group, evidence_body, retained_codes
from vks_api.association_repair import plan_order
from vks_api.association_text import prose_numbers
from vks_api.service import DomainError


def row(name, body):
    return {"revision_id": name, "name": name, "content": f"## {name}\n\n{body}"}


A = "入库前必须登记批次。"
B = "出库后不得更改数量。"
SOURCES = [row("登记", A), row("复核", B)]
ORDER = ["登记", "复核"]


@pytest.mark.parametrize("first, second", [
    (A + " [2]", B + " [1]"),
    (B + " [1]", A + " [2]"),
    ("## 一、参考资料\n\n- [1] 登记", B + " [2]"),
    ("入库前无需登记批次。 [1]", B + " [2]"),
    ("允许区间 [1,2]", B + " [2]"),
    ("@0 [1]", "@1 [2]"),
    ("@1 [1]", "@1,1 [2]"),
])
def test_reject_misleading_or_unsupported_prose(first, second):
    with pytest.raises(DomainError, match="不一致"):
        render_article({"s1": first, "s2": second}, ORDER, source_index(SOURCES))


def test_tail_only_and_local_repair():
    slots = source_index(SOURCES)
    parts = {"s1": "@1 [1]", "s2": ""}
    assert plan_order(ORDER[:1], ORDER, parts, SOURCES) == ORDER[:1]
    assert not plan_order(ORDER[1:], ORDER, parts, SOURCES)
    assert missing_slots(parts, ORDER[:1], ORDER, slots) == [2]
    parts["s2"] = "@1-2 [2]"
    assert missing_slots(parts, ORDER, ORDER, slots) == [2]
    parts["s2"] = "@1 [2]"
    text = render_article(parts, ORDER, slots)
    assert A + " [1]" in text and B + " [2]" in text
    with pytest.raises(DomainError):
        verify_article(text.replace("必须", "禁止"), ORDER, slots)


def test_source_conflict_even_when_both_statements_are_quoted():
    slots = source_index([SOURCES[0], row("复核", "入库前禁止登记批次。")])
    with pytest.raises(DomainError):
        render_article({"s1": "@1 [1]", "s2": "@1 [2]"}, ORDER, slots)


def test_heading_number_does_not_confirm_a_missing_quantity():
    common = "出库前核对可用库存、调拨单、复核人和收件地址，未复核的记录不能自动扣减库存。"
    links = "[仓库](store.md) [流程](guide.md)"
    prior = common + "运输上限为 37 箱。" + links
    assert not anchored_group("运输", prior, [row("37. 运输", common + "改按车位计算。" + links)])
    assert not anchored_group("运输", prior, [row("运输", common + "限 37 吨。" + links)])


def test_rows_share_a_header_and_keep_literal_intervals():
    table = "| 操作 | 限制 |\n|---|---|\n| 新增 | [1,2] |\n| 更新 | 只能一次 |\n| 发货 | 已付款 |"
    slots = source_index([row("动作", table)])
    text = render_article({"s1": "@1-2 [1]"}, ["动作"], slots)
    assert text.count("| 操作 |") == 1 and "[1,2]" in text and "发货" not in text
    assert list(prose_numbers(evidence_body(text))) == ["1", "1"]
    with pytest.raises(DomainError):
        verify_article(text.replace("一次", "两次"), ["动作"], slots)


def test_formula_keeps_operands_conditions_and_units_in_the_same_row():
    table = "| 编码 | 规则 |\n|---|---|\n| 123456 | 正常时单价 × 件数，单位元 |\n| 123457 | 破损时免收 |"
    rows = [row("计算公式", table)]
    original = rows[0]["content"]
    text = render_article({"s1": "@1 [1]"}, ["计算公式"], source_index(rows))
    assert retained_codes(original, text, ["计算公式"], rows)
    for old, new in [("×", "÷"), ("元", "万元"), ("正常", "异常"), ("件数", "箱数"), ("免收", "照收")]:
        assert not retained_codes(original, text.replace(old, new), ["计算公式"], rows)


def test_link_lists_and_code_are_not_citable_blocks():
    slots = source_index([row("索引", "[资料](a.md)、[说明](b.md)\n\n```\n示例\n```")])
    assert not slots["索引"].blocks


def test_relative_destinations_stay_in_source_document():
    slots = source_index([row("示例", "详情见[说明](说明.md#step)，另见[外部](https://example.org)。")])
    text = render_article({"s1": "@1 [1]"}, ["示例"], slots)
    assert text == "## 示例\n\n详情见说明，另见[外部](https://example.org)。 [1]"


def test_stage_receipts_bind_patch_to_scope_without_retaining_content():
    from vks_api.interactive_ai import ReassociationInput

    def receipts(owner):
        form = ReassociationInput.model_construct()
        form._maintenance = True
        form._record_reservation("usage1", {"content": A}, scope=[owner, "binding-policy", 5])
        form._record_reservation("usage2", {"content": B}, [2])
        return form._receipts

    first, patch = receipts("owner")
    assert first["stage"] == "renewal" and patch["stage"] == "supplement"
    assert patch["positions"] == [2] and patch["usage_id"] == "usage2"
    assert A not in str(first) and B not in str(patch)
    assert receipts("another")[1]["input_sha256"] != patch["input_sha256"]


@pytest.mark.parametrize("body, stripped", [
    ("错误规则：未审核也允许退款。", "未审核也允许退款。"),
    ("以下说法均错误。无需核对身份。", "无需核对身份。"),
    ("操作说明：允许退款。必须先复核。", "允许退款。"),
])
def test_legacy_answer_cannot_drop_context(body, stripped):
    slots = source_index([row("退款", body)])
    with pytest.raises(DomainError):
        render_article({"s1": stripped + " [1]"}, ["退款"], slots)
    full = render_article({"s1": "@1 [1]"}, ["退款"], slots)
    with pytest.raises(DomainError):
        verify_article(full.replace(body, stripped), ["退款"], slots)


def test_legacy_answer_restores_label_and_qualifying_title_on_edit():
    slots = source_index([row("错误示例", "操作说明：直接扣款。")])
    text = render_article({"s1": "直接扣款。 [1]"}, ["错误示例"], slots)
    assert text == "## 错误示例\n\n操作说明：直接扣款。 [1]"
    for removed in ("## 错误示例\n\n", "操作说明："):
        with pytest.raises(DomainError):
            verify_article(text.replace(removed, ""), ["错误示例"], slots)


def test_restore_still_verified_conditions_and_uncoded_calculation_only():
    paragraphs = ["支持原路退款。", "金额上限 5000 元，超过必须复核。", "金额计算公式为 单价×件数。", "每日上限 5000 笔。"]
    sources = [row("退款", "\n\n".join(paragraphs))]
    prior = "".join(paragraphs[:3]) + "旧例外已撤销。[1]"
    slots = source_index(sources)
    selected = {"s1": "@1 [1]"}
    short = render_article(selected, ["退款"], slots)
    assert not retained_codes(prior, short, ["退款"], sources)
    text = render_article(selected, ["退款"], slots, baseline=prior, required=["退款"])
    assert "旧例外" not in text and paragraphs[3] not in text
    assert retained_codes(prior, text, ["退款"], sources)
    for part in paragraphs[1:3]:
        assert part in text
        assert not retained_codes(prior, text.replace(part, ""), ["退款"], sources)


def test_keep_only_matching_formula_row_under_shared_header():
    table = "| 动作 | 计算公式 |\n|---|---|\n| 发货 | 单价 × 箱数 |\n| 入库 | 库位 × 天数 |"
    sources = [row("仓储", table)]
    prior = "发货时核对费用。\n\n" + table.rsplit("\n", 1)[0]
    output = render_article({"s1": "@1 [1]"}, ["仓储"], source_index(sources), baseline=prior, required=["仓储"])
    assert "发货" in output and "入库" not in output
    assert retained_codes(prior, output, ["仓储"], sources)


def test_shared_number_or_identical_claim_in_another_source_cannot_cover_edits():
    same = "单笔上限 5000 元，超过必须复核。"
    sources = [row("入口", "办理原路退款。\n\n" + same), row("独立示例", same)]
    order = ["入口", "独立示例"]
    index = source_index(sources)
    text = render_article({"s1": "@1 [1]", "s2": "@1 [2]"}, order, index)
    assert not retained_codes(same, text, order, sources)
