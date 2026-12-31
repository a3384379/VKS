"""A moved source is a candidate, never automatic proof of equivalence."""

from types import SimpleNamespace

from vks_api.association_lineage import successors
from vks_api.interactive_ai import ChapterIndex, chapter_siblings

A = "零件入库需要登记批次、仓库和负责人，入库单确认之后不允许直接换库，必须先完成冲销。"
B = "出库前必须核对可用量、调拨单、复核人和收件地址，未复核的记录不能自动扣减库存。"


def chapter(name, content, doc="warehouse", level=2):
    return {"name": name, "revision_id": name, "document_revision_id": doc, "document_name": doc,
            "content": "#" * level + " " + name + "\n\n" + content}


def test_move_split_merge_and_ambiguous_repeated_passage():
    incoming = chapter("入库", A)
    outgoing = chapter("出库", B)
    merged = chapter("仓库工作流程", A + B)
    rows = [incoming, outgoing]
    assert successors("2. 入库", A, rows) == [incoming]
    assert successors("历史工作流", A + B, rows) == rows
    assert successors("入库", A, [merged]) == [merged]
    assert successors("出库", B, [merged]) == [merged]
    assert not successors("入库", A, [incoming, chapter("另一仓库", A)])
    assert not successors("入库", A, [chapter("入库", B)])
    assert not successors("工作流", A + B, [outgoing])


def test_unnumbered_peers_do_not_cross_a_parent_or_document():
    one, two = chapter("甲", A), chapter("乙", B)
    rows = [chapter("父章", "", level=1), one, chapter("子章", A, level=3),
            chapter("外部", B, doc="other"), two, chapter("另一父章", "", level=1), chapter("丙", A)]
    assert chapter_siblings(ChapterIndex(rows), one) == [one, two]
    assert chapter_siblings(SimpleNamespace(rows=rows), two) == [one, two]


def test_retention_checks_even_one_missing_code_and_never_infers_from_unrelated_tables():
    from vks_api.association_lineage import retained_codes

    table = "## 公式\n| 123456 | 费率 × 数量 |\n| 123457 | 实际费率 × 天数 |"
    sources = [chapter("示例", table)]
    assert retained_codes(table, table, ["示例"], sources)
    assert not retained_codes(table, table.replace("123457", "1234578"), ["示例"], sources)
    assert retained_codes(table, "", ["其他"], sources)


def test_correction_has_separate_budget_and_does_not_replay_a_transport_failure():
    import pytest
    from vks_api.interactive_ai import ReassociationInput
    from vks_api.knowledge_prototype_review import renew_preview
    from vks_api.service import DomainError

    calls, claims = [], []
    form = ReassociationInput.model_construct(instruction="核实")
    form._maintenance = True

    def run(actor, pid, request, **options):
        assert request._maintenance and options["preview"]
        calls.append(request.instruction)
        if len(calls) == 1:
            raise DomainError("VKS_INVALID_EVIDENCE", "missing",
                              details={"reason_code": "missing_citations", "positions": [2]})
        return {"can_confirm": True}

    engine = SimpleNamespace(reassociate=run)
    executor = SimpleNamespace(_claim_model=lambda *args: claims.append(args) is None)
    args = engine, None, "pid", form, None, executor, "key", False
    with pytest.raises(DomainError, match="missing"):
        renew_preview(*args)
    assert not claims and len(calls) == 1
    assert form._claim_correction([2]) and len(claims) == 1

    def offline(*args, **kwargs):
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "timeout", 503)

    engine.reassociate = offline
    with pytest.raises(DomainError, match="timeout"):
        renew_preview(*args)
    assert len(claims) == 1


def test_split_column_is_lossless_and_bibliography_is_not_a_body_citation():
    from vks_api.association_lineage import evidence_body, split_code_column
    from vks_api.interactive_ai import cited_sources

    text = (
        "## 换算公式\n\n| 类别及编码 | 换算 |\n|---|---|\n"
        "| 重量 `543210` | 实重 × 数量 [1] |\n\n## 依据\n- [2] 体积"
    )
    result = split_code_column(text)
    assert "| 重量 | `543210` | 实重 × 数量 [1] |" in result
    assert cited_sources(evidence_body(result), ["weight", "volume"]) == {"weight"}
    ambiguous = text.replace("重量", "重量 或 体积")
    assert split_code_column(ambiguous) == ambiguous


def test_correction_never_forwards_details_of_withheld_baseline():
    from vks_api.association_text import DETAIL_LOSS_PREFIX
    from vks_api.interactive_ai import ReassociationInput
    from vks_api.knowledge_prototype_review import renew_preview

    instructions = []
    form = ReassociationInput.model_construct(instruction="")
    form._maintenance = True

    def run(actor, pid, request, **options):
        instructions.append(request.instruction)
        return {"can_confirm": False, "unknowns": [DETAIL_LOSS_PREFIX + " old private text"]}

    executor = SimpleNamespace(_claim_model=lambda *args: True)
    result = renew_preview(SimpleNamespace(reassociate=run), None, "pid", form, None, executor, "key", False)
    assert not result["can_confirm"] and len(instructions) == 1
    assert instructions == [""]


def test_short_rules_must_match_in_full():
    candidate = chapter("退回", "禁止销毁。")
    assert successors("2.1 退回", "### 2.1 退回\n\n禁止销毁。", [candidate]) == [candidate]
    assert not successors("退回", "## 退回\n\n允许销毁。", [candidate])
    assert not successors("退回", "## 退回\n", [chapter("退回", "")])


def test_renamed_split_uses_stored_markdown_body_without_heading():
    from vks_api.documents import parse_sections

    rows = [chapter("入库", A), chapter("出库", B)]
    for title in ("## 历史工作流", "历史工作流\n==========", "   ### 历史工作流"):
        [prior] = parse_sections(f"{title}\n\n{A}{B}", "fallback")
        assert successors(prior["title"], prior["content"], rows) == rows
        assert not successors(prior["title"], prior["content"], rows[:1])


def test_split_keeps_short_parent_introduction_without_crediting_heading_as_prose():
    rows = [chapter("出入库流程", "**操作 · 条件**"), chapter("入库", A, level=3), chapter("出库", B, level=3)]
    assert successors("1. 出入库流程", "## 1. 出入库流程\n\n" + A + B, rows) == rows
    assert not successors("1. 出入库流程", "## 1. 出入库流程\n\n" + A + B, rows[:2])


def test_rewritten_table_requires_full_anchors_unique_title_and_values():
    from vks_api.association_lineage import anchored_group, relocated

    old = A + "核对 37 个零件。" + B + "[入库](in.md) [出库](out.md)"
    new = chapter("1. 仓库", A + "37 个零件核对完毕后分两批操作。[入库](in.md) [出库](out.md)")
    assert anchored_group("仓库", old, [new]) == [new]
    for bad in (new["content"].replace("37", "31"), new["content"].replace("out.md", "x.md")):
        assert not anchored_group("仓库", old, [dict(new, content=bad)])
    assert not anchored_group("仓库", old, [new, new])
    moved = chapter("仓库", old, doc="archive")
    assert relocated("2. 仓库", old, [moved]) == [moved]
    assert not relocated("2. 仓库", old, [moved, chapter("其他", old)])
    assert not relocated("仓库", old, [new])


def test_grouped_citations_exclude_links_code_and_orphans_and_resume_after_references():
    from vks_api.association_lineage import evidence_body
    from vks_api.association_text import prose_numbers

    body = ("条件[1、2]，结果【3】。\n\n[4,5](url) 和 `【6】`\n\n"
            "## 参考资料\n来源[7]\n### 子项\n说明[8]\n## 下一步\n完成[9, 10]\n\n[11][12]\n")
    assert list(prose_numbers(evidence_body(body))) == []
    assert list(prose_numbers(evidence_body("区间 [1,2] 参见 [3]"))) == ["3"]


def test_repair_permuted_ids_requires_independent_prose_and_unique_source_per_slot():
    from vks_api.association_repair import plan_order

    rows = [chapter("入库", A), chapter("出库", B)]
    plan = ["入库", "出库"]
    swapped = plan[::-1]
    parts = {"s1": A + " [1]", "s2": B + " [2]"}
    assert plan_order(swapped, plan, parts, rows) == plan
    assert plan_order(swapped, plan, parts, [rows[0], chapter("出库", A + B)]) is None
    assert plan_order(["其他", "出库"], plan, parts, rows) is None
    for first in (A + " [2]", A + " [1][2]", B + " [1]", "## " + A + " [1]"):
        assert plan_order(swapped, plan, {**parts, "s1": first}, rows) is None


def test_reference_definition_below_hidden_heading_keeps_numeric_link_opaque():
    from vks_api.association_lineage import evidence_body
    from vks_api.association_text import prose_numbers

    body = "操作[1][manual]，核对[2]。\n\n## 依据\n\n[manual]: /help\n"
    assert list(prose_numbers(evidence_body(body))) == ["2"]
