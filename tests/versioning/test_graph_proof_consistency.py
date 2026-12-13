from types import SimpleNamespace as Row

import pytest

from vks_api.association_text import normalize_citation_order
from vks_api.business_graph_generation import background_survives, gap_reviews
from vks_api.business_graphs import gap_tracking_id, graph_gap_key, selected_gap_status
from vks_api.graph_auto_evolution import _gap_passage


def test_progress_edits_do_not_transfer_a_verification_to_a_different_scope():
    original = Row(target_key="validate", question="如何校验区域？", missing_evidence="校验字段")
    followup = Row(target_key="validate", question=original.question, missing_evidence="失败后重选的实际回执")
    before, after = (Row(graph_key="page", gaps=[gap]) for gap in (original, followup))
    first, second = (graph_gap_key("page", gap) for gap in (original, followup))
    assert first != second
    assert gap_tracking_id("page", original) == gap_tracking_id("page", followup)
    record = {"auto_resolved_gaps": {first: "source"}}
    assert gap_reviews(before, after, record, {}) == {second: "scope_changed"}
    assert gap_reviews(before, before, record, {}) == {first: "proof_changed"}
    assert not gap_reviews(before, before, record, {first: "source"})
    after.gaps.append(original)
    assert second not in gap_reviews(before, after, record, {})


def test_export_respects_visibility_and_freeze():
    gap = Row(key="a", status="未补资料")
    rec = {"auto_resolved_gaps": {"a": "x"}, "gap_statuses": {"a": "已核实"}}
    assert selected_gap_status(rec, gap, {}, frozen=True) == "未补资料"
    assert selected_gap_status(rec, gap, {"x"}, frozen=True) == "已核实"
    assert selected_gap_status({"gap_reviews": {"a": "proof_changed"}}, gap, {}, frozen=False) == "待验证"


def test_separated_context_preserves_independent_changes_only():
    a, b = "办理前核对主体。", "完成后回查。"
    original = a + "\n| 其他单位 |\n" + b
    claim = a + " " + b
    assert background_survives(original, original.replace("单位", "计量单位"), claim, "异常回查")
    assert not background_survives(original, original + "\n" + a, claim, "异常回查")
    assert not background_survives(original, original + "\n禁止使用本流程", claim, "异常回查")
    assert not background_survives(original, original + "\nUNKNOWN 需要核实", claim, "UNKNOWN 处理")


def test_requests_cannot_resolve_themselves():
    assert not _gap_passage("补目标部署的入口请求、校验权限和写入结果。")
    assert not _gap_passage("报表数据和原单尚未逐项确认。")
    assert _gap_passage("超时后根据申请编号回查终态。")


def test_order_is_preserved_when_duplicate_citations_are_collapsed():
    assert normalize_citation_order("甲[2]乙[3]", ["A", "A", "B"]) == ("甲[1]乙[2]", ["A", "B"])
    with pytest.raises(ValueError):
        normalize_citation_order("甲[4]", ["A", "A"])


@pytest.mark.parametrize("text", [
    "补目标部署的入口请求与实际结果。",
    "数据映射尚未逐项确认。",
    "[K03] 实际结果是什么？",
    "## 后续事项\n\n待核对回执",
])
def test_legacy_matching_only_does_not_verify_a_question(text):
    gap = Row(key="a", status="未补资料")
    record = {"auto_resolved_gaps": {"a": "source"}, "gap_statuses": {"a": "已核实"}}
    evidence = {"source": Row(claim=text)}
    assert selected_gap_status(record, gap, evidence, frozen=False) == "待验证"
    assert selected_gap_status(record, gap, evidence, frozen=True) == "已核实"
    record["gap_statuses"]["a"] = "待验证"
    assert selected_gap_status(record, gap, evidence, frozen=True) == "待验证"
    evidence["source"].claim += "\n超时后使用原申请号回查终态。"
    assert selected_gap_status(record, gap, evidence, frozen=False) == "已核实"


def test_formula_loss_is_independent_of_character_count():
    from vks_api.association_text import reassociation_detail_loss

    old = "## 公式\n|100101|面积×单价|\n|100102|数量×单价|"
    longer = "详细操作说明。" * 80
    assert "公式编码" in reassociation_detail_loss(old, longer, "")
    assert reassociation_detail_loss(old, old + longer, "") is None
    assert reassociation_detail_loss(old, longer, "只保留操作说明") is None


def test_joint_evidence_is_order_independent_and_all_sources_must_be_visible():
    from vks_api.graph_proofs import combine, group_matches
    from vks_api.graph_auto_evolution import _confirmed_keys

    rows = [Row(id=i, key=k) for i, k in enumerate(["z", "a", "a"])]
    matches = {row.id: ["g"] for row in rows}
    for seq in [rows, rows[::-1]]:
        assert group_matches(seq, matches, lambda r: r) == {"g": ["a", "z"]}
    gap = Row(key="g", status="未补资料")
    evidence = {"a": Row(claim="成功时允许退款。"), "z": Row(claim="超时时禁止退款。")}
    joint = combine({"g": "z"}, {"g": "a"}, evidence)
    record = {"gap_proof_sets": joint}
    assert joint == {"g": ["a", "z"]}
    assert _confirmed_keys(joint, evidence) == ["g"]
    assert selected_gap_status(record, gap, evidence, frozen=False) == "已核实"
    assert selected_gap_status(record, gap, {"a": evidence["a"]}, frozen=True) == "未补资料"
    evidence["z"].claim = "成功时禁止退款。"
    assert selected_gap_status(record, gap, evidence, frozen=False) == "待验证"
    assert _confirmed_keys(joint, evidence) == []


def test_different_limits_require_review_only_in_same_scope():
    from vks_api.graph_proofs import contradictory

    assert contradictory(["首次开通最多5辆车。", "首次开通最多 6 辆车。"])
    assert not contradictory(["首次开通最多5辆车。", "续费最多6辆车。"])
    assert not contradictory(["首次开通最多5辆车。", "首次开通最多5.0辆车。"])


def test_withdrawing_a_member_drops_the_joint_decision():
    from copy import deepcopy
    from vks_api.business_graph_generation import retained_gap_proofs
    from vks_api.business_graph_contracts import GraphStep

    gap = Row(target_key="check", question="退款怎么核对", missing_evidence="回执", evidence_keys=["a"])
    key = graph_gap_key("refund", gap)
    step = GraphStep(key="check", module_key="payment", label="查单", action="核对回执", evidence_keys=["a", "b"])
    g = Row(graph_key="refund", gaps=[gap], steps=[step], transitions=[], effects=[], impacts=[], scenarios=[],
            data_objects=[], evidence=[Row(key="a", claim="回查原单"), Row(key="b", claim="核实结果")])
    proof = {key: ["a", "b"]}
    after = deepcopy(g)
    assert retained_gap_proofs(g, after, proof) == proof
    after.evidence.pop()
    assert not retained_gap_proofs(g, after, proof)


def test_manual_negative_exception_requires_review_even_if_prior_text_is_intact():
    from copy import deepcopy
    from vks_api.business_graph_generation import retained_gap_proofs
    from vks_api.business_graph_contracts import GraphStep

    gap = Row(target_key="check", question="退款怎么核对", missing_evidence="回执", evidence_keys=["a"])
    key = graph_gap_key("refund", gap)
    step = GraphStep(key="check", module_key="payment", label="查单", action="核对回执", evidence_keys=["a"])
    graph = Row(graph_key="refund", gaps=[gap], steps=[step], transitions=[], effects=[], impacts=[], scenarios=[],
                data_objects=[], evidence=[Row(key="a", claim="已付款时允许退款。")])
    after = deepcopy(graph)
    after.steps[0].evidence_keys.append("b")
    after.evidence.append(Row(key="b", claim="已付款时禁止退款。"))
    assert not retained_gap_proofs(graph, after, {key: "a"})
    assert retained_gap_proofs(graph, after, {key: "a"}, incoming={key: "b"}) == {key: "a"}


@pytest.mark.parametrize("claim", [
    "已有补充资料可供排查，仍需验证该缺口列出的业务条件和现场结果。",
    "[K03] 补目标部署的入口请求、服务端校验与权限结果。",
    "资料仅说明服务端会复查目录、区域和车辆，未列具体字段、接口或失败分支。",
])
def test_pending_descriptions_do_not_verify_legacy_gaps(claim):
    record = {"gap_proof_sets": {"a": ["fact", "note"]}, "gap_statuses": {"a": "已核实"}}
    gap = Row(key="a", status="未补资料")
    evidence = {"fact": Row(claim="目录无效时拒绝提交。"), "note": Row(claim=claim)}
    assert selected_gap_status(record, gap, evidence, frozen=False) == "待验证"
    assert selected_gap_status(record, gap, evidence, frozen=True) == "已核实"
    evidence["note"].claim += "\n[K03] 通行区域失效时，重新选择区域后方可提交。"
    assert selected_gap_status(record, gap, evidence, frozen=False) == "已核实"


def test_graph_restore_requires_complete_unambiguous_proofs():
    from vks_api.service import DomainError
    from vks_api.versioning.restore import _validate_graph_restore_proofs

    gap = Row(target_key="check", question="如何核对？", missing_evidence="回查入口")
    graph = Row(graph_key="example", gaps=[gap])
    key = graph_gap_key(graph.graph_key, gap)
    refs = {"left": Row(), "right": Row()}
    joint = {"gap_proof_sets": {key: ["left", "right"]}}
    _validate_graph_restore_proofs(joint, graph, refs)
    for record in [
        {"gap_proof_sets": {key: ["left", "missing"]}},
        {"auto_resolved_gaps": {"old-question": "left"}},
        {**joint, "auto_resolved_gaps": {key: "left"}},
    ]:
        with pytest.raises(DomainError) as error:
            _validate_graph_restore_proofs(record, graph, refs)
        assert error.value.code == "VKS_DEPENDENCY_CONFLICT"
