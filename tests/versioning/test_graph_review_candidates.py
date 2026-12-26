"""Automatic suggestions must never change visibility, proof or paid input identity."""

import json
from copy import deepcopy
from uuid import uuid4

import pytest
from vks_api import business_graph_gap_ai as ai
from vks_api.graph_gap_rules import rejection
from vks_api.graph_review_candidates import candidate_summary, passage_hints
from vks_api.graph_review_citations import CitationIndex, ReplyRejected, Support, resolve
from vks_api.graph_review_dispatch import delivery_signature
from vks_api.service import DomainError

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_dispatch_interlock import background
from tests.versioning.test_gap_incremental import ANSWER, data
from tests.versioning.test_review_billing import amounts

x, auto, materials, pilot = fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot
RULE = "该项目出库完成后立即生成配送单。"
QUESTION = "出库后什么时候能看到配送单？"
MISSING = "待补该项目配送单生成规则。"
CONFIG = {"protocol": "responses", "model_id": "offline", "max_input_tokens": 10000, "max_output_tokens": 300}


def sample(*texts):
    index = CitationIndex()
    for i, text in enumerate(texts):
        index.add(f"key{i}", f"section{i}", text, document=f"doc{i}")
    request = {
        "key": "gap",
        "question": QUESTION,
        "missing": MISSING,
        "target": {"label": "出库"},
        "focus": index.focus,
        "excerpts": index.excerpts,
    }
    return request, index


def test_candidates_bound_to_original_section_do_not_copy_or_promote_text():
    content = f"## 配送\r\n   {RULE}\r\n"
    item, index = sample(content)
    original = "前置说明。\n" + content
    index.originals[0] = original
    before = deepcopy(item)
    hints = passage_hints(item)
    assert hints == [["C1", content.index(RULE), content.index(RULE) + len(RULE)]]
    rows = candidate_summary(item, index)
    assert rows == [
        {
            "chapter": "C1",
            "evidence_key": "key0",
            "document_revision_id": "doc0",
            "section_revision_id": "section0",
            "start": original.index(RULE),
            "end": original.index(RULE) + len(RULE),
        }
    ]
    assert item == before and RULE not in str(rows) and not index.focus and not index.selected
    # A transformed excerpt cannot turn an ambiguous physical source into a pointer.
    index.originals[0] += RULE
    assert not candidate_summary(item, index)
    assert not candidate_summary(dict(item, excerpts=["new selection"]), index)


@pytest.mark.parametrize(
    "text",
    [
        f"待核对{RULE}",
        f"核实状态：{RULE}",
        f"# {RULE}",
        QUESTION,
        MISSING,
        RULE + "\n" + RULE,
        "发货前必须先确认付款方式。",
        "出库后配送单的生成规则仍需补充。",
        f"仅适用于其他功能，{RULE}",
    ],
)
def test_no_reuse_of_pending_ambiguous_unrelated_or_routing_lines(text):
    item, index = sample(text)
    assert not passage_hints(item) and not candidate_summary(item, index)


def test_no_reuse_of_similar_timing_for_another_event_or_subject():
    item, index = sample("该项目入库完成后立即生成配送单。", "该项目出库完成后立即生成包装单。", RULE)
    assert passage_hints(item) == [["C3", 0, len(RULE)]]
    assert [p["section_revision_id"] for p in candidate_summary(item, index)] == ["section2"]
    combined = "\n".join([*item["excerpts"], "该项目出库完成前立即生成配送单。"])
    item, index = sample(combined)
    start = combined.index(RULE)
    assert passage_hints(item) == [["C1", start, start + len(RULE)]]
    assert [p["start"] for p in candidate_summary(item, index)] == [start]


def test_context_only_and_focus_cannot_be_reintroduced_as_new_support():
    item, index = sample(RULE, RULE, RULE)
    item["context_only"] = ["C1"]
    assert passage_hints(item) == [["C2", 0, len(RULE)]]
    assert [p["section_revision_id"] for p in candidate_summary(item, index)] == ["section1"]
    with pytest.raises(ReplyRejected):
        resolve(item, [Support(evidence_id="C1", fact="已生成", quote=RULE)])
    index.add("original", "section1", RULE, claim=RULE, document="doc1")
    assert not candidate_summary(item, index)
    assert not passage_hints(item)


def test_hints_do_not_replace_budget_or_add_citation_identity(monkeypatch):
    item, _ = sample(RULE)
    before = deepcopy(item)
    signature = delivery_signature("graph", "id", "gap", item)
    monkeypatch.setattr(ai, "request_input_tokens", lambda body: 20 if "passage_hints" in str(body) else 10)
    (guided,), body = ai._batches(dict(CONFIG, max_input_tokens=20), [item], structured=True)[0]
    assert guided["passage_hints"] == [["C1", 0, len(RULE)]]
    assert guided["excerpts"] == before["excerpts"] and item == before
    assert signature == delivery_signature("graph", "id", "gap", guided)
    assert body["input"][1]["content"].count(RULE) == 1
    assert guided == json.loads(body["input"][1]["content"])["gaps"][0]
    with pytest.raises(ReplyRejected):
        resolve(guided, [Support(evidence_id="E1", fact="已生成", quote="")])
    (plain,), _ = ai._batches(dict(CONFIG, max_input_tokens=10), [item], structured=True)[0]
    assert plain == item
    with pytest.raises(DomainError, match="超出模型输入预算"):
        ai._batches(dict(CONFIG, max_input_tokens=9), [item], structured=True)


def test_hints_do_not_complete_partial_evidence_or_override_conflict():
    generic = "出库完成后可通过配送单号查询对应记录。"
    item, _ = sample(generic)
    assert passage_hints(item)
    assert rejection(QUESTION, [generic], missing=MISSING, passages=item["excerpts"]) == "insufficient"
    rule = "出库完成后允许查看配送单。"
    item, _ = sample(rule + "\n出库完成后禁止查看配送单。")
    assert passage_hints(item)
    assert rejection(QUESTION, [rule], missing=MISSING, passages=item["excerpts"]) == "conflict"


@fixtures.pytestmark
def test_existing_chapter_guides_one_paid_request_and_blocks_implicit_repeat(x):
    message = "通过渠道流水号查询原单时保留交易记录。"
    ev, _ = x.add_doc(message + "\n" + ANSWER)
    rid = x.snapshot("guide")

    def change(graph):
        x.public(graph)
        graph["gaps"][0].update(question="超时后如何回查原单的交易结果？", missing_evidence="渠道流水号")

    x.change(rid, change)
    gap, _ = x.submit(rid, dict(ev, claim=message), reassess=False)
    run = background(x, gap)
    assert run()[gap["key"]]["answerability"] == "answerable"
    assert run()[gap["key"]]["answerability"] == "answerable"
    item = x.calls[0][0]
    assert any(item["excerpts"][int(ch[1:]) - 1][start:end] == ANSWER for ch, start, end in item["passage_hints"])
    assert ANSWER not in str(item["focus"])
    status = data(x.review(operation_id=str(uuid4())))["operation_status"]
    assert status["gap_blockers"][gap["gap_id"]] == "already_evaluated" and not status.get("resume_token")
    assert len(x.calls) == 1 and amounts(x) == (1, 105)
    assert x.read()["status"] != "已核实"


@pytest.mark.parametrize("structured", [False, True])
def test_unrelated_document_and_explicit_coverage_workflows_keep_dispatch_payload(structured):
    request, _ = sample(RULE)
    del request["focus"]
    if structured:
        del request["target"]  # A document task has no graph target.
    (sent,), body = ai._batches(CONFIG, [request], structured=structured)[0]
    assert sent == request
    assert body["input"][0]["content"] == (ai.STRUCTURED_INSTRUCTIONS if structured else ai.INSTRUCTIONS)
    assert json.loads(body["input"][1]["content"]) == {"gaps": [request]}


def test_scoped_instruction_and_context_are_fenced_selectively():
    from vks_api.business_graph_contracts import GraphMenu
    from vks_api.graph_review_comparison import context_hash
    from vks_api.service import canonical, sha

    item, _ = sample(RULE)
    menu = GraphMenu(label="仓库", package_key=uuid4(), page_ref="a" * 64)
    business = ("仓库管理", menu, "default")
    for scoped in (True, False):
        request = dict(item, missing=MISSING if scoped else "生成规则")
        body = ai._model_body(CONFIG, [request], structured=True)
        prompt = body["input"][0]["content"]
        assert ("已限定适用范围" in prompt) == scoped
        assert ("不把这些要求另设为资料门槛" in prompt) != scoped
        assert ("无需另行实测" in prompt) != scoped
        legacy = sha(
            canonical(
                [
                    "graph-context-v2",
                    "gap",
                    business[0],
                    menu.model_dump(mode="json"),
                    business[2],
                    request["question"],
                    request["missing"],
                    request["target"],
                    request["focus"],
                ]
            )
        )
        assert (context_hash(request, "gap", business) != legacy) == scoped


@fixtures.pytestmark
def test_same_paid_material_and_changed_context_is_not_redispatched_or_reused(x, monkeypatch):
    from types import SimpleNamespace

    from vks_api import knowledge_maintenance_run as run_module
    from vks_api import maintenance_evidence
    from vks_api.knowledge_maintenance_run import MaintenanceExecutor, graph_question, resolve_scope

    from tests.versioning.test_gap_acceptance import prepare

    gap = prepare(x, ANSWER)
    graph = x.scope["graph_key"]
    cfg = SimpleNamespace(
        actions={"collect_evidence", "reevaluate"}, conditions=SimpleNamespace(assessment_origin={"service_model"})
    )
    origin = {
        "rule_id": str(uuid4()),
        "rule_version": 1,
        "root_event_id": str(uuid4()),
        "origin_run_id": str(uuid4()),
        "input_fingerprint": "1" * 64,
    }
    release = x.snapshot("paid")
    with x.s.db() as s:
        _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})
        current, _ = graph_question(x.s, s, x.o, x.pid, release, graph, gap["key"])
    executor = MaintenanceExecutor(x.s, str(uuid4()), 1)
    executor.refresh_sources = True
    run = SimpleNamespace(id=origin["origin_run_id"], checkpoint_json={"evaluation_calls": {}})
    executor._fence = lambda s, lock=False: (None, run, x.o, cfg)
    executor._claim_model = lambda *args: True
    recorded = []
    executor._record_step = lambda step, **kwargs: recorded.append(step)

    def attempt():
        return executor._assessment(x.pid, x.aid, x.o, cfg, scope, {}, origin, (release, graph, current))

    paid = attempt()
    assert paid["answerability"] == "answerable"
    monkeypatch.setattr(run_module, "evaluate_gap_materials", lambda *a, **kw: pytest.fail("duplicate dispatch"))
    with monkeypatch.context() as patch:
        patch.setattr(maintenance_evidence, "context_hash", lambda *a: "a" * 64)
        assert attempt() is None
        assert recorded[-1]["code"] == "ASSESSMENT_NOT_AUTHORITATIVE"
    assert attempt()["assessment_id"] == paid["assessment_id"]
    assert len(x.calls) == 1 and amounts(x) == (1, 105)
