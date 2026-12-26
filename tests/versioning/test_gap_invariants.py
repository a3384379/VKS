"""Checks beyond the original audit, including non-refund rules and protected paths."""

from types import SimpleNamespace

import pytest
from vks_api.business_graphs import selected_gap_status
from vks_api.graph_gap_verification import answers_procedure

from tests.interactive.test_business_graph_authoring import authoring, writer
from tests.versioning import test_gap_audit as fixtures
from tests.versioning.test_gap_audit import ANSWER, data, md, overview, two
from tests.versioning.test_gap_closure import run_scan
from tests.versioning.test_gap_domain import RULE, edge
from tests.versioning.test_gap_incremental import scan
from tests.versioning.test_graph_auto_evolution import import_document

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot


@pytest.mark.parametrize(
    "quote,accepted",
    [
        ("冻结后进入库管台释放库存。", True),
        ("冻结后进入库管台释放订单。", False),
        ("冻结后进入库管台锁定库存。", False),
        ("冻结前进入库管台释放库存。", False),
        ("冻结后进入库管台，不得释放库存。", False),
        ("冻结后进入释放库存。", False),
        ("冻结后进入库管台释放库存测试已完成。", False),
        ("冻结后进入库管台禁止释放库存。", False),
    ],
)
def test_directed_method_requires_condition_action_object_and_method(quote, accepted):
    question = "冻结后怎样释放库存？"
    assert answers_procedure(question, quote) == accepted
    gap = SimpleNamespace(key="g", question=question, status="未补资料")
    record = {"auto_resolved_gaps": {"g": "proof"}, "gap_statuses": {"g": "已核实"}}
    evidence = {"proof": SimpleNamespace(claim=quote)}
    assert (selected_gap_status(record, gap, evidence, frozen=False) == "已核实") == accepted
    assert selected_gap_status(record, gap, evidence, frozen=True) == "已核实"


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_partial_facts_cannot_pool_question_terms(x):
    for index, text in enumerate(("审批退款时必须核对原单的超时时间。", "审批退款时应当核对原单的回查结果。")):
        job = import_document(x.auto, f"# 退款规则{index}\n\n{text}\n", f"refund-{index}.md")
        x.s.process_job(job)
        result = data(x.w.get(x.auto[3] + "/automatic/" + job))
        assert result["state"] == "applied"
        assert result["updates"] and all(not change["resolved_gaps"] for change in result["updates"])
        assert x.read()["status"] != "已核实" and not x.calls


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
@pytest.mark.parametrize("member", ["source", "edge", "destination", "scenario"])
def test_entire_path_must_be_visible_before_model_send(x, member):
    def edit(graph):
        x.public(graph)
        source = next(row for row in graph["steps"] if row["key"] == "secret_step")
        dest = next(row for row in graph["steps"] if row["key"] == "after")
        link = next(row for row in graph["transitions"] if row["key"] == "finish")
        link.update(kind="conditional", condition="审批退款超时后", outcome="渠道回查原单")
        row = {"source": source, "edge": link, "destination": dest, "scenario": graph["scenarios"][0]}[member]
        row["evidence_keys"].append("private")

    x.change(x.frozen["release_id"], edit)
    actor = writer(x.p, can_read_sources=False)
    response = x.w.post(x.path + "reassess", headers=actor, json={**x.scope, "gap_ids": [x.read()["gap_id"]]})
    assert response.status_code in (403, 404)
    assert not x.calls and "restricted detail" not in response.text


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_manual_edit_is_not_withdrawn_by_replacement(x):
    two(x)
    x.snapshot("before")
    mod = overview(x)
    g = x.read()
    run_scan(x, "supplement", RULE, mod)
    saved = x.snapshot("branch")
    dest = edge(x)[0]["to_step"]

    def edit(graph):
        next(row for row in graph["steps"] if row["key"] == dest)["action"] = "按原始交易号执行人工核对"

    x.change(saved, edit)
    assert data(md(x, mod, g, ANSWER, "replace"))["linked_gaps"] == 1
    scan(x)
    assert x.review(gap_ids=[g["gap_id"]]).status_code == 412 and not x.calls
    report = data(x.w.post(x.p["prefix"] + "/supplements/repair", headers=x.h, json={"analysis_set_id": x.aid}))
    assert g["key"] in report["unresolved"]
    snapshot = authoring(x.p, x.h, x.snapshot("check"))
    assert snapshot["pending_evidence"]
    assert next(row for row in snapshot["graph"]["steps"] if row["key"] == dest)["action"] == "按原始交易号执行人工核对"


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_migrate_judgment_and_projected_citation_then_replace(x):
    two(x)
    x.snapshot("baseline")
    mod = overview(x)
    g, other = mod["gaps"]
    run_scan(x, "supplement", RULE + "\n\n" + ANSWER, mod)
    assert edge(x)
    data(x.review(gap_ids=[g["gap_id"]]))
    assert x.read()["status"] == "已核实"
    original = x.snapshot("first")
    receipt = data(md(x, mod, other, "退款后通知用户。", "sibling"))
    scan(x)
    assert x.read()["status"] == "已核实" and len(x.calls) == 1
    assert x.read()["verification_evidence"][0]["document_revision_id"] == receipt["links"][0]["document_revision_id"]
    assert data(md(x, mod, g, "仍需核对。", "withdraw"))["linked_gaps"] == 1
    scan(x)
    assert not edge(x)
    data(x.review(gap_ids=[g["gap_id"]]))
    assert ANSWER not in str(x.calls[-1]) and x.read()["status"] != "已核实"
    assert overview(x, original)["gaps"][0]["status"] == "已核实"


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_generated_path_requires_its_original_passage_and_unedited_leaf(x, monkeypatch):
    from vks_api import graph_gap_migration, graph_review_supplements
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_gap_review import GapReview, prepare

    two(x)
    x.snapshot("initial")
    mod, gap = overview(x), x.read()
    run_scan(x, "supplement", RULE + "\n\n" + ANSWER, mod)
    form = GapReview(**x.scope, gap_ids=[gap["gap_id"]])

    def reference_only():
        with x.s.db() as session:
            preflight = prepare(BusinessGraphService(x.s), session, x.o, x.pid, form, {"allow_source": True})
            item = preflight.requests_by_key[gap["key"]]
            chapters = [f"C{i}" for i, text in enumerate(item["excerpts"], 1) if ANSWER in text]
            assert len(chapters) == 1
            return chapters[0] in item.get("context_only", ())

    assert not reference_only()
    original = graph_gap_migration._generated

    def shifted(*args):
        changes = original(*args)
        assert len(changes) == 1
        key, change = next(iter(changes.items()))
        src = change.source
        wrong = src.model_copy(update={"start": src.start + 1, "end": src.end + 1})
        return {key: change.model_copy(update={"source": wrong})}

    for unavailable in (lambda *_: {}, shifted):
        with monkeypatch.context() as stub:
            stub.setattr(graph_gap_migration, "_generated", unavailable)
            assert reference_only()
            assert md(x, mod, gap, ANSWER, "blocked").status_code == 412
    with monkeypatch.context() as stub:
        stub.setattr(graph_review_supplements, "_unique_slot", lambda *_: None)
        assert reference_only()
        assert md(x, mod, gap, ANSWER, "ambiguous").status_code == 412
    saved = x.snapshot("generated")
    dest = edge(x)[0]["to_step"]

    def change_leaf(graph):
        next(r for r in graph["steps"] if r["key"] == dest)["action"] = "人工查询原始流水"

    x.change(saved, change_leaf)
    assert reference_only() and not x.calls


def test_only_an_unedited_generated_leaf_can_be_withdrawn():
    from vks_api.graph_evolution_projection import branch_keys
    from vks_api.graph_gap_migration import owned_leaf

    def step(key, action, label, refs):
        return SimpleNamespace(key=key, module_key="module", action=action, label=label,
                               evidence_keys=refs, knowledge=[])

    name = "source"
    change = SimpleNamespace(scenario_key="scenario", step_key="step", condition="超时", label="查询",
                             terminates=True, kind="branch", source=SimpleNamespace(quote="超时后查询原单。"))
    dest, link = branch_keys(change)
    src = step("step", "提交", "提交", ["other", name])
    target = step(dest, change.source.quote, change.label, [name])
    transition = SimpleNamespace(key=link, from_step="step", to_step=dest, kind="conditional",
                                 condition="超时", outcome="查询", evidence_keys=[name])
    scene = SimpleNamespace(key="scenario", step_keys=["step", dest], main_path=["step"], terminal_steps=[dest],
                            transition_keys=[link], evidence_keys=["other"])
    graph = SimpleNamespace(steps=[src, target], transitions=[transition], scenarios=[scene], gaps=[], effects=[],
                            impacts=[], data_objects=[], evidence_keys=["other"])
    assert owned_leaf(graph, name, change) is src

    graph.data_objects.append(SimpleNamespace(key=dest, evidence_keys=[name]))
    assert not owned_leaf(graph, name, change)
    graph.data_objects.clear()
    scene.main_path.append(dest)
    assert not owned_leaf(graph, name, change)
    scene.main_path.pop()
    scene.terminal_steps.clear()
    assert not owned_leaf(graph, name, change)
    scene.terminal_steps.append(dest)
    src.knowledge.append(SimpleNamespace(evidence_key=name, kind="input", condition="超时", text="已人工确认"))
    assert not owned_leaf(graph, name, change)
    change.kind = "evidence"
    graph.steps.pop()
    graph.transitions.clear()
    assert not owned_leaf(graph, name, change)
    change.kind, change.knowledge_kind = "rule", "input"
    assert not owned_leaf(graph, name, change)
    src.knowledge[0].text = change.source.quote
    assert owned_leaf(graph, name, change) is src
    src.knowledge[0].condition = "成功"
    assert not owned_leaf(graph, name, change)
