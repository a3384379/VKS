import pytest


def test_snapshot_mappings_require_final_validation(monkeypatch):
    from types import SimpleNamespace
    from vks_api import assessment_inheritance, knowledge_assessments, knowledge_evidence
    from vks_api.service import DomainError

    session = SimpleNamespace(info={})
    refs = [dict(document_revision_id=key, section_revision_id="old", source_scope={"analysis_set_id": "a"})
            for key in ("first", "bad", "last")]
    monkeypatch.setattr(knowledge_assessments, "resolve_scope", lambda *args: (None, None, {}))
    monkeypatch.setattr(knowledge_evidence, "_selected_scope", lambda *args: (None, None, {}))
    monkeypatch.setattr(assessment_inheritance, "equivalent_ref", lambda *args: dict(args[-1], section_revision_id="new"))

    def validate(*args, **kwargs):
        if args[-1]["document_revision_id"] == "bad":
            raise DomainError("VKS_EVIDENCE_STALE", "changed", 412)

    monkeypatch.setattr(knowledge_assessments, "validate_evidence_ref", validate)
    reasons = []
    inputs = None, session, None, "p", refs
    mapped = knowledge_assessments._current_refs(*inputs, failures=reasons, collect_all=True)
    assert reasons == ["evidence_changed"]
    assert mapped == [[key, "old", key, "new"] for key in ("first", "last")]
    with pytest.raises(DomainError):
        knowledge_assessments._current_refs(*inputs, effective=[])
