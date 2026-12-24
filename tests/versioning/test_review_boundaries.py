"""Independent cross-product, conflict trace, history and background write regressions."""

from uuid import uuid4

import pytest
from vks_api.graph_gap_rules import conflicts_with_quotes, rejection
from vks_api.graph_source_text import at_metadata_line, metadata
from vks_api.models import Job

from tests.interactive.test_business_graph_authoring import authoring
from tests.versioning import test_review_citations as fixtures
from tests.versioning.test_gap_acceptance import prepare
from tests.versioning.test_graph_auto_evolution import import_document
from tests.versioning.test_review_citations import ANSWER, data, evidence, gap, model, overview

x, auto, pilot, materials = fixtures.x, fixtures.auto, fixtures.pilot, fixtures.materials

# Fictional dispatch system. Three independent business objects and five
# optional details. The response is complete exactly when all three are covered.
QUESTION = "仓库、渠道及运单校验的具体字段、接口和失败处置是什么？"
REFERENCES = [
    "| 仓库 | 字段 warehouseId 必填，必须属于当前租户。 |",
    "| 渠道 | 调用 /api/routes 获取已开通列表。 |",
    "| 运单 | 授权范围 | 运单校验失败后停止发货。不能用默认范围替代授权范围。 |",
    "通过审核后根据任务编号查询处理结果。",
    "已执行 67 项测试，全部通过。覆盖仓库、渠道及运单。",
    "操作成功后保留原始凭据并更新处理状态。",
    "系统需要将提交结果通知发起人员。",
    "审批通过后应当写入提交时间。",
]


@pytest.mark.parametrize("mask", range(1, 256))
def test_independent_evidence_subsets(mask):
    quotes = [row for index, row in enumerate(REFERENCES) if mask & (1 << index)]
    issue = rejection(QUESTION, quotes, passages=["\n".join(REFERENCES)])
    assert issue == (None if mask & 7 == 7 else "insufficient")


@pytest.mark.parametrize(
    "label,action",
    [
        ("付款对象", "用临时账户替代付款对象"),
        ("发放渠道", "使用已冻结的发放渠道"),
        ("结算方式", "修改结算方式"),
    ],
)
def test_topic_never_supplies_a_permission(label, action):
    row = f"| {label} | 仅限已登记项目。 | 禁止{action}。 |"
    assert not conflicts_with_quotes([row], [row])
    assert not conflicts_with_quotes([f"禁止{action}"], [row])
    assert conflicts_with_quotes([f"允许{action}"], [row])
    assert conflicts_with_quotes([row], [row + f"\n| 例外说明 | 允许{action}。 |"])


@pytest.mark.parametrize(
    "line",
    [
        "- 目标 订单复核 · step `approval`",
        "1. **模块键** `demo`",
        "> - 定位：订单 · transition `edge`",
        "- 核对进度：已确认失败后应重试。",
        "缺口编号 `abc`",
        "v12 原型定位标识 `page`",
    ],
)
def test_metadata_is_not_knowledge(line):
    assert metadata(line)
    assert at_metadata_line("上一行\n" + line + "\n正常正文", 5)
    assert rejection("如何处理？", [line]) == "insufficient"
    assert not metadata("审核通过后应当更新目标账户的处理状态。")


@gap
def test_conflict_correction_and_history(x, monkeypatch):
    opposite = "超时后禁止通过渠道流水号回查原单的交易结果。"
    row = prepare(x, ANSWER + "\n" + opposite)

    def choose(item, n):
        return [evidence("E999" if n == 1 else next(v["id"] for v in item["focus"] if ANSWER in v["quote"]), ANSWER)]

    calls = model(monkeypatch, choose)
    request = {"gap_ids": [row["gap_id"]], "operation_id": str(uuid4())}
    for _ in range(2):
        current = data(x.review(**request))["modules"][0]["gaps"][0]
        assert current["review_receipt"]["first_issue"] == "unknown_id"
        assert current["review_receipt"]["model_calls"] == 2
    assert len(calls) == 2
    saved = x.snapshot("conflict")
    for current in (x.read(), overview(x, saved)["gaps"][0]):
        assert current["review_reason"] == "conflicting_proofs"
        assert current["assessment_state"]["answerability"] == "conflicting"
        assert current["status"] == "待验证"
        pair = current["review_conflict"]
        for side, original in (("cited", ANSWER), ("opposing", opposite)):
            witness = pair[side]
            assert witness["text"] in original and witness["condition"] == "超时后"
            assert witness["evidence_key"] and witness["section_revision_id"] and witness["document_revision_id"]
        assert pair["cited"]["section_revision_id"] == pair["opposing"]["section_revision_id"]
        assert current["first_issue"] == "unknown_id"
    data(x.review(gap_ids=[row["gap_id"]]))
    assert x.read()["review_history"][-1]["answerability"] == "conflicting"
    assert "review_history" not in overview(x, saved)["gaps"][0]


@gap
def test_scope_change_invalidates_without_rewriting_prior_version(x):
    ev, _ = x.add_doc()
    rid = x.snapshot("scope")
    x.change(rid, x.public)
    original, _ = x.submit(rid, ev)
    assert original["status"] == "已核实"
    prior = x.snapshot("before_change")

    def change(graph):
        next(step for step in graph["steps"] if step["key"] == original["target_key"])["action"] += (
            "。先校验凭据所属客户。"
        )

    x.change(prior, change)
    changed = x.snapshot("changed")
    for row in (x.read(), overview(x, changed)["gaps"][0]):
        assert row["status"] != "已核实"
        assert row["review_history"][-1]["answerability"] == "answerable"
        assert row["assessment_state"]["validity"] == "stale"
        assert not row.get("verification_evidence")
    assert overview(x, prior)["gaps"][0]["status"] == "已核实"


@gap
def test_real_background_writer_skips_routing_and_retains_decision(x):
    row = prepare(x, ANSWER)
    data(x.review(gap_ids=[row["gap_id"]]))
    assert x.read()["status"] == "已核实"
    before = x.snapshot("verified")
    routing = "- 目标 审批退款复核 · step `secret_step`"
    job = import_document(x.auto, "# 审批退款\n\n" + routing + "\n审批退款时必须核对客户账户。\n")
    x.s.process_job(job)
    with x.s.db() as session:
        assert session.get(Job, job).state == "succeeded"
    after = x.snapshot("scanned")
    for version in (before, after):
        assert routing not in str(authoring(x.p, x.h, version)["graph"])
        saved = overview(x, version)["gaps"][0]
        assert saved["status"] == "已核实" and saved["gap_id"] == row["gap_id"]
        assert saved["assessment_state"]["validity"] == "current"
    assert len(x.calls) == 1


def test_table_scope_and_true_intra_chapter_contradiction():
    row = "| 冻结期间 | 必须停止发货 |"
    assert not conflicts_with_quotes([row], ["解冻后禁止停止发货。"])
    assert conflicts_with_quotes([row], ["冻结期间禁止停止发货。"])
    assert conflicts_with_quotes(["冻结期间必须停止发货。"], [row + "\n| 冻结期间 | 禁止停止发货 |"])


def test_extractor_and_cached_actions_both_reject_metadata():
    from vks_api.graph_evolution_extraction import rule_claims
    from vks_api.graph_review_citations import CitationError, Support, resolve

    label = "目标 客户退款失败后必须复核 · step `approval`"
    rule = "客户退款失败后应当复核账户余额。"
    raw = "- " + label + "\n" + rule
    claims, _ = rule_claims(raw, graph_actions_only=True)
    assert [c.quote for c in claims] == [rule]
    assert all(raw[c.start : c.start + len(c.quote)] == c.quote for c in claims)
    item = {"excerpts": [raw], "question": "如何复核？", "missing": ""}
    with pytest.raises(CitationError) as error:
        resolve(item, [Support(evidence_id="C1", fact="核对", quote="客户退款失败后必须复核")])
    assert error.value.details["citation_issue"] == "metadata"


def test_direct_rule_and_frozen_history_are_permission_fenced():
    from types import SimpleNamespace

    from vks_api.graph_review_history import archive, project_history

    record = {}
    decision = {"answerability": "conflicting", "inputs": ["private"], "first_issue": "unknown_id"}
    archive(record, "question", decision, "proof_changed")
    row = SimpleNamespace(key="question", review_history=[], status="待验证", assessment_state=None)
    project_history(row, record, {}, decision)
    assert row.review_history == [] and not hasattr(row, "first_issue")
    project_history(row, record, {"private": object()}, None)
    assert row.review_history[0].change == "proof_changed"
    assert row.assessment_state.validity == "stale"


def test_condensed_rule_must_share_the_actual_predicate():
    expanded = ["通过仓库编号查询可用库存。"]
    assert conflicts_with_quotes(["禁止仓库查询。"], expanded)
    assert not conflicts_with_quotes(["禁止仓库库存。"], expanded)
    assert not conflicts_with_quotes(["禁止仓库提交。"], expanded)


def test_references_to_a_subject_do_not_establish_its_own_rules():
    from vks_api.graph_answer_coverage import specification_covered

    quotes = ["| 退款账户 | 使用收款账户的 accountId 调用 /verify，失败时停止处理。 |"]
    question = "退款账户、收款账户校验的字段、接口和失败处理是什么？"
    assert not specification_covered(question, quotes)
    assert not specification_covered(question, [*quotes, "抽查 10 笔。收款账户的 ownerId 全部相同。"])
    assert specification_covered(question, [*quotes, "| 收款账户 | ownerId 必须属于当前客户。 |"])


def test_heading_and_routing_in_a_table_are_not_rule_sources():
    from vks_api.graph_evolution_extraction import rule_claims

    title = "## 允许提交备用账户"
    assert not conflicts_with_quotes(["禁止提交备用账户"], [title])
    table = "| 标题 | 内容 |\n| --- | --- |\n| 目标 审批复核 · step `target` | 定位 |\n| 财务 | 必须核对付款账户 |"
    claims, _ = rule_claims(table, graph_actions_only=True)
    assert [item.quote for item in claims] == ["| 财务 | 必须核对付款账户 |"]


def test_target_conflict_must_match_readable_revision():
    from types import SimpleNamespace

    from vks_api.graph_gap_rules import find_target_conflict
    from vks_api.graph_review_citations import CitationIndex
    from vks_api.graph_review_history import project_history

    index = CitationIndex()
    doc, section = uuid4(), uuid4()
    text = "冻结期间允许提交退款单。"
    index.add("rule", section, text, claim=text, document=doc)
    pair = find_target_conflict({"action": "冻结期间禁止提交退款单。"}, [text])
    conflict = index.conflict(pair, ["rule"])
    assert conflict.opposing.target_path == "target.action"
    assert conflict.opposing.evidence_key is None
    gap_row = SimpleNamespace(key="q", review_conflict=None)
    judgment = {"inputs": ["rule"], "conflict": conflict.model_dump(mode="json")}
    ref = SimpleNamespace(document_revision_id=doc, section_revision_id=uuid4())
    project_history(gap_row, {}, {"rule": ref}, judgment)
    assert gap_row.review_conflict is None
    ref.section_revision_id = section
    project_history(gap_row, {}, {"rule": ref}, judgment)
    assert gap_row.review_conflict == conflict


def test_legacy_fallback_only_after_final_status(monkeypatch):
    from types import SimpleNamespace

    from vks_api import knowledge_assessments as assessments

    monkeypatch.setattr(assessments, "latest_assessments", lambda *_: {})
    pending, closed = [SimpleNamespace(key=k, status="已核实", assessment_state=None) for k in ("a", "b")]
    target = SimpleNamespace(graph_key="example", release=SimpleNamespace(id="r"), gaps=[pending, closed])
    assessments.project_assessment_states(None, None, None, None, [target])
    pending.status = "待验证"
    assessments.project_legacy_states(target.gaps)
    assert pending.assessment_state is None
    assert closed.assessment_state.origin == "legacy"
    assert closed.assessment_state.validity == "unknown"


def test_real_action_for_an_unrelated_question_is_not_an_answer():
    fact = "发货成功后按原始发货单回写订单中的物流编号。"
    assert rejection("发货成功后如何回写物流编号？", [fact]) is None
    assert rejection("如何解除会员冻结？", [fact]) == "insufficient"


@pytest.mark.parametrize("ask", ["**为何不能取消预约？**", "为什么不能取消预约\n", "是否可以取消预约?", "能否取消预约？"])
def test_faq_prompt_is_neither_rule_nor_evidence(ask):
    rule = "排班开始前允许取消预约。"
    assert not conflicts_with_quotes([rule], [ask + rule])
    assert not conflicts_with_quotes(["禁止取消预约。"], [ask])
    assert rejection("取消预约", [ask]) == "insufficient"
    assert conflicts_with_quotes([rule], [ask + "排班开始前禁止取消预约。"])


def test_question_is_not_an_opposing_permission_or_a_limit():
    from vks_api.graph_proofs import contradictory

    assert not contradictory(["每人上限为3次？每人上限为5次。"])
    assert contradictory(["每人上限为3次。每人上限为5次。"])
    assert conflicts_with_quotes(["允许撤销订单。"], ["能看到订单，为什么不能撤销订单？禁止撤销订单。"])
    assert not conflicts_with_quotes(["允许撤销订单。"], ["能看到订单，为什么不能撤销订单？"])


@pytest.mark.parametrize(
    "check",
    ["排障先回读包裹轨迹，再决定补发步骤。", "出错时按运单编号检索包裹记录。", "请求超时后重新读取包裹状态。"],
)
def test_joint_recovery_coverage_recognizes_equivalent_operations(check):
    question = "服务器处理与包裹故障复查"
    write = "后端将出库单和包裹绑定写入同一事务。"
    assert rejection(question, [write, check]) is None
    assert rejection(question, [check]) == "insufficient"
    assert rejection(question, [write]) == "insufficient"
    assert rejection(question, [write, check.replace("包裹", "发票")]) == "insufficient"


@pytest.mark.parametrize(
    "unsupported",
    [
        "排障时禁止查询包裹状态。", "故障复查测试全部通过。", "包裹出错后怎样重新读取包裹状态？",
        "包裹超时后立即重新提交。", "查询包裹记录失败。", "先查询包裹状态，失败时重试。", "异常时不要再查询包裹记录。",
    ],
)
def test_recovery_topic_needs_actual_instructions(unsupported):
    assert rejection("包裹故障复查", [unsupported]) == "insufficient"


def test_joint_recovery_binds_server_action_to_requested_object():
    question = "服务端处理与包裹异常核对"
    read = "超时后查询包裹轨迹。"
    assert rejection(question, ["事务内重新查询包裹明细。", read]) is None
    assert rejection(question, ["后端写入发票明细。", read]) == "insufficient"
    assert rejection(question, ["后端不保存包裹明细。", read]) == "insufficient"


def test_validation_specification_is_not_a_post_failure_lookup():
    question = QUESTION.replace("校验", "复核")
    assert rejection(question, REFERENCES[:3]) is None
    for index in range(3):
        diagnostics = {}
        assert rejection(question, REFERENCES[:index] + REFERENCES[index + 1:3],
                         diagnostics=diagnostics) == "insufficient"
        assert diagnostics == {"coverage_issue": "specification"}
    server = "服务端" + question
    assert rejection(server, REFERENCES[:3]) == "insufficient"
    assert rejection(server, [*REFERENCES[:3], "服务端校验仓库和渠道是否匹配。"]) is None
    assert rejection(server, [*REFERENCES[:3], "服务端校验发票金额。"]) == "insufficient"
    for explicit in (question.replace("失败处置", "失败处置和失败后回查"),
                     question.replace("运单复核", "运单失败后复核")):
        assert rejection(explicit, REFERENCES[:3]) == "insufficient"
    diagnostics = {}
    assert rejection(question, [*REFERENCES[:3], "仍需补充相关资料。"], diagnostics=diagnostics) == "insufficient"
    assert diagnostics == {"coverage_issue": "unsupported_quote"}
