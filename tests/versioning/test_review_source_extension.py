"""A larger scenario can display its authorized former sources without claiming coverage."""

from copy import deepcopy

import pytest
from vks_api.business_graph_supplements import GraphSupplements
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_gap_review import GapReview, gap_model_config, prepare
from vks_api.graph_review_citations import ReplyRejected, bound_quotes, proof_passages, resolve
from vks_api.graph_review_supplements import _extended_scenario, _same_target
from vks_api.models import Entity, Revision

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import ANSWER, template

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot


def contexts():
    initial = {
        "label": "申请",
        "applicability": "只适用线上办理",
        "start_step": "start",
        "main_path": ["start", "approved"],
        "terminal_steps": ["approved", "declined"],
        "paths": [
            {
                "scenarios": [{"label": "申请", "applicability": "只适用线上办理"}],
                "source": {"action": "填报资料。"},
                "transition": {
                    "kind": "conditional",
                    "from_step": "start",
                    "to_step": "declined",
                    "condition": "有缺项",
                    "outcome": "退回",
                },
                "destination": {"action": "返回原申请。"},
            }
        ],
    }
    current = deepcopy(initial)
    current["terminal_steps"].append("review")
    current["paths"][0]["source"]["knowledge"] = [{"text": "额外说明"}]
    current["paths"][0]["destination"]["action"] += " 确认缺项并记录。"
    current["paths"].append({
        "scenarios": deepcopy(initial["paths"][0]["scenarios"]),
        "source": {"action": "填报资料。"},
        "transition": {
            "kind": "conditional", "from_step": "start", "to_step": "review",
            "condition": "需补材料", "outcome": "待复核",
        },
        "destination": {"action": "准备材料。"},
    })
    return ("question", "suite", "old", initial), ("question", "suite", "new", current)


def test_context_extension_requires_preserved_scenario_and_additive_terminal_branches():
    old, new = contexts()
    assert _extended_scenario(old, new)
    assert not _same_target(old, new)
    assert not _extended_scenario(new, old)
    assert not _extended_scenario(old, ("different", *new[1:]))
    assert not _extended_scenario(old, ("question", "other", *new[2:]))
    for change in (
        lambda c: c.update(applicability="线下办理"),
        lambda c: c.update(main_path=["start", "review"]),
        lambda c: c["paths"][0]["destination"].update(action="终止办理。"),
        lambda c: c["paths"][0]["transition"].update(condition="无需补材料"),
        lambda c: c["paths"][0]["transition"].update(outcome="已办理"),
        lambda c: c["paths"][1].update(scenarios=[{"label": "其他申请"}]),
        lambda c: c["paths"][1]["transition"].update(from_step="unrelated"),
        lambda c: c["paths"][1]["transition"].update(to_step="declined"),
        lambda c: c["terminal_steps"].pop(),
        lambda c: c["paths"].pop(),
    ):
        damaged = deepcopy(new)
        change(damaged[3])
        assert not _extended_scenario(old, damaged)
        assert not _same_target(old, damaged)


def expand(x):
    def scenario(g):
        x.public(g)
        g["gaps"][0]["target_key"] = "normal"

    x.change(x.frozen["release_id"], scenario)
    x.change(x.snapshot("before-extra-outcome"), lambda g: g.update(title="新版"))
    template(x, [(0, ANSWER + "\n\n#### 实施说明\n查找原记录的结果编号。")], "first")
    graphs = BusinessGraphService(x.s)
    sup = GraphSupplements(graphs)
    with x.s.db() as s:
        reference = sup._store(x.pid, s).links[0]
        doc = s.get(Revision, str(reference.document_revision_id))
        order, _ = sup._sections(s, x.o, x.pid, {doc.entity_id: doc.id}, s.get(Entity, doc.entity_id), doc)
        selected = [r for r in order if r.id == str(reference.section_revision_id) or ANSWER in r.content]
        assert len(selected) == 2
        refs = [{
            "key": f"previous-{n}", "claim": ANSWER if ANSWER in r.content else "原始资料标题",
            "document_revision_id": doc.id, "section_revision_id": r.id, "content_sha256": r.content_sha256,
        } for n, r in enumerate(selected)]

    def edit(g):
        scenario = next(r for r in g["scenarios"] if r["key"] == "normal")
        g["steps"].append({
            "key": "manual", "label": "人工核对", "module_key": "after_module",
            "action": "记录交易结果。", "evidence_keys": ["public"],
        })
        g["transitions"].append({
            "key": "check", "from_step": "secret_step", "to_step": "manual", "condition": "交易超时",
            "outcome": "登记交易结果", "kind": "conditional", "evidence_keys": ["public"],
        })
        scenario["terminal_steps"].append("manual")
        scenario["step_keys"].append("manual")
        scenario["transition_keys"].append("check")
        g["evidence"].extend(refs)
        g["gaps"][0]["evidence_keys"].extend(r["key"] for r in refs)

    x.change(x.snapshot("new-outcome"), edit)
    question = x.read()
    return graphs, question, GapReview(**x.scope, gap_ids=[question["gap_id"]])


@fixtures.pytestmark
def test_context_cannot_prove_extended_scope_through_direct_child_or_old_pin(x):
    graphs, gap, form = expand(x)
    key = gap["key"]
    with x.s.db() as s:
        config = gap_model_config(x.s, x.o, x.pid, session=s)
        prepared = prepare(graphs, s, x.o, x.pid, form, config)
        item, index = prepared.requests_by_key[key], prepared.citation_indexes[key]
        assert len(prepared.supplements[key]) == 2
        assert len(item["context_only"]) == 3
        assert all(not proof_passages(item)[index.inputs[f"previous-{n}"]] for n in range(2))
        assert not any(ANSWER in text for text in proof_passages(item))
        with pytest.raises(ReplyRejected) as exc:
            resolve(item, [ANSWER])
        assert exc.value.details["citation_issue"] == "insufficient_support"
        with pytest.raises(ReplyRejected) as exc:
            bound_quotes(item, index, {"quotes": [ANSWER], "members": ["previous-1"], "reason": "依据原文"})
        assert exc.value.details["citation_issue"] == "insufficient_support"
    assert not x.calls
    assert x.read()["status"] != "已核实"


@fixtures.pytestmark
def test_extended_source_isolated_from_legacy_and_unauthorized_paths(x, monkeypatch):
    from vks_api import graph_review_supplements as source
    from vks_api.business_graphs import graph_gap_key

    graphs, gap, form = expand(x)
    key = gap["key"]
    with x.s.db() as s:
        selection = graphs._selected_graphs(s, x.o, x.pid, None, x.aid)
        tree, root = selection
        record = tree.record(tree.find(x.pid, root, "graphs", form.graph_key))
        graph = graphs._load_selection(s, x.o, x.pid, selection, form.graph_key)[4].graph
        draft, _ = graphs.reading.baseline(s, x.o, x.pid, analysis_set_id=x.aid, graph=True)
        choices, _ = graphs.reading.selections(s, draft, None)
        current = graphs._evidence(s, x.o, x.pid, choices, graph.evidence)
        config = gap_model_config(x.s, x.o, x.pid, session=s)

        def inspect(*, settings=config, **kwargs):
            return source.linked_materials(
                graphs, s, x.o, x.pid, graph, {key}, choices, settings, record, current, **kwargs,
            )

        # Consumers that cannot enforce per-chapter restrictions stay closed.
        assert inspect() == ({}, set(), {key})
        context, problems = {}, {}
        with monkeypatch.context() as fault:
            fault.setattr(source, "_unique_slot", lambda *_: None)
            assert inspect(source_context=context, source_problems=problems) == ({}, set(), {key})
            assert not context and "唯一对应" in problems[key]

        with monkeypatch.context() as fault:
            problems.clear()
            fault.setattr(GraphSupplements, "_visible_sources", lambda *_: {})
            assert inspect(source_context=context, source_problems=problems) == ({}, set(), {key})
            assert not context and not problems
            assert inspect(settings=None, source_context=context) == ({}, set(), {key})

        with monkeypatch.context() as fault:
            allowed = GraphSupplements._may_send

            def restricted(s, pid, row, allow_source):
                return row.name != "实施说明" and allowed(s, pid, row, allow_source)

            fault.setattr(GraphSupplements, "_may_send", staticmethod(restricted))
            assert inspect(source_context=context) == ({}, {key}, set())
            assert not context
            # A local audit still has visibility, but may not dispatch.
            rows, denied, unresolved = inspect(settings=None, source_context=context)
            assert not denied and not unresolved
            assert len(rows[key]) == 2 and len(context[key]) == 3
        other = graph.gaps[0].model_copy(update={"question": "原交易凭证何时生成？"})
        clone = graph.model_copy(update={"gaps": [graph.gaps[0], other]})
        other_key = graph_gap_key(form.graph_key, other)
        duplicate = {**record, "gap_ids": {key: gap["gap_id"], other_key: gap["gap_id"]}}
        assert not GraphSupplements._scopes(clone, duplicate)
    assert not x.calls
