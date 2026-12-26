"""Separate coverage of the current chapters from continuity of a previous judgment."""

from copy import deepcopy
from uuid import UUID, uuid4

from vks_api import graph_gap_review
from vks_api.business_graph_contracts import GraphEvidenceInput
from vks_api.business_graph_supplements import GraphSupplements
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_gap_review import GapReview, prepare
from vks_api.graph_review_comparison import compare_all
from vks_api.graph_review_maintenance import reconcile_reviews
from vks_api.knowledge_assessments import graph_question, save_assessment
from vks_api.knowledge_evidence import persist_pack
from vks_api.knowledge_maintenance_run import gap_model_config, resolve_scope
from vks_api.maintenance_evidence import assemble
from vks_api.models import Revision

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import direct
from tests.versioning.test_graph_review_recovery import lose_decision

x, auto, materials, pilot, pytestmark = (
    fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark,
)


def test_full_new_chapter_counts_but_cannot_confirm_old_inputs(x, monkeypatch):
    direct(x)
    verified = x.read()
    key = verified["key"]
    child, _ = x.add_doc("客户可在处理结束后查询渠道回执。")
    rid = x.snapshot("with child")
    config = gap_model_config(x.s, x.o, x.pid)
    calls = len(x.calls)
    with x.s.db() as s:
        section = s.get(Revision, child["section_revision_id"])
        name = "supp_" + UUID(section.id).hex
        pin = GraphEvidenceInput.model_validate(dict(child, key=name, claim="关联补充资料"))
        linked = {key: [(pin, GraphSupplements._model_excerpt(section))]}
        monkeypatch.setattr(graph_gap_review, "linked_materials", lambda *a, **kw: (linked, set(), set()))
        graphs = BusinessGraphService(x.s)
        query = GapReview(**x.scope, gap_ids=[verified["gap_id"]])
        prepared = prepare(graphs, s, x.o, x.pid, query, config)
        selected = graphs._selected_graphs(s, x.o, x.pid, None, x.aid)
        tree, root = selected
        ref = tree.find(x.pid, root, "graphs", "example")
        record = tree.record(ref)
        proof = record["gap_judgments"][key]
        assert list(prepared.citation_indexes[key].inputs) == [*proof["inputs"], name]
        _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})
        gap, _ = graph_question(x.s, s, x.o, x.pid, rid, "example", key)
        built = assemble(x.s, s, x.o, x.pid, x.aid, rid, "example", gap, {"scope": scope},
                         [], config, view={}, autonomous=True)
        pack = {"scope": scope, "items": built.items}
        persist_pack(x.s, s, x.o, x.pid, pack)
        quotes = [{"quote": q, "pack_id": pack["pack_id"],
                   "item_id": next(i["item_id"] for i in built.items if q in i["quote"])} for q in proof["quotes"]]
        save_assessment(x.s, s, x.o, x.pid, {
            "graph_release_id": rid, "graph_key": "example", "gap_key": key, "pack_id": pack["pack_id"],
            "answerability": "answerable", "reason": proof["reason"], "quotes": quotes,
        }, model_config=config, review_context=built.context)
        s.flush()

        def compare(current):
            result, = compare_all(graphs, s, x.o, x.pid, x.aid, selected, record, key, ref, current)
            assert result.order == "later_receipt" and not result.comparable
            assert "graph_inputs_changed" in result.reasons and not result.missing_quotes
            return result

        row = compare(prepared)
        assert row.covered_inputs == row.required_inputs == len(proof["inputs"]) + 1
        assert "inputs_incomplete" not in row.reasons
        for change in ({"content_sha256": "0" * 64}, {"document_revision_id": str(uuid4())},
                       {"section_revision_id": str(uuid4())}):
            damaged = deepcopy(prepared)
            damaged.supplements[key][0].update(change)
            row = compare(damaged)
            assert row.covered_inputs == row.required_inputs - 1 and "inputs_incomplete" in row.reasons

    lose_decision(x, key)
    report = reconcile_reviews(x.s, project_id=x.pid, compare=True)
    result, = next(r["receipts"] for r in report["comparisons"] if r["gap_id"] == verified["gap_id"])
    assert result["covered_inputs"] == result["required_inputs"] and not result["comparable"]
    assert not report["eligible"] and not reconcile_reviews(x.s, project_id=x.pid, apply=True)["restored"]
    assert x.read()["status"] == "待验证" and len(x.calls) == calls
