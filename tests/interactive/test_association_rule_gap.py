"""Diagnostics are local display hints. They never relax rule verification."""

import pytest
from vks_api.association_grounding import protected_passages, source_index
from vks_api.service import DomainError


def chapter(rid, name, content):
    return {"revision_id": rid, "name": name, "content": content}


def failure(prior, rows, *, context=None, required=None, **options):
    index = source_index(rows)
    with pytest.raises(DomainError, match="尚未逐项核实") as error:
        protected_passages(prior, required or list(index), index, revision_context=context, **options)
    assert error.value.code == "VKS_EVIDENCE_STALE" and error.value.status == 422
    return error.value.details


def test_only_explicit_request_returns_first_unverified_clause_and_its_own_source():
    prior = "读者必须登记。 [1]借书上限为 5 本。 [2]\n\n必须归还。 [1]"
    rows = [chapter("a", "读者", "读者必须登记。\n\n借书上限为 5 本。"),
            chapter("b", "借阅", "开放时段见公示。\n\n借书上限为 3 本。")]
    default = {"reason": "unverified_rule", "reason_code": "unverified_rule"}
    assert failure(prior, rows) == default
    assert failure(prior, rows, diagnostic=False) == default
    assert failure(prior, rows, diagnostic=True) == {
        **default,
        "rule_gap": {"rule": "借书上限为 5 本。 [2]",
                     "sources": [{"position": 2, "name": "借阅", "excerpt": "借书上限为 3 本。"}]},
    }


def test_split_old_positions_do_not_reveal_other_slots_or_optional_candidates():
    rows = [chapter("a", "分册一", "每次借书上限为 3 本。"),
            chapter("b", "分册二", "到期前须归还。"),
            chapter("c", "其他编号", "每次借书上限为 5 本。"),
            chapter("d", "非必需", "读者信息。")]
    context = [{"position": pos, "revision_id": rid, "name": "未校验的名称"}
               for pos, rid in [(1, "c"), (3, "a"), (3, "b"), (3, "d"), (3, "hidden")]]
    gap = failure("每次借书上限为 5 本。 [3]", rows, context=context, required=["c", "a", "b", "hidden"],
                  diagnostic=True)["rule_gap"]
    assert gap["sources"] == [
        {"position": 3, "name": "分册一", "excerpt": "每次借书上限为 3 本。"},
        {"position": 3, "name": "分册二", "excerpt": "到期前须归还。"},
    ]


@pytest.mark.parametrize("prior", ["须归还。", "须归还。 [3]", "须归还。 [0]"])
def test_unmapped_or_ambiguous_rule_discloses_no_source(prior):
    rows = [chapter("a", "借书", "书目。"), chapter("b", "续借", "资料。")]
    assert failure(prior, rows, diagnostic=True)["rule_gap"] == {"rule": prior, "sources": []}


def test_diagnostics_keep_scope_and_bound_response():
    prior = "仅限校内：\n\n借阅上限为 5 本。例外：假期不开放。 [1]"
    rows = [chapter(str(i), "章节" + "甲" * 400, "前言" * 500 + "借阅上限为 3 本。") for i in range(8)]
    context = [{"position": 1, "revision_id": r["revision_id"]} for r in rows]
    gap = failure(prior, rows, context=context, diagnostic=True)["rule_gap"]
    assert "仅限校内" in gap["rule"] and "例外：假期不开放" in gap["rule"]
    assert len(gap["sources"]) == 4
    for item in gap["sources"]:
        assert "借阅上限为 3 本。" in item["excerpt"]
        assert len(item["name"]) <= 160 and len(item["excerpt"]) <= 320


def test_success_is_identical_with_or_without_diagnostics():
    prior = "到期前须归还。 [1]"
    index = source_index([chapter("r", "借书", "到期前须归还。")])
    assert protected_passages(prior, ["r"], index, diagnostic=True) == protected_passages(prior, ["r"], index) == {"r": {1}}


def test_failed_calculation_row_keeps_its_header_and_original_operator():
    header = "| 编码 | 公式 |\n|---|---|"
    bad = "| 123457 | 数量 × 费率 [1] |"
    prior = header + "\n| 123456 | 实重 × 费率 [1] |\n" + bad
    current = prior.replace(" [1]", "").replace("数量 ×", "数量 ÷")
    gap = failure(prior, [chapter("a", "费用", current)], diagnostic=True)["rule_gap"]
    assert gap["rule"] == header + "\n" + bad
    assert gap["sources"][0]["excerpt"] == current


def test_candidate_quotation_keeps_governing_restriction():
    current = "以下为错误示例：\n\n允许直接借阅。"
    gap = failure("允许直接借阅。 [1]", [chapter("a", "借书", current)], diagnostic=True)["rule_gap"]
    assert gap["sources"][0]["excerpt"] == "以下为错误示例：\n允许直接借阅。"
