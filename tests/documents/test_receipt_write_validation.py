"""A readable assessment is not sufficient authority to modify a document."""

import pytest
from vks_api import graph_answer_coverage
from vks_api.business_graph_gap_ai import gap_model_config
from vks_api.document_change_sets import ChangeSetService
from vks_api.knowledge_assessments import graph_question, require_current_assessment, save_assessment
from vks_api.knowledge_evidence import persist_pack, resolve_scope
from vks_api.maintenance_evidence import assemble
from vks_api.service import DomainError

from tests.documents import test_knowledge_maintenance as k
from tests.documents.test_change_sets import _apply, _scope, _write
from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_acceptance import prepare

materials, pilot, use_test_data_directory = k.materials, k.pilot, k.use_test_data_directory
auto, x = fixtures.auto, fixtures.x


@pytest.mark.parametrize("case", ["unrelated", "pending", "verified"])
def test_external_receipt_is_checked_before_reference_or_document_write(pilot, monkeypatch, case):
    owner, service, aid, pid, _, _, _, mutate = k._fixture(pilot)
    workspace = service, owner, pid, aid, k.test_materials.MaterialService(service)
    graph, issue = k.test_business_graph_supplements.current_gap(pilot, "Visible question")
    quote = "The inventory sheet is available in the stock module." if case == "unrelated" else k.QUOTE
    heading = "待核对" if case == "pending" else "规则"
    k.install(workspace, {
        "runbook.md": "# Runbook\n\nFollow the [guide](rules.md#visible-question).",
        "rules.md": f"# Rules\n\n## {heading}\n\n### Visible question\n\n{quote}",
    })
    host = k.documents(workspace)["Runbook"]
    [link] = k.reference_query(workspace, host, direction="outgoing")["items"]
    pack = k._data(mutate("/evidence-packs", {"analysis_set_id": aid, "question": issue["question"]}))
    evidence = next(row for row in pack["items"] if quote in row["quote"])
    assert evidence["source"]["section_revision_id"] == link["target_section_revision_id"]
    receipt = k._data(mutate("/assessments", {
        "graph_release_id": graph["release_id"], "graph_key": graph["graph_key"], "gap_key": issue["key"],
        "pack_id": pack["pack_id"], "answerability": "answerable", "evaluator_version": "external",
        "quotes": [{"pack_id": pack["pack_id"], "item_id": evidence["item_id"], "quote": quote}],
        "reason": "The cited document answers the question.",
    }))
    rid = receipt["assessment_id"]
    assert receipt["origin"] == "external_agent"
    monkeypatch.setattr(k.ai_gateway, "request_model", lambda *_: pytest.fail("unexpected model call"))
    write = _write(workspace, host, "# Runbook\n\nUpdated [guide](rules.md#visible-question).")
    intent = {"source_document_id": host["entity_id"], "reference_id": link["reference_id"],
              "assessment_id": rid, "reason": "该引用已核对"}
    service_api = ChangeSetService(service)
    if case != "verified":
        for request in (
            _scope(workspace, [dict(write, assessment_ids=[rid])]),
            _scope(workspace, [write]) | {"acknowledgement_intents": [intent]},
        ):
            with pytest.raises(DomainError, match="已有变化") as stale:
                service_api.prepare(owner, pid, request, "blocked")
            assert stale.value.code == "VKS_EVIDENCE_STALE"
    else:
        plan = service_api.prepare(owner, pid, _scope(workspace, [dict(write, assessment_ids=[rid])]), "ok")
        with monkeypatch.context() as patch:
            patch.setattr(graph_answer_coverage, "coverage_issue", lambda *_a, **_kw: "requirement")
            result = service_api.apply(owner, pid, plan["change_set_id"], _apply(plan), "blocked-apply")
            [failure] = result["receipts"]
            assert failure["status"] == "conflict" and failure["error_code"] == "VKS_EVIDENCE_STALE"
            assert not failure["new_revision_ids"] and not result["acknowledged_references"]
    with service.db() as session:
        assert require_current_assessment(service, session, owner, pid, rid, current=False) == receipt
    assert k.documents(workspace)["Runbook"]["entity_revision_id"] == host["entity_revision_id"]


@fixtures.pytestmark
def test_model_receipt_reuses_authorized_inputs_but_rechecks_current_business_rule(x, monkeypatch):
    gap = prepare(x, fixtures.ANSWER)
    release = x.snapshot("write guard")
    config = gap_model_config(x.s, x.o, x.pid)
    with x.s.db() as s:
        question, _ = graph_question(x.s, s, x.o, x.pid, release, "example", gap["key"])
        _, _, scope = resolve_scope(x.s, s, x.o, x.pid, {"analysis_set_id": x.aid})
        built = assemble(x.s, s, x.o, x.pid, x.aid, release, "example", question, {"scope": scope}, [], config,
                         view={}, autonomous=True)
        pack = {"scope": scope, "items": built.items}
        persist_pack(x.s, s, x.o, x.pid, pack)
        source = next(i for i in built.items if fixtures.ANSWER in i["quote"])
        saved = save_assessment(x.s, s, x.o, x.pid, {
            "graph_release_id": release, "graph_key": "example", "gap_key": gap["key"],
            "pack_id": pack["pack_id"], "answerability": "answerable", "reason": "已核对",
            "quotes": [{"pack_id": pack["pack_id"], "item_id": source["item_id"], "quote": fixtures.ANSWER}],
        }, model_config=config, review_context=built.context)
        s.flush()
        rid = saved["assessment_id"]
        assert require_current_assessment(x.s, s, x.o, x.pid, rid) == saved
        monkeypatch.setattr(graph_answer_coverage, "coverage_issue", lambda *_a, **_kw: "scope_requirement")
        with pytest.raises(DomainError) as stale:
            require_current_assessment(x.s, s, x.o, x.pid, rid)
        assert stale.value.code == "VKS_EVIDENCE_STALE"
        assert require_current_assessment(x.s, s, x.o, x.pid, rid, current=False) == saved
    assert not x.calls
