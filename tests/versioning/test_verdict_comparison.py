"""Only a complete, authorized comparison may confirm an archived proof."""

from copy import deepcopy
from uuid import uuid4

import pytest
from vks_api.graph_gap_rules import rejection
from vks_api.graph_review_maintenance import reconcile_reviews
from vks_api.knowledge_assessments import graph_question, save_assessment
from vks_api.knowledge_evidence import persist_pack
from vks_api.knowledge_maintenance_run import gap_model_config, resolve_scope
from vks_api.maintenance_evidence import assemble
from vks_api.service import DomainError

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import data, direct, overview
from tests.versioning.test_graph_review_recovery import lose_decision
from tests.versioning.test_review_lineage import external

x, auto, materials, pilot, pytestmark = (
    fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark,
)


def test_scope_siblings(x):
    missing = "待补该租户的出库规则、库存更新时间。"
    generic = "出库规则要求先扫码，库存更新时间为发货后一分钟。"
    scoped = "该租户出库规则要求先扫码，库存更新时间为发货后一分钟。"
    for line in [
        generic, "该租户出库规则要求先扫码。", "该租户出库规则要求先扫码，库存更新时间未明确。",
        "其他租户" + generic, "该租户出库规则要求先扫码，另一租户库存更新时间为发货后一分钟。",
        "该租户出库规则要求先扫码，库存更新时间。", "该租户出库规则要求先扫码，库存更新时间待定。",
    ]:
        details = {}
        assert rejection("出库规则是什么？", [line], missing=missing, diagnostics=details)
        assert details["coverage_issue"] == "scope_requirement"
    assert not rejection("出库规则是什么？", [scoped], missing=missing)


def test_independent_receipts_visible_only_after_authorization(x, monkeypatch):
    direct(x)
    checked = x.read()
    subject = overview(x)["source_release_id"]
    ids = {external(x, checked, subject)["assessment_id"] for _ in range(2)}
    lose_decision(x, checked["key"])
    calls = len(x.calls)

    def detail():
        return data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": checked["gap_id"]}))

    result = detail()
    assert result["recovery_reason"] == "later_receipt"
    comparisons = result["verdict_comparisons"]
    assert {r["assessment_id"] for r in comparisons} == ids
    assert all(r["order"] == "later_receipt" and not r["comparable"] for r in comparisons)
    report = reconcile_reviews(x.s, project_id=x.pid, compare=True)
    assert report["not_comparable"] == report["receipts_checked"] == 2
    assert report["repeated_input_sets"] == 1
    assert not report["restored"] and len(x.calls) == calls
    from vks_api import graph_review_comparison as comparison

    old = comparison._stored_receipt

    def restricted(*args):
        if args[-1] == max(ids):
            raise DomainError("VKS_FORBIDDEN", "unavailable", 403)
        return old(*args)

    monkeypatch.setattr(comparison, "_stored_receipt", restricted)
    restricted_view = detail()
    assert "recovery_diagnosis" not in restricted_view
    assert "verdict_comparisons" not in restricted_view and "recovery_reason" not in restricted_view
    assert not reconcile_reviews(x.s, project_id=x.pid, apply=True)["restored"]


@pytest.mark.parametrize("change", ["same", "reason", "negative", "context", "operation", "partial", "order", "extra"])
def test_only_exact_confirmation_can_preserve_original_verdict(x, change):
    direct(x)
    rid = x.snapshot("proof")
    g = x.read()
    key = g["key"]
    cfg = gap_model_config(x.s, x.o, x.pid)
    with x.s.db() as s:
        from vks_api.business_graphs import BusinessGraphService

        graphs = BusinessGraphService(x.s)
        tree, root = graphs._selected_graphs(s, x.o, x.pid, None, x.aid)
        proof = tree.record(tree.find(x.pid, root, "graphs", "example"))["gap_judgments"][key]
        _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})
        gap, _ = graph_question(x.s, s, x.o, x.pid, rid, "example", key)
        pack = {"scope": scope}
        items, item, context, *_ = assemble(
            x.s, s, x.o, x.pid, x.aid, rid, "example", gap, pack, [], cfg, view={}, autonomous=True)
        assert item["excerpts"] == [i["quote"] for i in items]
        assert all(any(q in i["quote"] for i in items) for q in proof["quotes"])
        if change == "order":
            assert len(items) > 1
            items.reverse()
        if change in ("partial", "extra"):
            from vks_api.maintenance_evidence import _chapter

            text = proof["quotes"][0]
            pos = next(i for i, row in enumerate(items) if text in row["quote"])
            source = items[pos]["source"]
            fragment = _chapter(x.s, s, x.o, x.pid, scope, source["document_revision_id"],
                                source["section_revision_id"], text, cfg, None)
            assert fragment["item_id"] != items[pos]["item_id"]
            if change == "partial":
                items[pos] = fragment
            else:
                items.append(fragment)
        pack["items"] = items
        persist_pack(x.s, s, x.o, x.pid, pack)
        quotes = [{"quote": q, "pack_id": pack["pack_id"], "item_id": next(i["item_id"] for i in items if q in i["quote"])}
                  for q in proof["quotes"]]
        save_assessment(x.s, s, x.o, x.pid, {
            "graph_release_id": rid, "graph_key": "example", "gap_key": key, "pack_id": pack["pack_id"],
            "answerability": "insufficient" if change == "negative" else "answerable",
            "reason": "不同依据" if change == "reason" else proof["reason"],
            "quotes": [] if change == "negative" else quotes,
        }, model_config=cfg, review_context="0"*64 if change == "context" else context)
    lose_decision(x, key)
    calls = len(x.calls)
    preview = reconcile_reviews(x.s, project_id=x.pid, compare=True)
    row, = next(r["receipts"] for r in preview["comparisons"] if r["gap_id"] == g["gap_id"])
    assert row["comparable"] == (change in {"same", "reason", "negative", "operation"})
    assert ("verdict_differs" in row["reasons"]) == (change in {"reason", "negative"})
    if change == "partial":
        assert not row["missing_quotes"] and row["covered_inputs"] < row["required_inputs"]
        assert {"partial_chapter", "inputs_incomplete"} <= set(row["reasons"])
    if change in ("order", "extra"):
        assert not row["missing_quotes"] and row["covered_inputs"] == row["required_inputs"]
        assert ("inputs_reordered" in row["reasons"]) == (change == "order")
        assert ("additional_inputs" in row["reasons"]) == (change == "extra")
    if change == "context":
        assert "context_changed" in row["reasons"] and "context_unproven" not in row["reasons"]
    if change == "operation":
        request = {"gap_ids": [g["gap_id"]], "operation_id": str(uuid4())}
        result = data(x.review(**request))
        assert result["modules"][0]["gaps"][0]["review_receipt"]["model_calls"] == 0
        replay = data(x.review(**request, status_only=True))["operation_status"]
        assert replay["effective_now"] and not replay["safe_to_retry"]
        assert len(x.calls) == calls
        return
    assert preview["eligible"] == int(change == "same"), preview
    result = reconcile_reviews(x.s, project_id=x.pid, apply=True)
    assert result["restored"] == int(change == "same")
    assert not reconcile_reviews(x.s, project_id=x.pid, apply=True)["restored"]
    assert len(x.calls) == calls


@pytest.mark.parametrize("later", [True, False])
def test_new_child_keeps_authorized_history_diagnostics_without_restoring(x, monkeypatch, later):
    from vks_api import graph_gap_review
    from vks_api.business_graph_contracts import GraphEvidenceInput
    from vks_api.versioning.models import ProjectHead

    direct(x)
    g = x.read()
    if later:
        external(x, g, overview(x)["source_release_id"])
    lose_decision(x, g["key"])
    child, _ = x.add_doc("客户可在处理结束后查询渠道回执。")
    citation = GraphEvidenceInput.model_validate(dict(child, key="supp_child"))
    linked = {g["key"]: [(citation, child["claim"])]}
    monkeypatch.setattr(graph_gap_review, "linked_materials", lambda *a, **kw: (linked, set(), set()))
    calls = len(x.calls)
    with x.s.db() as s:
        before = s.get(ProjectHead, x.pid).head_commit_id
    for _ in range(2):
        detail = data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": g["gap_id"]}))
        assert {"supplement", "original_quotes_located"} <= set(detail["recovery_checks"])
        diagnosis = detail["recovery_diagnosis"]
        assert diagnosis["primary_blocker"] == "supplement"
        assert diagnosis["independent_blockers"] == ["supplement"]
        assert diagnosis["original_inputs"] + 1 == diagnosis["current_inputs"]
        assert diagnosis["original_quotes"] == diagnosis["located_quotes"] == 1
        assert (detail.get("recovery_reason") == "later_receipt") is later
        assert detail["status"] == "待验证"
    report = reconcile_reviews(x.s, compare=True)
    row = next(r for r in report["comparisons"] if r["gap_id"] == g["gap_id"])
    assert row["checks"] == detail["recovery_checks"]
    assert row["receipts"] == detail.get("verdict_comparisons", [])
    assert row["recovery_diagnosis"] == diagnosis
    if later:
        result, = row["receipts"]
        assert not result["comparable"] and result["order"] == "later_receipt"
        assert "graph_inputs_changed" in result["reasons"] and "context_unproven" in result["reasons"]
        assert "verdict_differs" not in result["reasons"]
    assert not report["eligible"] and not reconcile_reviews(x.s, apply=True)["restored"]
    with x.s.db() as s:
        assert s.get(ProjectHead, x.pid).head_commit_id == before
    assert len(x.calls) == calls


def test_limits_require_one_matching_checkpoint_and_exact_ordered_sources(auto, monkeypatch):
    from types import SimpleNamespace

    from vks_api import knowledge_evidence
    from vks_api.graph_review_comparison import _retrieval_limits

    actor = SimpleNamespace(id="owner")
    sources = [{"quote": "甲"}, {"quote": "乙"}]
    step = {"assessment_id": "r", "pack_id": "p", "state": "completed", "action": "reevaluate"}
    run = SimpleNamespace(project_id="project", owner_id=actor.id, analysis_set_id="aid",
                          checkpoint_json={"steps": [step]})
    s = SimpleNamespace(get=lambda *_: run)
    record = {"receipt": {"assessment_id": "r", "actor_id": actor.id, "run_id": "run", "origin": "service_model"},
              "input_scope": {"analysis_set_id": "aid"}, "used_evidence": sources}
    pack = {"pack_id": "p", "truncated": True, "stop_reasons": ["response_budget", "result_limit", "private"],
            "scope": record["input_scope"], "items": [{"source": r, "quote": r["quote"]} for r in sources]}
    monkeypatch.setattr(knowledge_evidence, "_pack_payload", lambda *a: pack)

    def limits():
        return _retrieval_limits(None, s, actor, "project", "aid", record)

    assert limits() == ["retrieval_truncated", "result_limit", "response_budget"]
    pack["items"].reverse()
    assert not limits()
    pack["items"].reverse()
    run.checkpoint_json["steps"].append(step)
    assert not limits()
    run.checkpoint_json["steps"].pop()
    run.owner_id = "other"
    assert not limits()


def test_legacy_order_groups_receipts_with_one_history_walk(x, monkeypatch):
    from vks_api import graph_review_authority

    from tests.versioning.test_assessment_inheritance import assess

    x.change(x.snapshot("tracked"), x.public)
    *_, prior = assess(x)
    evidence, _ = x.add_doc()
    source = x.snapshot("first receipt")
    monkeypatch.setattr(graph_review_authority, "record_origins", lambda *a: {})
    x.submit(source, evidence)
    g = x.read()
    frozen = x.snapshot("answer")
    later = {external(x, g, frozen)["assessment_id"] for _ in range(2)}
    lose_decision(x, g["key"])
    calls = []
    original = graph_review_authority._legacy_origin

    def track(*args, **kwargs):
        calls.append(args[-1])
        return original(*args, **kwargs)

    monkeypatch.setattr(graph_review_authority, "_legacy_origin", track)
    detail = data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": g["gap_id"]}))
    assert len(calls) == 1
    orders = {r["assessment_id"]: r["order"] for r in detail["verdict_comparisons"]}
    assert orders == {prior["assessment_id"]: "before", **dict.fromkeys(later, "later_receipt")}
    assert detail["recovery_reason"] == "later_receipt"


def test_changed_digest_without_receipt_members_does_not_assert_a_later_verdict(x, monkeypatch):
    from vks_api import graph_review_authority

    from tests.versioning.test_assessment_inheritance import assess

    x.change(x.snapshot("tracked"), x.public)
    assess(x)
    evidence, _ = x.add_doc()
    source = x.snapshot("first receipt")
    original = graph_review_authority.record_origins

    def digest_only(*args, **kwargs):
        origins = original(*args, **kwargs)
        for marker in origins["example"].values():
            marker.pop("observed")
        return origins

    monkeypatch.setattr(graph_review_authority, "record_origins", digest_only)
    x.submit(source, evidence)
    g = x.read()
    external(x, g, x.snapshot("independent"))
    lose_decision(x, g["key"])
    calls = len(x.calls)
    detail = data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": g["gap_id"]}))
    assert detail["recovery_reason"] == "order_unproven"
    assert [r["order"] for r in detail["verdict_comparisons"]] == ["order_unproven"] * 2
    report = reconcile_reviews(x.s, apply=True)
    assert report["order_unproven"] == 1 and not report["restored"] and len(x.calls) == calls


def test_background_send_fences_interactive_review(x, monkeypatch):
    from vks_api import ai_gateway
    from vks_api.association_inference import response_for
    from vks_api.business_graph_gap_ai import evaluate_gap_materials
    from vks_api.graph_gap_review import GapReview, prepare
    from vks_api.graph_review_maintenance import BusinessGraphService
    from vks_api.service import canonical, sha

    direct(x)
    g = x.read()
    lose_decision(x, g["key"])
    config = gap_model_config(x.s, x.o, x.pid)
    query = GapReview(graph_key="example", analysis_set_id=x.aid, gap_ids=[g["gap_id"]])
    with x.s.db() as s:
        item = prepare(BusinessGraphService(x.s), s, x.o, x.pid, query, config)[2][g["key"]]
    slot = sha(canonical(["example", g["gap_id"]]))
    calls = []

    def mock(config, body):
        calls.append(1)
        if len(calls) > 1:
            raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "timeout", 503)
        return response_for({"decisions": [{"key": g["key"], "answerability": "unknown",
                             "reason": "需要更多依据", "quotes": []}]}, config["protocol"], (25, 12), ())

    monkeypatch.setattr(ai_gateway, "request_model", mock)

    def send(material, binding="same"):
        return evaluate_gap_materials(x.s, x.o, x.pid, [material], structured=True, expected_config=config,
                                      dispatch_context=("maintenance", [x.aid, "example", g["key"]], binding, slot))

    assert send(item) == send(deepcopy(item))
    with pytest.raises(DomainError, match="未重复发送"):
        send(item, "different-binding")
    changed = dict(item, excerpts=[*item["excerpts"], "额外依据，需进一步查明适用规则。"])
    with pytest.raises(DomainError, match="timeout"):
        send(changed)
    with pytest.raises(DomainError, match="未重复发送"):
        send(changed, "different-binding")
    result = reconcile_reviews(x.s, apply=True, project_id=x.pid)
    assert not result["restored"] and result["uncertain_send"] == 1
    assert x.review(gap_ids=[g["gap_id"]], operation_id=str(uuid4())).status_code == 409
    assert len(calls) == 2


def test_stale_excerpt_does_not_erase_other_proven_spans(x, monkeypatch):
    from vks_api import graph_review_comparison as comparison

    def check(service, s, actor, pid, sources, *, effective):
        source, = sources
        if source == "revoked":
            raise DomainError("VKS_FORBIDDEN", "no access", 403)
        if source == "changed":
            raise DomainError("VKS_EVIDENCE_STALE", "changed", 412)
        effective.append(source)

    monkeypatch.setattr(comparison, "_current_refs", check)
    reasons = []
    valid = comparison._diagnostic_sources(None, None, None, None, ["a", "changed", "b"], reasons)
    assert valid == ["a", "b"] and reasons == ["sources_unproven"]
    with pytest.raises(DomainError, match="no access"):
        comparison._diagnostic_sources(None, None, None, None, ["a", "revoked"], [])


def test_edited_question_keeps_named_identity_and_checks_view(x, monkeypatch):
    from vks_api import maintenance_evidence

    from tests.interactive.test_business_graph_authoring import authoring

    direct(x)
    g = x.read()
    source = overview(x)["source_release_id"]
    ctx = authoring(x.p, x.h, source)
    data(x.w.put(x.p["prefix"] + "/example/authoring", headers=x.h, json={
        "release_id": source, "base_graph_version": ctx["graph_version"],
        "patch": {"gap_edits": {g["gap_id"]: {"question": "回查失败后如何通知用户？"}}},
    }))
    edited = x.read()
    assert edited["key"] != g["key"] and edited["gap_id"] == g["gap_id"]
    rid = x.snapshot("edited")
    cfg = gap_model_config(x.s, x.o, x.pid)
    with x.s.db() as s:
        gap, _ = graph_question(x.s, s, x.o, x.pid, rid, "example", edited["key"])
        assert gap.gap_id == g["gap_id"]
        _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})

        def build(extras, view):
            return assemble(x.s, s, x.o, x.pid, x.aid, rid, "example", gap, {"scope": scope},
                            extras, cfg, view=view, autonomous=True)

        first = build([], {})
        docs = {i["source"]["document_revision_id"] for i in first.items}
        sections = {i["source"]["section_revision_id"] for i in first.items}
        monkeypatch.setattr(maintenance_evidence, "resolve_view_selection", lambda *a: (scope, docs, sections, "hash"))
        assert build([], {"view_id": str(uuid4())}) == first
        for key in ("outside_view", "document_revision_id", "section_revision_id"):
            extra = deepcopy(first.items[0])
            if key == "outside_view":
                extra[key] = True
            else:
                extra["source"][key] = str(uuid4())
            with pytest.raises(DomainError, match="无法完整核对"):
                build([extra], {"view_id": str(uuid4())})


def test_newer_assessment_changes_reuse_binding_even_for_same_material(x):
    direct(x)
    rid = x.snapshot("evaluated")
    g = x.read()
    cfg = gap_model_config(x.s, x.o, x.pid)
    with x.s.db() as s:
        gap, _ = graph_question(x.s, s, x.o, x.pid, rid, "example", g["key"])
        _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})

        def build():
            return assemble(x.s, s, x.o, x.pid, x.aid, rid, "example", gap, {"scope": scope},
                            [], cfg, view={}, autonomous=True)

        before = build()
        pack = {"scope": scope, "items": before.items}
        persist_pack(x.s, s, x.o, x.pid, pack)
        save_assessment(x.s, s, x.o, x.pid, {
            "graph_release_id": rid, "graph_key": "example", "gap_key": g["key"], "pack_id": pack["pack_id"],
            "answerability": "insufficient", "reason": "还有条件待核对", "evaluator_version": "independent",
        })
        s.flush()
        after = build()
        assert before.material == after.material and before.binding != after.binding


def test_active_policy_mismatch_matches_detail_and_scan(x):
    from sqlalchemy import select
    from vks_api.ai_gateway import ModelPolicy

    direct(x)
    g = x.read()
    with x.s.db() as s:
        policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == x.pid))
        policy.settings = dict(policy.settings, model_id="changed")
    calls = len(x.calls)
    detail = data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": g["gap_id"]}))
    assert "model_changed" in detail["recovery_checks"]
    report = reconcile_reviews(x.s, compare=True)
    row = next(r for r in report["comparisons"] if r["gap_id"] == g["gap_id"])
    assert row["checks"] == detail["recovery_checks"]
    assert report["active_disputed"] >= 1 and len(x.calls) == calls
    assert x.read()["status"] == "已核实"


@pytest.mark.parametrize("damage", ["policy", "shape", "null", "overflow"])
def test_origin_must_match_immutable_commit(x, damage):
    from vks_api.assessment_inheritance import update_index
    from vks_api.versioning.commits import locked_head, publish, working_analysis
    from vks_api.versioning.graphs import GRAPH_WORKSPACE
    from vks_api.versioning.models import ProjectCommit
    from vks_api.versioning.state_tree import StateTree

    direct(x)
    g = x.read()
    lose_decision(x, g["key"])
    assert reconcile_reviews(x.s)["eligible"] == 1
    with x.s.db() as s:
        head = locked_head(s, x.pid)
        tree = StateTree(x.s.objects, s)
        root = s.get(ProjectCommit, head.head_commit_id).root_hash
        origin = tree.record(tree.find(x.pid, root, "workspace", GRAPH_WORKSPACE))["review_origins"]["example"][g["key"]]
        updates = {}
        fake = dict(origin)
        if damage == "policy":
            del fake["policy"]
        elif damage == "shape":
            fake = ["damaged"]
        elif damage == "null":
            fake = None
        else:
            fake["sequence"] = 2**80
        update_index(tree, x.pid, root, updates, {}, origins={"example": {g["key"]: fake}})
        publish(s, x.s.objects, x.o.id, working_analysis(s, x.pid), updates,
                expected=head.workspace_generation, kind="graph.update", tree=tree)
    report = reconcile_reviews(x.s, apply=True)
    assert report["order_unproven"] and not report["restored"]
    assert x.read()["status"] == "待验证"


def test_incomplete_comparison_is_not_reported_clean(x, monkeypatch):
    from vks_api import graph_review_maintenance as maintenance

    direct(x)
    g = x.read()
    lose_decision(x, g["key"])

    def unavailable(*a, **kw):
        raise DomainError("VKS_FORBIDDEN", "unreadable", 403)

    monkeypatch.setattr(maintenance, "prepare", unavailable)
    report = reconcile_reviews(x.s, compare=True)
    assert report["comparison_unavailable"] and report["incomplete"]
    row = next(r for r in report["comparisons"] if r["gap_id"] == g["gap_id"])
    assert row["checks"] == ["VKS_FORBIDDEN"] and not row["receipts"]


def test_second_page_size_is_checked_before_storage(x, monkeypatch):
    def item(size):
        text = "文" * size
        return {"quote": text, "source": {"quote": text}}

    pack = {"items": [item(30), item(10000)], "page_size": 1, "max_page_chars": 24000}
    monkeypatch.setattr(x.s, "_put_object", lambda *a: pytest.fail("oversize page reached storage"))
    with x.s.db() as s, pytest.raises(DomainError) as err:
        persist_pack(x.s, s, x.o, x.pid, pack)
    assert err.value.code == "VKS_BUDGET_EXCEEDED"


def test_later_negative_blocks_document_use_without_hiding_old_receipt(x):
    from vks_api.knowledge_assessments import require_current_assessment

    from tests.versioning.test_gap_acceptance import prepare
    from tests.versioning.test_gap_incremental import ANSWER

    g = prepare(x, ANSWER)
    rid = x.snapshot("guard")
    cfg = gap_model_config(x.s, x.o, x.pid)
    with x.s.db() as s:
        gap, _ = graph_question(x.s, s, x.o, x.pid, rid, "example", g["key"])
        _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})
        built = assemble(x.s, s, x.o, x.pid, x.aid, rid, "example", gap, {"scope": scope},
                         [], cfg, view={}, autonomous=True)
        pack = {"scope": scope, "items": built.items}
        persist_pack(x.s, s, x.o, x.pid, pack)
        source = next(i for i in built.items if ANSWER in i["quote"])
        args = {"graph_release_id": rid, "graph_key": "example", "gap_key": g["key"],
                "pack_id": pack["pack_id"], "reason": "核对依据", "answerability": "answerable",
                "quotes": [{"pack_id": pack["pack_id"], "item_id": source["item_id"], "quote": ANSWER}]}
        saved = save_assessment(x.s, s, x.o, x.pid, args, model_config=cfg, review_context=built.context)
        s.flush()
        old = saved["assessment_id"]
        assert require_current_assessment(x.s, s, x.o, x.pid, old) == saved
        save_assessment(x.s, s, x.o, x.pid, dict(args, answerability="insufficient",
                                                quotes=[], evaluator_version="independent"))
        s.flush()
        with pytest.raises(DomainError) as err:
            require_current_assessment(x.s, s, x.o, x.pid, old)
        assert err.value.code == "VKS_EVIDENCE_STALE"
        assert require_current_assessment(x.s, s, x.o, x.pid, old, current=False) == saved


def test_step_context_distinguishes_page_package_and_scenario(x):
    from vks_api.business_graph_contracts import GraphMenu
    from vks_api.graph_review_comparison import context_hash

    item = {"question": "办理流程是什么？", "missing": "操作", "target": {"action": "提交"}, "focus": []}
    menu = GraphMenu(label="业务处理", package_key=uuid4(), page_ref="a"*64)
    expected = context_hash(item, "identity", ("title", menu, "default"))
    for update in [{"label": "另一业务"}, {"package_key": uuid4()}, {"page_ref": "b"*64}]:
        assert context_hash(item, "identity", ("title", menu.model_copy(update=update), "default")) != expected
    assert context_hash(item, "identity", ("title", menu, "other")) != expected


def test_migration_pin_is_a_diagnostic_alias_only_after_full_recheck(x, monkeypatch):
    from vks_api import graph_review_sources
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_gap_review import GapReview, prepare
    from vks_api.graph_review_comparison import _diagnostic_bindings, active_checks
    from vks_api.versioning.graphs import graph_revision

    direct(x)
    gap = x.read()
    external(x, gap, overview(x)["source_release_id"])
    key = gap["key"]
    config = gap_model_config(x.s, x.o, x.pid)
    query = GapReview(graph_key="example", analysis_set_id=x.aid, gap_ids=[gap["gap_id"]])
    with x.s.db() as s:
        graphs = BusinessGraphService(x.s)
        prepared = prepare(graphs, s, x.o, x.pid, query, config)
        record = prepared.record
        index = prepared.citation_indexes[key]
        first = record["gap_judgments"][key]["inputs"][0]
        reference = next(r for r in graph_revision(x.s, s, x.pid, record).graph.evidence if r.key == first)
        name = reference.key
        alias = graph_review_sources.anchor_key(key, name)
        pin = {**reference.model_dump(mode="json"), "key": alias}
        prepared.supplements.setdefault(key, []).append(pin)
        expected = deepcopy(index.inputs)
        index.inputs = {alias: index.inputs[name], **index.inputs}
        index.revisions[alias] = index.revisions[name]
        index.selected["E_test"] = alias
        original = deepcopy(prepared)

        def display():
            return _diagnostic_bindings(graphs, s, x.o, x.pid, x.aid, record, key, prepared)[0]

        assert display().inputs == expected and display().selected["E_test"] == name
        assert prepared == original
        pin["claim"] += "changed"
        assert display() is index
        pin["claim"] = reference.claim
        pin["content_sha256"] = "0" * 64
        assert display() is index
        pin["content_sha256"] = reference.content_sha256
        with monkeypatch.context() as patch:
            patch.setattr(graph_review_sources, "resolve_review_refs", lambda *args: {})
            assert display() is index

        # The old review used a pin, but the new graph cites the current revision directly.
        index.inputs = expected
        del index.revisions[alias], index.selected["E_test"]
        prepared.supplements[key].remove(pin)
        proof = record["gap_judgments"][key]
        proof["inputs"].insert(0, alias)
        proof["members"] = [alias] * len(proof["quotes"])
        proof["supplements"] = [pin]
        original = deepcopy(prepared)

        def diagnostic_proof():
            return _diagnostic_bindings(graphs, s, x.o, x.pid, x.aid, record, key, prepared)[1]

        assert diagnostic_proof()["inputs"] == list(expected)
        assert diagnostic_proof()["members"] == [name] * len(proof["quotes"])
        assert prepared == original
        pin["claim"] += "changed"
        assert diagnostic_proof() is proof
        pin["claim"] = reference.claim
        pin["content_sha256"] = "0" * 64
        assert diagnostic_proof() is proof

        # Same anchor names on both sides cannot hide an unreadable previous chapter.
        index.inputs = {alias: index.inputs[name], **expected}
        index.revisions[alias] = index.revisions[name]
        prepared.supplements[key].append({**pin, "content_sha256": reference.content_sha256})
        selection = graphs._selected_graphs(s, x.o, x.pid, None, x.aid)
        tree, root = selection
        ref = tree.find(x.pid, root, "graphs", "example")
        _, checks, rows = active_checks(graphs, s, x.o, x.pid, x.aid, selection, record, key, ref, prepared, config)
        assert "graph_inputs_changed" in checks
        assert len(rows) == 1 and "graph_inputs_changed" in rows[0].reasons and not rows[0].comparable
        pin["content_sha256"] = reference.content_sha256
        assert not _diagnostic_bindings(graphs, s, x.o, x.pid, x.aid, record, key, prepared)[2]
        monkeypatch.setattr(graph_review_sources, "resolve_review_refs", lambda *args: {})
        assert _diagnostic_bindings(graphs, s, x.o, x.pid, x.aid, record, key, prepared)[2] == {alias}


def test_active_check_does_not_reveal_unprojected_judgment(x, monkeypatch):
    from vks_api import business_graph_overview

    direct(x)
    g = x.read()
    external(x, g, overview(x)["source_release_id"])
    monkeypatch.setattr(business_graph_overview, "visible_proof", lambda *args: False)
    result = data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": g["gap_id"]}))
    assert "recovery_checks" not in result and "verdict_comparisons" not in result
    assert "recovery_reason" not in result
    report = reconcile_reviews(x.s, compare=True)
    assert report["comparison_unavailable"] and report["incomplete"]
    assert all(not row["receipts"] for row in report["comparisons"] if row["gap_id"] == g["gap_id"])
