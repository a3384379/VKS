"""Verify effective citations, independent receipts and frozen gap provenance via HTTP."""

import pytest

from tests.documents.test_knowledge_maintenance import _data, _fixture
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import ANSWER, direct, import_document, overview

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot
pytestmark = pytest.mark.parametrize("auto", ["gap"], indirect=True)


def test_frozen_effective_citation(x):
    _, _, _, _, package = direct(x)
    old = x.snapshot("original")
    job = import_document(x.auto, "# 渠道处理\n\n" + ANSWER + "\n\n## 新章节\n\n独立内容\n",
                          package_id=package["package_id"])
    x.s.cancel_job(x.o, job, pid=x.pid)
    before = x.read()["verification_evidence"]
    saved = x.snapshot("new chapter")
    assert overview(x, old)["gaps"][0]["verification_evidence"] != before
    assert overview(x, saved)["gaps"][0]["verification_evidence"] == before


def assess(x, *, answerability="answerable", evolve=True):
    *_, auth, prefix, mutate = _fixture(x.p)
    quote = "4. 审批退款超时时进入渠道回查原单。"
    text = "# 渠道回查\n\n" + quote + "\n\n## 其他业务\n\n备注。\n"
    job, package = import_document(x.auto, text, with_package=True)
    if evolve:
        x.s.process_job(job)
    else:
        x.s.cancel_job(x.o, job, pid=x.pid)
    module = overview(x)
    gap = module["gaps"][0]
    pack = _data(mutate("/evidence-packs", {"analysis_set_id": x.aid, "question": gap["question"]}))
    item = next(i for i in pack["items"] if quote in i["quote"])
    saved = _data(mutate("/assessments", {
        "graph_key": module["graph_key"], "gap_key": gap["key"], "graph_release_id": module["source_release_id"],
        "pack_id": pack["pack_id"], "answerability": answerability,
        "reason": "引文明确说明超时后回查原单。" if answerability == "answerable" else "引文未说明完整回查条件。",
        "quotes": [{"pack_id": pack["pack_id"], "item_id": item["item_id"], "quote": quote}],
        "evaluator_version": "external-test",
    }))
    assert x.read()["assessment_state"]["assessment_id"] == saved["assessment_id"]
    return text, package["package_id"], auth, prefix, saved


@pytest.mark.parametrize("mode", ["title", "sibling", "changed", "scope", "snapshot"])
def test_assessment_continuity(x, mode):
    text, package, auth, prefix, receipt = assess(x)
    initial = x.read()["assessment_state"]
    original = x.snapshot("assessed")
    if mode == "title":
        x.change(original, lambda graph: graph.update(title="改标题"))
    elif mode == "scope":
        def edit(graph):
            next(s for s in graph["steps"] if s["key"] == "secret_step")["action"] += "。仅限特定渠道。"
        x.change(original, edit)
        assert x.read().get("assessment_state") != initial
    elif mode != "snapshot":
        content = text.replace("备注", "记录") if mode == "sibling" else text.replace("进入", "禁止进入")
        job = import_document(x.auto, content, package_id=package)
        x.s.cancel_job(x.o, job, pid=x.pid)
        if mode == "changed":
            assert x.read()["status"] != "已核实"
            assert x.read()["assessment_state"]["validity"] == "stale"
    if mode not in ("changed", "scope"):
        assert x.read()["assessment_state"] == initial
        saved = x.snapshot("second")
        assert overview(x, saved)["gaps"][0]["assessment_state"] == initial
        assert x.read()["assessment_state"] == initial
    assert overview(x, original)["gaps"][0]["assessment_state"] == initial
    stored = _data(x.w.get(prefix + "/assessments/" + receipt["assessment_id"], headers=auth))
    assert stored["evidence_refs"] == receipt["evidence_refs"]


def test_inherited_assessment_visible_in_maintenance_and_frozen_permissions(x):
    from vks_api.models import Artifact, Revision

    _, _, auth, prefix, receipt = assess(x)
    before = x.snapshot("checked")
    x.change(before, lambda graph: graph.update(title="改图名"))
    after = x.snapshot("after title")
    for params in ({"analysis_set_id": x.aid}, {"release_id": after}):
        rows = _data(x.w.get(prefix + "/maintenance-issues", params=params, headers=auth))
        row = next(row for row in rows if row["gap_key"] == receipt["subject"]["gap_key"])
        assert row["assessment"]["assessment_id"] == receipt["assessment_id"]
        assert row["assessment"]["validity"] == "current"
    gap_id = x.read()["gap_id"]
    with x.s.db() as db:
        doc = db.get(Revision, receipt["evidence_refs"][0]["document_revision_id"])
        db.get(Artifact, doc.artifact_id).sensitivity = "confidential"
    limited = {"Authorization": "Bearer " + x.s.create_token(
        x.o, x.pid, {"name": "Restricted", "scopes": ["knowledge:read", "knowledge:edit"]},
    )["token"]}
    for params in ({"analysis_set_id": x.aid}, {"release_id": after}):
        result = x.w.get(x.path + "overview", params=params, headers=limited)
        assert result.status_code in (200, 403, 404)
        assert receipt["assessment_id"] not in result.text
        assert receipt["quotes"][0]["quote"] not in result.text
    detail = x.w.post(x.path + "detail", headers=limited, json={**x.scope, "gap_id": gap_id})
    assert detail.status_code in (200, 403, 404)
    assert "receipt_comparison" not in detail.text
    assert receipt["assessment_id"] not in detail.text
    assert receipt["evidence_refs"][0]["document_revision_id"] not in detail.text


def test_pin_inheritance_rejects_collisions_invalidations_and_cached_promotion(x):
    from vks_api.assessment_inheritance import carry_receipts, pinned_receipt, review_index
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.versioning.graphs import graph_revision

    *_, receipt = assess(x)
    x.change(x.snapshot("base"), lambda graph: graph.update(title="变更展示名"))
    key = x.read()["key"]
    with x.s.db() as s:
        tree, root = BusinessGraphService(x.s)._selected_graphs(s, x.o, x.pid, None, x.aid)
        record = tree.record(tree.find(x.pid, root, "graphs", "example"))
        graph = graph_revision(x.s, s, x.pid, record).graph
        index = review_index(tree, x.pid, root)
        pins = carry_receipts(s, graph, graph, record, record, index)
        assert pins[key]["assessment_id"] == receipt["assessment_id"]
        duplicate = dict(record, gap_ids={**record["gap_ids"], "different": record["gap_ids"][key]})
        invalid = dict(record, gap_invalidations={key: "stale"})
        for before, after in [(record, duplicate), (record, invalid), (invalid, record)]:
            assert not carry_receipts(s, graph, graph, before, after, index)
        for marker in ("history_only", "expanded_inputs"):
            pin = {**pins[key], marker: True, "validity": "current"}
            frozen = pinned_receipt(x.s, s, x.o, x.pid, "example", key, pin, frozen=True)
            assert frozen["validity"] == "stale" and pin["validity"] == "current"


def test_repeated_carry_preserves_original_receipt_and_cannot_revive_changed_input(x):
    text, package, auth, prefix, receipt = assess(x)
    original = x.snapshot("first")
    expected = x.read()["assessment_state"]
    job = import_document(x.auto, text.replace("备注", "其他说明"), package_id=package)
    x.s.cancel_job(x.o, job, pid=x.pid)
    changed = x.snapshot("unrelated")
    for i in range(2):
        x.change(changed, lambda graph, n=i: graph.update(title=f"展示名称 {n}"))
        assert x.read()["assessment_state"] == expected
        changed = x.snapshot(f"renamed {i}")
        saved = overview(x, changed)["gaps"][0]
        assert saved["assessment_state"] == expected
        assert saved["verification_evidence"] == x.read()["verification_evidence"]
    job = import_document(x.auto, text.replace("进入", "禁止进入"), package_id=package)
    x.s.cancel_job(x.o, job, pid=x.pid)
    assert x.read()["status"] != "已核实"
    assert x.read()["assessment_state"]["validity"] == "stale"
    assert overview(x, original)["gaps"][0]["assessment_state"] == expected
    assert overview(x, changed)["gaps"][0]["assessment_state"] == expected
    result = _data(x.w.get(prefix + "/assessments/" + receipt["assessment_id"], headers=auth))
    assert result["validity"] == "stale"


def test_model_input_reuse_checks_effective_revisions_and_freezes_both_causes(x):
    from sqlalchemy import select
    from vks_api.ai_gateway import ModelPolicy
    from vks_api.business_graph_gap_ai import gap_model_config
    from vks_api.knowledge_assessments import graph_question, matches_model_inputs, save_assessment
    from vks_api.knowledge_evidence import EvidenceCollect, collect_evidence
    quote = "4. 审批退款超时时进入渠道回查原单。"
    text = "# 渠道回查\n\n" + quote + "\n\n## 其他业务\n\n备注。\n"
    job, package = import_document(x.auto, text, with_package=True)
    x.s.process_job(job)
    module = overview(x)
    gap = module["gaps"][0]
    subject = module["source_release_id"], module["graph_key"], gap["key"]

    def collect():
        request = EvidenceCollect(analysis_set_id=x.aid, question=gap["question"])
        pack = collect_evidence(x.s, x.o, x.pid, request.model_dump(mode="json", exclude_none=True))
        return pack["pack_id"], next(item for item in pack["items"] if quote in item["quote"])

    pack_id, item = collect()
    config = gap_model_config(x.s, x.o, x.pid)
    with x.s.db() as s:
        receipt = save_assessment(x.s, s, x.o, x.pid, {
            "graph_release_id": subject[0], "graph_key": subject[1], "gap_key": subject[2],
            "pack_id": pack_id, "answerability": "answerable", "reason": "引文有直接答案。",
            "quotes": [{"pack_id": pack_id, "item_id": item["item_id"], "quote": quote}],
        }, model_config=config, used_item_ids={item["item_id"]})

    def replace(content):
        job = import_document(x.auto, content, package_id=package["package_id"])
        x.s.cancel_job(x.o, job, pid=x.pid)

    replace(text.replace("备注", "其他"))
    _, new = collect()
    assert new["source"]["document_revision_id"] != item["source"]["document_revision_id"]
    assert x.read()["assessment_state"]["validity"] == "current"
    with x.s.db() as s:
        question, refs = graph_question(x.s, s, x.o, x.pid, *subject)

        def matches(items, settings=config):
            return matches_model_inputs(x.s, s, x.o, x.pid, receipt, question, refs, items, settings)

        assert matches([new])
        assert not matches([new, new])
        assert not matches([dict(new, quote="错误引文")])
        assert not matches([new], dict(config, model_id="other"))
        policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == x.pid))
        policy.settings = dict(policy.settings, model_id="other")
    assert x.read()["assessment_state"]["stale_reasons"] == ["model_changed"]
    saved = x.snapshot("model change")
    replace(text.replace("进入", "禁止进入"))
    assert x.read()["assessment_state"]["stale_reasons"] == ["evidence_changed", "model_changed"]
    assert overview(x, saved)["gaps"][0]["assessment_state"]["stale_reasons"] == ["model_changed"]


def test_new_step_citation_keeps_history_only(x):
    *_, receipt = assess(x)
    extra, _ = x.add_doc("渠道保留超时后的交易回执，等待后台处理。")
    saved = x.snapshot("original assessment")

    def expand(graph):
        graph["evidence"].append(dict(extra, key="new-reference"))
        step = next(r for r in graph["steps"] if r["key"] == "secret_step")
        step["evidence_keys"].append("new-reference")

    x.change(saved, expand)
    current = x.read()["assessment_state"]
    assert current["assessment_id"] == receipt["assessment_id"]
    assert current["validity"] == "stale" and current["stale_reasons"] == ["review_inputs_expanded"]
    check = comparison(x)
    assert not check["question_changed"] and check["parent_inputs_extended"]
    assert check["current_context_count"] == check["parent_context_count"] + 1
    revised = x.snapshot("expanded scope")
    assert overview(x, revised)["gaps"][0]["assessment_state"] == current
    assert x.read()["assessment_state"] == current
    assert overview(x, saved)["gaps"][0]["assessment_state"]["validity"] == "current"


def comparison(x):
    gap = x.read()
    return _data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": gap["gap_id"]}))["receipt_comparison"]


def test_receipt_comparison_checks_each_revision_without_rewriting_history(x):
    text, package, _, _, receipt = assess(x)
    original = comparison(x)
    assert original["assessment_id"] == receipt["assessment_id"]
    assert original["original_fingerprint_matches"]
    assert not original["question_changed"] and not original["missing_evidence_changed"]
    assert original["evidence"][0]["status"] == "current"
    saved = x.snapshot("original evidence")
    for old, new, status in [("备注", "其他记录", "migrated"), ("进入", "禁止进入", "quote_missing")]:
        job = import_document(x.auto, text.replace(old, new), package_id=package)
        x.s.cancel_job(x.o, job, pid=x.pid)
        row = comparison(x)["evidence"][0]
        assert row["original_section_revision_id"] == original["evidence"][0]["original_section_revision_id"]
        assert row["status"] == status
    assert overview(x, saved)["gaps"][0]["assessment_state"]["validity"] == "current"


def test_changed_chapter_only_suggests_unique_unchanged_passage(x):
    text, package, _, _, receipt = assess(x)
    quote = receipt["evidence_refs"][0]["quote"]
    for extra, status in [("禁止在周末回查。", "context_changed"),
                          ("再次说明：" + quote, "quote_ambiguous"),
                          # A repeated numbered heading creates two distinct section identities.
                          # Do not search those replacements by text alone.
                          (quote, "unavailable")]:
        changed = text.replace("## 其他业务", extra + "\n\n## 其他业务")
        job = import_document(x.auto, changed, package_id=package)
        x.s.cancel_job(x.o, job, pid=x.pid)
        result = comparison(x)
        assert result["evidence"][0]["status"] == status
        assert result["evidence"][0]["candidate_start"] is None
        assert x.read()["assessment_state"]["validity"] == "stale"


@pytest.mark.parametrize("change,expected", [
    ("备注标题", "context_changed"), ("重复", "quote_ambiguous"), ("撤销", "quote_missing"),
])
def test_selected_quote_diagnostics_do_not_authorize_changed_excerpt(x, change, expected):
    text, package, _, _, receipt = assess(x)
    quote = receipt["quotes"][0]["quote"]
    replacement = {"重复": quote + quote, "撤销": "请核对交易。", "备注标题": "禁止按旧规定处理。" + quote}
    job = import_document(x.auto, text.replace(quote, replacement[change]), package_id=package)
    x.s.cancel_job(x.o, job, pid=x.pid)
    result = data_for_comparison(x)
    selected, = [item for item in result["receipt_comparison"]["evidence"] if item["input_role"] == "selected"]
    assert selected["selected_quote_checks"] == [expected]
    assert selected["status"] == selected["excerpt_status"]
    assert not selected["chapter_equivalent"]
    assert selected["blocking_reasons"] == [selected["status"]]
    assert result["assessment_state"]["validity"] == "stale"


def data_for_comparison(x):
    return _data(x.w.post(x.path + "detail", headers=x.h, json={**x.scope, "gap_id": x.read()["gap_id"]}))


def test_changed_proof_only_retains_the_authorized_legacy_receipt(x, monkeypatch):
    from copy import deepcopy

    from vks_api import assessment_inheritance as pins
    from vks_api import knowledge_assessments
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_review_sources import write_equivalence
    from vks_api.service import DomainError
    from vks_api.versioning.graphs import graph_origin, graph_revision

    *_, receipt = assess(x)
    extra, _ = x.add_doc("渠道超时后应先核对状态，并保留独立核对日志。")
    source = x.snapshot("evidence before repair")
    graphs = BusinessGraphService(x.s)
    gap = x.read()
    key = gap["key"]

    def attach(graph):
        graph["evidence"].append(dict(extra, key="additional"))
        graph["gaps"][0].setdefault("evidence_keys", []).append("additional")

    x.change(source, attach)
    with x.s.db() as s:
        tree, root = graphs._selected_graphs(s, x.o, x.pid, source, None)
        ref = tree.find(x.pid, root, "graphs", "example")
        parent = deepcopy(tree.record(ref))
        index = deepcopy(pins.review_index(tree, x.pid, root))
        before = graph_revision(x.s, s, x.pid, parent).graph
        tree, root = graphs._selected_graphs(s, x.o, x.pid, None, x.aid)
        current = deepcopy(tree.record(tree.find(x.pid, root, "graphs", "example")))
        after = graph_revision(x.s, s, x.pid, current).graph
        # Simulate an immutable parent created before permanent IDs were stored.
        parent.pop("gap_ids", None)
        parent["auto_resolved_gaps"] = {key: before.evidence[0].key}
        pin = index["example"]["assessment_pins"][key]
        pin.update(validity="stale", stale_reasons=["model_changed"])
        current.update(previous_graph_ref=ref, gap_reviews={key: "proof_changed"})
        _, _, choices = graph_origin(graphs, s, x.o, x.pid, source)
        equivalent = write_equivalence(graphs, s, x.o, x.pid, choices)

        def check(record=current, target=after):
            return pins.changed_proof_history(graphs, s, x.o, x.pid, before, target, parent, record, index, equivalent)

        history = check()[key]
        assert history["assessment_id"] == receipt["assessment_id"]
        assert history["validity"] == "stale" and history["history_only"]
        assert "history_only" in history["stale_reasons"] and "history_only" not in pin
        assert not check(dict(current, gap_ids={key: "e" * 64}))
        assert not check(dict(current, gap_ids={key: gap["gap_id"], "other": gap["gap_id"]}))
        assert not check(dict(current, gap_judgments={key: {}}))
        assert not check(dict(current, gap_invalidations={key: "stale"}))
        assert not check(dict(current, gap_reviews={key: "scope_changed"}))
        changed = deepcopy(after)
        changed.evidence[0].claim += "不再适用。"
        assert not check(target=changed)
        changed = deepcopy(after)
        changed.menu.page_ref = "f" * 64
        assert not check(target=changed)
        with monkeypatch.context() as patch:
            patch.setattr(pins, "_latest_pin", lambda *a, **kw: False)
            assert not check()

        def deny(*args):
            raise DomainError("VKS_FORBIDDEN", "无权限", 403)

        monkeypatch.setattr(knowledge_assessments, "_authorize_receipt_inputs", deny)
        assert not check()
    assert not x.calls
