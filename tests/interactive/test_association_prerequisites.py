"""A compound rule must be witnessed by one intact passage of its own source."""

import pytest
from vks_api.association_grounding import protected_passages, render_article, source_index
from vks_api.association_lineage import retained_codes
from vks_api.service import DomainError

PRIOR = "单独提交申请不会直接生成凭证，仍须有有效的授权、适用期间及签名材料。"
SOURCE = "单独提交申请不会直接生成凭证；仍必须具备有效授权、适用期间和签名材料。"


def chapters(*texts):
    return [{"revision_id": str(i), "name": "办事指南", "content": "办理说明。\n\n" + text}
            for i, text in enumerate(texts, 1)]


@pytest.mark.parametrize(("old", "current"), [
    (PRIOR, SOURCE),
    (SOURCE, PRIOR),
    ("仅凭门票不能入场，必须同时提供身份证和预约记录。", "仅凭门票不能入场；须同时提供身份证及预约记录。"),
    ("印章无法单独证明身份；还务必核对有效的证件、照片以及原始记录。", "印章无法单独证明身份，还必须核对有效证件、照片与原始记录。"),
])
def test_all_requirements_retained_and_rechecked(old, current):
    old += "[1]"
    rows = chapters(current)
    slots = source_index(rows)
    assert protected_passages(old, ["1"], slots) == {"1": {2}}
    article = render_article({"s1": "@1 [1]"}, ["1"], slots, baseline=old, required=["1"])
    assert current + " [1]" in article
    assert retained_codes(old, article, ["1"], rows)
    assert not retained_codes(old, "办理说明。 [1]", ["1"], rows)
    assert not retained_codes(old, article, ["1"], chapters(current.replace("；", "；无需").replace("，", "，无需")))


@pytest.mark.parametrize(("before", "after"), [
    ("单独提交", "提交"), ("申请", "申请材料"), ("不会", "可能"), ("不会", "不能"),
    ("直接", ""), ("直接", "间接"), ("生成凭证", "撤销凭证"), ("凭证", "证件"),
    ("仍必须", "无需"), ("仍必须", "仍可"), ("仍必须", "仍必须同时"), ("具备", "找到"),
    ("有效授权", "授权"), ("有效授权", "失效授权"), ("适用期间", "有效时间段"),
    ("和", "或"), ("和", "和非"), ("签名材料", "签名材料之一"), ("签名材料", "任意材料"),
    ("、适用期间", ""), ("、适用期间", "、有效授权"), ("适用期间和签名材料", "签名材料和适用期间"),
    ("签名材料", "签名材料及身份证"), ("。", "？"), ("。", "，外地申请除外。"),
    ("。", "。此项要求已撤销。"), ("。", "。\n\n但临时申请不适用。"),
])
def test_never_infer_modality_time_inputs_or_alternatives(before, after):
    assert before in SOURCE
    with pytest.raises(DomainError, match="逐项核实"):
        protected_passages(PRIOR + "[1]", ["1"], source_index(chapters(SOURCE.replace(before, after))))


@pytest.mark.parametrize("text", [
    SOURCE + "\n\n" + SOURCE,
    SOURCE + "\n\n" + SOURCE.replace("必须", "无需"),
    "### 夜班\n\n" + SOURCE, "反例：\n\n" + SOURCE, "以下为已撤销的内容。\n\n" + SOURCE,
    SOURCE.replace("；", "。\n\n"), SOURCE.replace("；", "；[1]"),
])
def test_ambiguous_qualified_or_fragmented_source_is_not_a_witness(text):
    with pytest.raises(DomainError):
        protected_passages(PRIOR + "[1]", ["1"], source_index(chapters(text)))


@pytest.mark.parametrize("suffix", ["[1][2]", "[1]", "", "[2](link)", "`[2]`"])
def test_no_borrowed_missing_or_ambiguous_citation(suffix):
    slots = source_index(chapters("其他说明。", SOURCE))
    with pytest.raises(DomainError):
        protected_passages(PRIOR + suffix, list(slots), slots)
    assert protected_passages(PRIOR + "[2]", list(slots), slots) == {"2": {2}}


def test_no_selection_between_split_successors_or_optional_sources():
    slots = source_index(chapters(SOURCE, "其他说明。"))
    mapping = [{"position": 1, "revision_id": rid} for rid in slots]
    with pytest.raises(DomainError):
        protected_passages(PRIOR + "[1]", list(slots), slots, revision_context=mapping)
    with pytest.raises(DomainError):
        protected_passages(PRIOR + "[1]", ["2"], slots, revision_context=mapping[:1])


@pytest.mark.parametrize("prior", [SOURCE + "[1][2]", SOURCE.replace("；", "；[1]") + "[2]"])
def test_semicolon_does_not_let_an_exact_second_clause_replace_the_first(prior):
    first, second = SOURCE.split("；")
    slots = source_index(chapters(first + "。", second))
    with pytest.raises(DomainError) as error:
        protected_passages(prior, list(slots), slots, diagnostic=True)
    assert error.value.details["rule_gap"]["rule"] == prior
    slots = source_index(chapters(first.replace("不会", "会") + "；" + second))
    with pytest.raises(DomainError):
        protected_passages(SOURCE + "[1]", ["1"], slots)


@pytest.mark.parametrize("scope", ["限白班。", "仅限试点。", "新员工可免检。", "例外情况另有规定。", "暂时停用。"])
def test_never_discard_an_adjacent_condition_of_either_passage(scope):
    with pytest.raises(DomainError):
        protected_passages(scope + "\n\n" + PRIOR + "[1]", ["1"], source_index(chapters(SOURCE)))
    with pytest.raises(DomainError):
        protected_passages(PRIOR + "[1]", ["1"], source_index(chapters(scope + "\n\n" + SOURCE)))


def test_adjacent_paragraphs_cannot_cross_revisions_or_skip_an_intervening_rule():
    first, second = SOURCE.split("；")
    prior = first + "。[1]\n\n" + second + "[2]"
    split = source_index(chapters(first + "。", second))
    with pytest.raises(DomainError):
        protected_passages(prior, list(split), split)
    prior = prior.replace("[2]", "[1]")
    context = [{"position": 1, "revision_id": rid} for rid in split]
    with pytest.raises(DomainError):
        protected_passages(prior, list(split), split, revision_context=context)
    intervening = source_index(chapters(first + "。\n\n无需其他凭证。\n\n" + second))
    with pytest.raises(DomainError):
        protected_passages(prior, list(intervening), intervening)
    complete = source_index(chapters(first + "。\n\n" + second))
    assert protected_passages(prior, list(complete), complete) == {"1": {2, 3}}


@pytest.mark.parametrize("mark", ["；", "。"])
def test_question_cannot_prove_a_literal_assertion(mark):
    source = SOURCE.replace(mark, "？")
    with pytest.raises(DomainError):
        protected_passages(SOURCE + "[1]", ["1"], source_index(chapters(source)))
