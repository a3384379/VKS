"""A server-authored note can restore a review input, never a historical citation."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from vks_api import knowledge_assessments, knowledge_maintenance
from vks_api.business_graph_contracts import GraphEvidenceInput, GraphGapInput
from vks_api.business_graphs import graph_gap_key
from vks_api.documents import DocumentService
from vks_api.graph_review_citations import ReplyRejected, Support, resolve
from vks_api.graph_review_notes import review_note_inputs
from vks_api.graph_review_supplements import context_chapters
from vks_api.knowledge_graph_notes import revise
from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun
from vks_api.models import Artifact, Entity, Job, Revision
from vks_api.service import DomainError, canonical, sha


@pytest.fixture
def sample(monkeypatch):
    db = create_engine("sqlite://")
    for model in (Entity, Artifact, Revision, Job, KnowledgeMaintenanceRun):
        model.__table__.create(db)
    with Session(db) as s:
        gap = GraphGapInput(target_key="submit", question="何时提交申请？", missing_evidence="申请时间", evidence_keys=["page"])
        key = sha(canonical(["doc", "section", "module", gap.target_key, gap.question]))
        old = "# 申请说明\n\n填写姓名。\n\n确认申请信息。\n"
        quote = "申请材料齐备后必须提交申请。"
        updated, digest = revise(old, key, gap.question, [quote], None)
        s.add_all([Entity(id="doc", project_id="p", type="document", stable_key="doc"),
                   Entity(id="section", project_id="p", type="section", stable_key="section")])

        def version(text):
            doc_id, sid = str(uuid4()), str(uuid4())
            doc, section = [Revision(
                project_id="p", entity_id=name, artifact_id="material", name=name, id=rid, inline_content=text,
                metadata_json=metadata, content_sha256=sha(rid), semantic_content_sha256=sha(text),
            ) for rid, name, metadata in (
                (doc_id, "doc", {"section_count": 1, "section_revision_ids": [sid]}),
                (sid, "section", {"document_key": "doc"}),
            )]
            s.add_all([doc, section])
            return doc, section

        doc, part = version(old)
        base, prior = version(old)
        output, created = version(updated)
        latest, current = version(updated)
        ref = GraphEvidenceInput(key="page", document_revision_id=doc.id, section_revision_id=part.id,
                                 content_sha256=part.content_sha256, claim="填写姓名。确认申请信息。")
        graph = SimpleNamespace(graph_key="module", gaps=[gap], evidence=[ref])
        assessment = Artifact(
            id="receipt", project_id="p", kind="knowledge_assessment", object_key="data",
            size_bytes=1, sha256=sha("a"), snapshot_id="snapshot", relative_path="receipt",
            metadata_json={"analysis_set_id": "a", "graph_key": "module", "gap_key": graph_gap_key("module", gap)},
        )
        change = {"base": base.id, "section": prior.id, "key": key, "assessment": assessment.id, "kind": "supplement"}
        checkpoint = {"note_hashes": {key: digest}, "new_revision_ids": [output.id], "note_changes": [change],
                      "assessment_ids": [assessment.id]}
        job = Job(id="job", project_id="p", kind="knowledge_maintenance_run", state="succeeded",
                  created_by="user", input_json={"run_id": "run"})
        s.add_all([job, assessment])

        def add_run(rid, job_id):
            s.add(KnowledgeMaintenanceRun(
                id=rid, project_id="p", analysis_set_id="a", job_id=job_id, owner_id="user", rule_id="rule",
                rule_version=1, round=1, root_event_id="event", event_id="event", input_sha256=sha(rid),
                checkpoint_json=checkpoint,
            ))

        hidden = set()
        service = SimpleNamespace(_visible_revision=lambda *args: args[-1].id not in hidden)
        graphs = SimpleNamespace(links=SimpleNamespace(service=service, documents=DocumentService),
                                 _evidence=lambda *_: {} if current.id in hidden else {"page": current})
        choices = {"doc": latest.id, "section": current.id}

        def review():
            return review_note_inputs(graphs, s, "actor", "p", "a", choices, graph, gap, {"page": ref})

        monkeypatch.setattr(knowledge_maintenance, "run_projection", lambda *args, **kwargs: {
            "state": "completed", "new_revision_ids": [output.id],
        })
        monkeypatch.setattr(knowledge_assessments, "authorize_history_id", lambda *_: None)
        yield SimpleNamespace(
            s=s, gap=gap, graph=graph, job=job, add_run=add_run, review=review, current=current, prior=prior,
            base=base, doc=doc, part=part, output=output, created=created, latest=latest, quote=quote,
            updated=updated, hidden=hidden,
        )
    db.dispose()


def test_note_needs_exactly_one_confirmed_append_and_never_supports_a_quote(sample):
    x = sample
    assert not x.review()
    x.add_run("run", "job")
    replacement = x.review()["page"]
    assert str(replacement.section_revision_id) == x.current.id
    pair = (x.latest.id, x.current.id)
    context = context_chapters(x.s, [pair], {pair})
    assert context == ["C1"]
    item = {"excerpts": [x.updated], "context_only": context, "question": x.gap.question,
            "missing": x.gap.missing_evidence}
    with pytest.raises(ReplyRejected) as error:
        resolve(item, [Support(evidence_id="C1", quote=x.quote, fact=x.quote)])
    assert error.value.details["citation_issue"] == "insufficient_support"
    x.add_run("other", "second")
    assert not x.review()


def test_untrusted_notes_changed_inputs_and_unreadable_revisions_are_blocked(sample, monkeypatch):
    x = sample
    x.add_run("run", "job")
    assert x.review()
    for row in (x.doc, x.part, x.current, x.prior, x.base, x.created, x.output):
        x.hidden.add(row.id)
        assert not x.review()
        x.hidden.clear()
    for row, field, value in (
        (x.gap, "missing_evidence", "新范围"), (x.graph, "gaps", [x.gap, x.gap]),
        (x.current, "inline_content", x.updated + "其他变化"),
        (x.current, "inline_content", x.updated.replace(x.quote, "伪造内容")),
        (x.output, "inline_content", "不同的运行产物"), (x.job, "state", "failed"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(row, field, value)
            assert not x.review()
    assert x.review()

    def denied(*_):
        raise DomainError("VKS_FORBIDDEN", "不可访问", 403)

    monkeypatch.setattr(knowledge_assessments, "authorize_history_id", denied)
    assert not x.review()
