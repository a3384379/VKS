"""Read-only citation checks for unchanged, previously confirmed associations."""

from .association_drafts import draft_allowed
from .association_grounding import protected_passages, source_index
from .association_rebind import context_digest, current_plan
from .association_recovery import _complete
from .models import Artifact, Revision
from .service import DomainError, canonical, sha

REVIEW_NOTICE = "仅复核原文引用与原型补证，正文未更新，业务规则仍待核实"


def _matching_inputs(s, pid, inputs, *artifacts):
    """Match the input receipts on both the preview and the committed point."""
    rows = [s.get(Revision, rid) for rid in inputs]
    if any(not row or row.project_id != pid for row in rows):
        return False
    for artifact in artifacts:
        refs = artifact.metadata_json.get("input_revision_provenance")
        if not isinstance(refs, list) or not all(isinstance(r, dict) and isinstance(r.get("revision_id"), str)
                                                 for r in refs):
            return False
        by_id = {r["revision_id"]: r for r in refs}
        if len(by_id) != len(refs):
            return False
        for row in rows:
            ref = by_id.get(row.id, {})
            if (ref.get("entity_id") != row.entity_id or ref.get("artifact_id") != row.artifact_id
                    or ref.get("sha256") != row.content_sha256):
                return False
    return True


def _same_chapter(engine, s, actor, pid, prior, current):
    # A new document revision can select the same immutable chapter. Require
    # explicit membership in both versions of the same logical document.
    if not isinstance(prior, dict) or any(prior.get(k) != current.get(k) for k in (
        "revision_id", "name", "content", "document_name",
    )):
        return False
    if not prior.get("document_revision_id"):
        return False
    before = s.get(Revision, prior["document_revision_id"])
    after = s.get(Revision, current["document_revision_id"])
    return (all(doc and doc.project_id == pid and engine.service._visible_revision(s, actor, pid, doc)
                and doc.name == current["document_name"]
                and current["revision_id"] in doc.metadata_json.get("section_revision_ids", ())
                for doc in (before, after)) and before.entity_id == after.entity_id)


def review_citations(engine, s, actor, pid, form, current, *, validate_scope=None, state=None):
    """After a rule refusal, recheck destinations only. Never issue a preview or a write receipt."""
    if (not form.refresh or not form.analysis_set_id or form.release_id or form._maintenance
            or form._verified_entry or form._previous_evidence or form.additional_section_revision_ids
            or form.base_preview_id or form.batch_id or form.item_id or form.instruction or not form.binding_id):
        return None
    if validate_scope:
        validate_scope(s)
    binding = engine._reassociation_guard(s, actor, pid, form)
    if (not binding or current != binding or binding["origin"] != "model" or binding["validity_status"] != "valid"
            or form.target.model_dump() != binding["target"] or form.package_id != binding["package_id"]):
        return None
    point = s.get(Revision, binding["point_revision_id"])
    art = s.get(Artifact, point.artifact_id)
    old = art.metadata_json.get("interactive_generation", {})
    inputs = old.get("input_revision_ids")
    if (not old.get("preview_id") or not old.get("model_id") or old.get("origin") != "model"
            or not isinstance(old.get("confidence"), (int, float)) or not .7 <= old["confidence"] <= 1
            or not isinstance(inputs, list) or not inputs or not all(isinstance(r, str) and r for r in inputs)
            or len(set(inputs)) != len(inputs) or old.get("citation_recovery") or old.get("local_rebind")
            or "citation_groups" in point.metadata_json or point.content != binding["summary"]
            or point.name != binding["title"] or old.get("context_digest", context_digest(form)) != context_digest(form)):
        return None
    state = state or engine.prepare(actor, pid, form, session=s)
    if not state[5] or not draft_allowed(engine.service, s, actor, pid, state[0], art):
        return None
    plan, selection, authorized = current_plan(engine, s, actor, pid, form, binding, state)
    direct = plan.roles.direct
    if (not plan.roles.supplements or plan.changed or plan.required != direct
            or tuple(row["revision_id"] for row in plan.context) != direct
            or not set(direct) <= set(inputs) or not _complete(point.content, len(direct))):
        return None
    # A partial-corpus rejection does not establish the outcome of a full
    # check. Never divert a refresh that can be processed by the normal path.
    index = source_index((authorized[rid] for rid in direct), stable_source=plan.stable_source, terms=plan.terms)
    try:
        protected_passages(point.content, direct, index, revision_context=plan.context)
    except DomainError as error:
        if error.code != "VKS_EVIDENCE_STALE" or error.details.get("reason_code") != "unverified_rule":
            raise
    else:
        return None

    previous = engine._read_reassociation_preview(s, actor, pid, old["preview_id"])
    preview = s.get(Artifact, old["preview_id"])
    origin, result = previous["form"], previous["result"]
    if (preview.metadata_json.get("original_artifact_id") != form.package_id
            or not draft_allowed(engine.service, s, actor, pid, state[0], preview)
            or not old.get("request_key") or previous.get("request_key") != old["request_key"]
            or previous.get("generation") != {k: v for k, v in old.items() if k != "preview_id"}
            or any(origin.get(k) != form.model_dump()[k] for k in (
                "analysis_set_id", "package_id", "target", "context", "binding_id",
            ))
            or not isinstance(origin.get("binding_version"), int) or origin["binding_version"] >= form.binding_version
            or result.get("title") != point.name or result.get("explanation") != point.content
            or any(result.get(k) != old[k] for k in ("confidence", "model_id"))
            or not isinstance(result.get("sections"), list) or len(result["sections"]) != len(direct)
            or not all(_same_chapter(engine, s, actor, pid, prior, authorized[rid])
                       for prior, rid in zip(result["sections"], direct, strict=True))):
        return None
    wording = {"title": point.name, "summary": point.content, "applicability": "", "outcome": "", "exceptions": ""}
    if sha(canonical(wording)) != art.sha256 or not _matching_inputs(s, pid, inputs, art, preview):
        return None
    # The preview is the package-specific source of the input list. The
    # point's first artifact can refer to a much older prototype.
    if set(inputs) - authorized.keys():
        equivalents = engine._equivalent_inputs(s, actor, pid, form, preview, set(inputs), selection, authorized)
        if set(inputs) - authorized.keys() - equivalents.keys():
            return None
    return {
        "title": point.name, "explanation": point.content, "confidence": 0.0,
        "model_id": old["model_id"], "unknowns": [*old.get("unknowns", []), REVIEW_NOTICE], "cached": True,
        "binding_id": binding["id"], "saved": False, "sections": binding["sections"],
        "selection_version": state[4], "retrieval": REVIEW_NOTICE,
    }
