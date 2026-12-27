"""Bound excerpts prove a statement. Other authorized clauses can disprove it."""

import pytest
from vks_api.graph_answer_coverage import coverage_issue
from vks_api.graph_gap_rules import rejection

QUESTION = "签收后，什么时候能在回执和台账中看到结果？"
MISSING = "待补该租户的回执触发规则、对应台账口径和同步时点。"
RULE = "该租户回执触发规则要求签收成功后立即生成回执。"
BASIS = "该租户台账口径为只统计已签收的运单。"
WHEN = "该租户每日09:30同步台账。"
QUOTES = [RULE, BASIS, WHEN]
POSITIONS = [(0, 0), (0, len(RULE)), (0, len(RULE + BASIS))]


@pytest.mark.parametrize("quotes,unmet", [
    ([RULE], ["台账口径", "同步时点"]),
    ([WHEN], ["回执触发规则", "台账口径"]),
    ([BASIS, WHEN], ["回执触发规则"]),
    ([RULE.replace("签收成功后", "签收失败后"), BASIS, WHEN], ["回执触发规则"]),
    ([RULE, BASIS, WHEN.replace("台账", "订单")], ["同步时点"]),
    ([q.replace("该租户", "该环境") for q in QUOTES], ["回执触发规则", "台账口径", "同步时点"]),
])
def test_unmet_requirements_come_from_the_gap_in_order(quotes, unmet):
    details = {}
    assert rejection(QUESTION, quotes, missing=MISSING, passages=QUOTES, diagnostics=details) == "insufficient"
    assert details["missing_scope_requirements"] == unmet


@pytest.mark.parametrize("name", ["台账口径", "台账统计口径"])
@pytest.mark.parametrize("tail", ["", "为发票", "是错误", "：", "为说明", "未确认", "为统计口径"])
def test_full_label_does_not_supply_a_counting_verb(name, tail):
    quotes = [RULE, "该租户台账统计口径" + tail + "。", WHEN]
    assert rejection(QUESTION, quotes, missing=MISSING.replace("台账口径", name)) == "insufficient"


@pytest.mark.parametrize("label", ["台账口径", "台账统计口径"])
def test_full_and_short_labels_allow_actual_basis(label):
    quotes = [RULE, BASIS.replace("台账口径", label), WHEN]
    assert rejection(QUESTION, quotes, missing=MISSING) is None


def test_short_label_still_contradicts_a_full_label():
    missing = MISSING.replace("台账口径", "台账统计口径")
    quotes = [RULE, BASIS.replace("台账口径", "台账统计口径"), WHEN]
    assert rejection(QUESTION, quotes, missing=missing) is None
    passages = [*quotes, BASIS.replace("只统计", "不统计")]
    details = {}
    assert rejection(QUESTION, quotes, missing=missing, passages=passages, diagnostics=details) == "insufficient"
    assert details["missing_scope_requirements"] == ["台账统计口径"]


@pytest.mark.parametrize("claim,label", [
    ("该租户台账每日10:30同步。", "同步时点"),
    ("该租户台账同步时点不是每日09:30。", "同步时点"),
    ("该租户回执触发规则要求签收成功后不生成回执。", "回执触发规则"),
    ("该租户台账统计口径为不统计已签收的运单。", "台账口径"),
    ("该租户台账口径为排除已签收的运单。", "台账口径"),
])
def test_opposing_claim_in_an_uncited_chapter_is_still_checked(claim, label):
    details = {}
    assert coverage_issue(QUESTION, QUOTES, missing=MISSING, quote_positions=POSITIONS, diagnostics=details,
                          passages=["".join(QUOTES), claim]) == "scope_requirement"
    assert details["missing_scope_requirements"] == [label]


@pytest.mark.parametrize("unrelated", [
    "该环境台账每日10:30同步。", "该租户明细每日10:30同步。",
    "该租户台账口径为不统计已退货的运单。", "该租户回执触发规则要求退货成功后不生成回执。",
    "仅作示例：" + WHEN,
])
def test_unrelated_or_illustrative_claim_cannot_invalidate_a_bound_quote(unrelated):
    assert coverage_issue(QUESTION, QUOTES, missing=MISSING, quote_positions=POSITIONS,
                          passages=["".join(QUOTES), unrelated]) is None


@pytest.mark.parametrize("positions", [
    None, [], False, POSITIONS[:-1], POSITIONS + [(0, 0)], [(0, 1), *POSITIONS[1:]],
    [*POSITIONS[:2], (1, len("仅作示例："))], [*POSITIONS[:2], (-1, 0)], [*POSITIONS[:2], (2, 0)],
    [*POSITIONS[:2], (0, -len(WHEN))], [*POSITIONS[:2], (0,)], [*POSITIONS[:2], (True, 0)],
])
def test_ambiguous_or_incorrect_binding_cannot_bypass_an_omitted_qualifier(positions):
    assert coverage_issue(QUESTION, QUOTES, missing=MISSING, quote_positions=positions,
                          passages=["".join(QUOTES), "仅作示例：" + WHEN]) == "scope_requirement"


def test_maintenance_validates_qualifiers_outside_saved_retrieval_spans(monkeypatch):
    from types import SimpleNamespace

    from vks_api import maintenance_evidence as maintenance

    def check(prefix):
        original = [RULE, BASIS, prefix + WHEN]
        sources = []
        for i, line in enumerate(QUOTES):
            start = original[i].index(line)
            sources.append({"i": i, "source_span": {"start": start, "end": start + len(line)}})

        def validated(service, s, actor, pid, source, *, scopes=None):
            return None, SimpleNamespace(content=original[source["i"]])

        monkeypatch.setattr(maintenance, "validate_evidence_ref", validated)
        passages, positions = maintenance.original_context(
            None, None, None, None, sources, list(QUOTES), [(0, 0), (1, 0), (2, 0)]
        )
        assert positions[-1] == (2, len(prefix))
        return rejection(QUESTION, QUOTES, missing=MISSING, passages=passages, quote_positions=positions)

    assert check("生效规则。") is None
    assert check("仅作示例：") == "insufficient"


def test_rejection_uses_only_scope_ordinals_until_authorized_readback():
    from vks_api.graph_answer_coverage import scope_labels
    from vks_api.graph_gap_review import ReviewRun
    from vks_api.graph_review_citations import ReplyRejected

    error = ReplyRejected("insufficient_support", "需核对原文")
    assert rejection(QUESTION, [RULE], missing=MISSING, diagnostics=error.details) == "insufficient"
    run = ReviewRun("sample")
    run.locate("gap", error)
    saved = run.diagnostics["gap"]
    assert "missing_scope_requirements" not in saved and saved["missing_scope_indexes"] == [2, 3]
    assert scope_labels(QUESTION, MISSING, saved["missing_scope_indexes"]) == ["台账口径", "同步时点"]
