"""Pure synthetic contracts. Check proof, rendering and confirmation together."""

import pytest
from vks_api.association_grounding import protected_passages, render_article, source_index
from vks_api.association_lineage import retained_codes
from vks_api.service import DomainError

BEFORE = (
    "提交创建设备预约请求。[1]\n\n"
    "请求中的设备及预约期间需符合创建规则：设备支持该入口；长期类使用日格式。"
    "若预约时间与同站点已有期间重叠、同型号配置不一致、截止日早于开始日，或标签集合为空，请求会被拒绝。[1]\n\n"
    "本文仅介绍请求规则及结果检查依据。"
)
ROW = "| 新增设备预约 | 设备需支持该入口，长期类日格式，拒绝同站点预约时间交集、同型号配置不一致、截止日早于开始日和空标签集合。 | 用设备、预约期间核对新记录。 |"
TABLE = "| 业务请求 | 校验规则 | 结果 |\n|---|---|---|\n" + ROW
SIMPLE = "提交修改物品请求。[1]\n\n请求中的物品需符合修改规则：物品支持该操作。若名称重复或清单列表为空，请求被拒绝。[1]"
MATERIAL = "| 请求 | 规则 | 结果 |\n|---|---|---|\n| 修改物品 | 物品需支持该操作，拒绝名称重复或空清单列表。 | 用物品核对结果。 |"


def sources(*bodies):
    return [{"name": "接口说明", "revision_id": str(i), "content": "概述。\n\n" + body}
            for i, body in enumerate(bodies, 1)]


@pytest.mark.parametrize(("old", "source"), [(BEFORE, TABLE), (SIMPLE, MATERIAL)])
def test_request_list_preserves_the_whole_row(old, source):
    chapters = sources(source)
    index = source_index(chapters)
    assert protected_passages(old, ["1"], index) == {"1": {2}}
    article = render_article({"s1": "@1 [1]"}, ["1"], index, baseline=old, required=["1"])
    assert retained_codes(old, article, ["1"], chapters)
    assert not retained_codes(old, article.replace("拒绝", "接受"), ["1"], chapters)
    assert not retained_codes(old, "概述。[1]", ["1"], chapters)


@pytest.mark.parametrize(("value", "replacement"), [
    ("新增", "修改"), ("设备预约", "设备退订"), ("需支持", "支持"), ("需支持", "无需支持"),
    ("该入口", "该操作"), ("日格式", "月格式"), ("同站点", "同区域"), ("同型号", "同系列"),
    ("早于", "晚于"), ("早于", "不早于"), ("空标签集合", "空备注集合"), ("和空", "且空"),
    ("和空", "或非空"), ("拒绝", "不拒绝"), ("拒绝", "同时满足才拒绝"), ("拒绝", "可能拒绝"),
    ("预约期间", "其他期间"), ("校验规则", "错误示例"), ("标签集合。", "标签集合。夜班除外。"),
    ("同型号配置不一致、", ""), ("规则", "规则（仅限测试环境）"),
])
def test_contract_change_or_qualifier_blocks(value, replacement):
    assert value in TABLE
    with pytest.raises(DomainError, match="逐项核实"):
        protected_passages(BEFORE, ["1"], source_index(sources(TABLE.replace(value, replacement))))


@pytest.mark.parametrize("old", [
    BEFORE.replace("设备预约请求", "应急预约请求"),
    BEFORE.replace("若", "仅当"), BEFORE.replace("提交", "不提交"),
    BEFORE.replace("提交创建设备预约请求。[1]", "提交创建设备预约请求。[2]"),
    BEFORE.replace("同站点", "同站点以外"), BEFORE.replace("或标签", "且标签"),
    BEFORE.replace("本文仅介绍请求规则及结果检查依据", "管理员仅可查看规则"),
])
def test_prior_subject_and_conditions_must_match(old):
    with pytest.raises(DomainError):
        protected_passages(old, ["1"], source_index(sources(TABLE)))


def test_cannot_combine_or_choose_between_rows_or_revisions():
    for rows in [
        sources(TABLE + "\n" + ROW),
        sources(TABLE.replace("预约时间", "其他时间"), TABLE),
        sources(MATERIAL + "\n" + ROW.replace("同站点", "同区域")),
    ]:
        index = source_index(rows)
        with pytest.raises(DomainError):
            protected_passages(BEFORE, list(index), index)


def test_split_chapters_require_unique_action_not_just_one_matching_answer():
    split = [{"revision_id": i, "position": 1} for i in ("1", "2")]
    for second, permitted in [
        (MATERIAL.replace("修改物品", "新增物品"), True),
        (MATERIAL.replace("拒绝", "接收"), False),
        (MATERIAL, False),
    ]:
        index = source_index(sources(MATERIAL, second))
        if permitted:
            assert protected_passages(SIMPLE, list(index), index, revision_context=split) == {"1": {2}}
        else:
            with pytest.raises(DomainError):
                protected_passages(SIMPLE, list(index), index, revision_context=split)


@pytest.mark.parametrize(("verb", "label", "first", "second"), [
    ("创建", "借阅", "卡号", "书名"), ("新增", "选课", "学号", "课程"), ("提交", "演出", "场次", "座位"),
])
def test_endpoint_must_bind_fields_and_consume_all_extra_conditions(verb, label, first, second):
    # Regrouping stable input is allowed only with explicit and ordered term bindings.
    old = (
        f"提交{verb}{label}请求。[1]\n\n请求中的{first}及{second}需符合{verb}规则：{first}支持该操作。"
        f"如果{first}重复或{second}缺失，请求会被拒绝。[1]\n\n"
        f"前台的该入口会提交所选{second}及按{first}分组的{verb}信息，包含{first}、{second}。[1]"
    )
    body = (
        "| 请求 | 规则 | 结果 |\n|---|---|---|\n"
        f"| 前台→{verb}{label}，client.save 调用 POST /api/register。发送清单、所选 entryIds 和按{first}分组的"
        f"明细[]，各组有 groupKey/entryName。 | 接口→服务。{first}需支持该操作，拒绝{first}重复或{second}缺失。"
        f" | 用{first}及{second}核对结果。 |"
    )
    terms = (("entryIds", second), ("groupKey", first), ("entryName", second))
    rows = sources(body)
    index = source_index(rows, stable_source="1", terms=terms)
    assert protected_passages(old, ["1"], index) == {"1": {2}}
    article = render_article({"s1": "@1 [1]"}, ["1"], index, baseline=old, required=["1"])
    assert retained_codes(old, article, ["1"], rows, index=index, ordered=["1"])
    for variant in [
        source_index(rows), source_index(rows, stable_source="1"),
        source_index(rows, stable_source="1", terms=terms[:-1] + (("entryName", first),)),
    ]:
        with pytest.raises(DomainError):
            protected_passages(old, ["1"], variant)
    for a, b in [
        ("groupKey/entryName", "entryName/groupKey"), ("entryIds", "seatIds"), ("POST", "DELETE"),
        ("服务。", "服务。晚班业务。"), ("核对结果。", "核对结果。管理员可跳过。"),
        ("前台→", "管理台→"), ("缺失。", "缺失。该要求已废止。"),
    ]:
        assert a in body
        modified = source_index(sources(body.replace(a, b)), stable_source="1", terms=terms)
        with pytest.raises(DomainError):
            protected_passages(old, ["1"], modified)
