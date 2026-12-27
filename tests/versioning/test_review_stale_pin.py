"""A negative history link never authorizes a changed proof."""

from types import SimpleNamespace as Row

import pytest
from vks_api import assessment_diagnostics, business_graph_generation, business_graphs, knowledge_assessments
from vks_api import assessment_inheritance as pins
from vks_api.documents import DocumentService
from vks_api.service import DomainError


@pytest.fixture
def example(monkeypatch):
    question = Row(key="q", gap_id="one", question="设备状态如何同步？", missing_evidence="同步时点", evidence_keys=["proof"])
    direct = Row(key="proof", claim="设备上报状态。", document_revision_id="log", section_revision_id="event")
    old = Row(key="guide", claim="手册说明", document_revision_id="base", section_revision_id="first")
    new = Row(key="guide", claim=old.claim, document_revision_id="current", section_revision_id="last")
    chapters = {
        k: Row(id=k, project_id="pid", entity_id=owner, name=owner, content=content, metadata_json={}, locator={})
        for k, owner, content in [
            ("base", "manual", "手册说明"), ("first", "intro", "手册说明"),
            ("current", "manual", "手册说明，更新"), ("last", "intro", "手册说明，更新"),
        ]
    }
    chapters["source"] = Row(entity_id="event-section", content="原引文", semantic_content_sha256="digest")
    chapters["first"].semantic_content_sha256 = "manual-digest"
    chapters["log"] = Row(id="log", entity_id="events")
    for key in ("events", "manual", "intro", "event-section"):
        chapters[key] = Row(id=key, stable_key=key, project_id="pid",
                            type="document" if key in ("events", "manual") else "section")
    members = {"log": {"source"}, "base": {"first"}}
    monkeypatch.setattr(DocumentService, "section_members", staticmethod(
        lambda s, entity, doc, wanted: wanted & members[doc.id]))
    db = Row(get=lambda _, rid: chapters[rid])
    choices = {"manual": "current", "intro": "last"}
    service = Row(links=Row(service=object(), _visible_rows=lambda *a, **kw: chapters),
                  _project_evidence=lambda session, visible, refs: refs)
    args = {"graph_key": "monitor", "menu": "screen", "title": "记录", "default_scenario_key": "start", "gaps": [question]}
    before, after = (Row(**args, evidence=[direct, dep]) for dep in (old, new))
    record = {"graph_key": "monitor", "gap_reviews": {"q": "proof_changed"}, "gap_ids": {"q": "one"}, "release_id": "v1"}
    receipt = {
        "receipt": {"subject": {"graph_key": "monitor", "gap_key": "q"}, "answerability": "insufficient",
                    "evaluator_version": "test"},
        "graph_release_id": "v1", "supporting": [],
        "used_evidence": [{"document_id": "events", "document_revision_id": "log", "section_key": "event-section",
                           "source_scope": {"project_id": "pid", "analysis_set_id": "draft"},
                           "section_revision_id": "source", "quote": "原引文",
                           "content_sha256": "digest", "source_span": {"start": 0, "end": 3}}],
        "question": knowledge_assessments._question_fingerprint(question, []),
    }
    pin = {"validity": "stale", "assessment_id": "negative"}
    monkeypatch.setattr(business_graphs, "graph_gap_key", lambda *a: "q")
    monkeypatch.setattr(business_graph_generation, "review_contexts", lambda g: {"q": (g.title, ["proof", "guide"])})
    monkeypatch.setattr(assessment_diagnostics, "_selected_quotes", lambda row: [["原引文"]] + [[] for _ in row["used_evidence"][1:]])
    monkeypatch.setattr(knowledge_assessments, "_stored_receipt", lambda *a: receipt)
    monkeypatch.setattr(knowledge_assessments, "_receipt_question", lambda *a: (question, []))
    monkeypatch.setattr(knowledge_assessments, "_authorize_receipt_inputs", lambda *a: None)

    def check():
        receipt["receipt"]["input_fingerprint"] = knowledge_assessments._input_fingerprint(
            receipt["question"], receipt["used_evidence"], "test", None)
        return pins._stale_reference(service, db, None, "pid", choices, before, after, record, record,
                                     "q", pin, lambda left, right: False)

    return Row(**locals())


def test_only_non_cited_context_can_drift(example):
    x = example
    assert x.check()
    x.receipt["used_evidence"].append({
        "document_id": "manual", "document_revision_id": "base", "section_revision_id": "first",
        "section_key": "intro", "quote": "手册说明", "content_sha256": "manual-digest",
        "source_span": {"start": 0, "end": 4}, "source_scope": {"project_id": "pid", "analysis_set_id": "draft"},
    })
    assert not x.check()
    x.receipt["used_evidence"].pop()
    x.question.evidence_keys.append("guide")
    assert not x.check()
    x.question.evidence_keys.pop()
    x.record["gap_judgments"] = {"q": {}}
    assert not x.check()


def test_historical_link_refuses_new_meaning_or_new_authority(example):
    x = example
    x.pin["validity"] = "current"
    assert not x.check()
    x.pin["validity"] = "stale"
    x.receipt["receipt"]["answerability"] = "answerable"
    assert not x.check()
    x.receipt["receipt"]["answerability"] = "insufficient"
    x.new.claim = "新规则"
    assert not x.check()
    x.new.claim = x.old.claim
    x.chapters["last"].content += x.old.claim
    assert not x.check()
    x.chapters["last"].content = x.old.claim
    x.chapters["last"].metadata_json["scope"] = "改版"
    assert not x.check()


def test_missing_source_or_receipt_permission_is_a_barrier(example, monkeypatch):
    x = example
    x.service._project_evidence = lambda *a: {}
    assert not x.check()

    def restricted(*a):
        raise DomainError("VKS_FORBIDDEN", "unreadable", 403)

    monkeypatch.setattr(knowledge_assessments, "_authorize_receipt_inputs", restricted)
    with pytest.raises(DomainError):
        x.check()


def test_partial_support_must_bind_to_its_original_input(example, monkeypatch):
    example.chapters["source"].content += "原引文"
    assert not example.check()
    example.chapters["source"].content = "原引文"
    monkeypatch.setattr(assessment_diagnostics, "_selected_quotes", lambda record: None)
    assert not example.check()
