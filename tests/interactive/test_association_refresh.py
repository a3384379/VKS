"""A citation-only review cannot authorize a rewrite or a new saved version."""

import pytest
from sqlalchemy import select
from vks_api.association_rebind import current_plan, plan_digest
from vks_api.association_refresh import REVIEW_NOTICE
from vks_api.interactive import InteractiveBinding
from vks_api.models import Artifact, Relation, Revision, uid
from vks_api.service import DomainError

from tests.interactive import test_renewal_lineage as lineage

materials = lineage.materials
schedule = lineage.schedule
HISTORY = "每次换班不得超过三天。 [1]"


@pytest.fixture
def legacy(schedule):
    """Create a historical preview and point without using a model or today's rewrite gate."""
    engine, actor, pid, aid, _, _, ordinary, rid, proof = schedule
    ordinary.mode = "documents"
    form = lineage.guided(engine, actor, pid, aid, ordinary)
    current = engine.links.bindings(actor, pid, aid)[0]
    with engine.links.reader.reading.db() as s:
        state = engine.prepare(actor, pid, form, session=s)
        plan, _, _ = current_plan(engine, s, actor, pid, form, current, state)
    result = {"title": "轮班说明", "explanation": HISTORY, "sections": current["sections"][:1],
              "model_id": "synthetic", "confidence": .86, "unknowns": []}
    generation = {"origin": "model", "model_id": "synthetic", "confidence": .86, "input_revision_ids": [rid],
                  "request_key": state[3], "unknowns": [], "lineage_digest": plan_digest(plan)}
    preview_id = engine._save_reassociation_preview(
        actor, pid, form, result, state[3], generation, usage_id=None, initial_version=state[4],
        rebuilt_from_current_sources=True,
    )
    payload = InteractiveBinding(
        analysis_set_id=aid, package_id=ordinary.package_id, target=ordinary.target,
        binding_id=form.binding_id, binding_version=form.binding_version, point_revision_id=form.point_revision_id,
        section_revision_ids=[rid], point={"title": result["title"], "summary": HISTORY},
    )
    engine.links.save(actor, pid, payload, str(state[4]), uid(), generation={**generation, "preview_id": preview_id})
    return engine, actor, pid, aid, ordinary, rid, proof, preview_id


def test_unchanged_citations_are_rechecked_without_rewriting_or_validating_rules(legacy):
    engine, actor, pid, aid, ordinary, rid, proof, _ = legacy
    before = engine.links.bindings(actor, pid, aid)
    version = engine.links.catalog(actor, pid, aid)["selection_version"]
    result = engine.run(actor, pid, ordinary)
    assert result == engine.run(actor, pid, ordinary)
    assert result["cached"] and not result["saved"] and result["retrieval"] == REVIEW_NOTICE
    assert result["confidence"] == 0 and REVIEW_NOTICE in result["unknowns"]
    assert result["binding_id"] == before[0]["id"] and result["explanation"] == HISTORY
    assert [row["revision_id"] for row in result["sections"]] == [rid, proof]
    assert "preview_id" not in result and "can_confirm" not in result
    assert result["selection_version"] == version == engine.links.catalog(actor, pid, aid)["selection_version"]
    assert engine.links.bindings(actor, pid, aid) == before
    with pytest.raises(DomainError) as caught:
        engine.run(actor, pid, ordinary.model_copy(update={"mode": "explain"}))
    assert caught.value.details["reason_code"] == "unverified_rule"


@pytest.mark.parametrize("case", [
    "forged", "edited", "proof", "revoked", "removed", "causal", "context", "locked", "cancelled",
])
def test_historical_citation_review_fails_closed(legacy, case):
    engine, actor, pid, aid, ordinary, rid, proof, preview_id = legacy
    current = engine.links.bindings(actor, pid, aid)[0]
    with engine.service.db() as s:
        point = s.get(Revision, current["point_revision_id"])
        artifact = s.get(Artifact, point.artifact_id)
        edge = s.scalar(select(Relation).where(Relation.to_revision_id == proof))
        if case == "forged":
            refs = [{**ref, "sha256": "f" * 64} for ref in artifact.metadata_json["input_revision_provenance"]]
            artifact.metadata_json = {**artifact.metadata_json, "input_revision_provenance": refs}
        elif case == "edited":
            point.content = HISTORY.replace("三天", "五天")
        elif case == "proof":
            edge.evidence_ids = s.scalar(select(Relation).where(Relation.to_revision_id == rid)).evidence_ids
        elif case == "revoked":
            preview = s.get(Artifact, preview_id)
            preview.metadata_json = {**preview.metadata_json, "created_by": uid()}
        elif case == "removed":
            edge.excluded = True
        elif case == "causal":
            edge.causal_basis = "correlated_runtime"
        elif case == "context":
            ordinary.context.section_title = "不同范围"
        elif case == "locked":
            s.get(Relation, current["id"]).manual_lock = True

    def validate(s):
        if case == "cancelled":
            raise DomainError("VKS_CANCELLED", "cancelled", 409)

    with pytest.raises(DomainError):
        engine.run(actor, pid, ordinary, validate_scope=validate)
    with engine.service.db() as s:
        assert s.get(Relation, current["id"]).to_revision_id == current["point_revision_id"]


def test_mermaid_only_chapter_is_not_prose_evidence(request, monkeypatch):
    with monkeypatch.context() as historical:
        historical.setattr(lineage, "DOC", "# 排班\n\n```mermaid\ngraph LR\n  A-->B\n```\n")
        engine, actor, pid, _, _, _, ordinary, _, _ = request.getfixturevalue("schedule")
    ordinary.mode = "documents"
    with pytest.raises(DomainError) as caught:
        engine.run(actor, pid, ordinary)
    assert caught.value.details["reason_code"] == "source_invalid"


def test_manual_preview_still_blocks_unverified_prose_and_reports_verified_destinations(legacy):
    engine, actor, pid, aid, ordinary, *_ = legacy
    before = engine.links.bindings(actor, pid, aid)
    form = lineage.guided(engine, actor, pid, aid, ordinary.model_copy(update={"mode": "explain"}))
    with pytest.raises(DomainError) as caught:
        engine.reassociate(actor, pid, form, preview=True)
    assert caught.value.details["reason_code"] == "unverified_rule"
    assert caught.value.details["citations_verified"] is True
    assert caught.value.message == REVIEW_NOTICE
    assert not caught.value.details.get("preview_id")
    assert engine.links.bindings(actor, pid, aid) == before
