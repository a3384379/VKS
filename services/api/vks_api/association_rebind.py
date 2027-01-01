"""Build a local preview only from exactly reproduced, still authorized source material."""

from dataclasses import dataclass

from .association_grounding import source_index, verify_article
from .association_lineage import evidence_body, retained_codes
from .association_roles import blocked
from .models import Analysis, Artifact, Revision
from .service import DomainError, canonical, sha


def context_digest(form):
    return sha(canonical([form.package_id, form.target.model_dump(), form.context.model_dump()]))


def plan_digest(plan):
    return sha(canonical([plan.roles.direct, plan.roles.supplements, plan.context, [
        [e.id, e.row_version, e.to_revision_id, e.evidence_ids, e.validity_status, e.manual_lock]
        for e in (*plan.roles.body_edges, *plan.roles.inspection_edges)
    ]]))


@dataclass
class LocalRenewal:
    result: dict
    generation: dict
    key: str
    stamp: dict | None
    equivalent: dict
    required: tuple
    supplements: tuple


def exact_renewal(engine, s, actor, pid, form, current, plan, selection, authorized, key, version, stamp):
    from .interactive_ai import cited_sources

    ordinary = form._automatic_update and current["validity_status"] == "valid"
    if (plan.diagrams or not ordinary and current["validity_status"] != "stale"
            or (form.instruction.strip() and not form._maintenance) or form.base_preview_id
            or form._previous_evidence or plan.changed or len(plan.required) != len(plan.roles.direct)
            or any(rid not in plan.required and (not form._maintenance or rid not in plan.roles.supplements)
                   for rid in form.additional_section_revision_ids)
            or form.target.model_dump() != current["target"]):
        return None
    point = s.get(Revision, current["point_revision_id"])
    artifact = s.get(Artifact, point.artifact_id)
    old = artifact.metadata_json.get("interactive_generation", {})
    if old.get("citation_recovery"):
        return None
    inputs = old.get("input_revision_ids")
    if (not inputs or old.get("origin") != "model" or old.get("confidence", 0) < .7
            or artifact.metadata_json.get("original_artifact_id") != form.package_id
            or any(point.metadata_json.get(k) for k in ("applicability", "outcome", "exceptions"))):
        return None
    if old.get("context_digest"):
        if old["context_digest"] != context_digest(form):
            return None
    elif not ordinary or old.get("request_key") != key:
        # A legacy point cannot prove its old request context by label alone.
        return None
    inherited = set(inputs) | set(plan.roles.direct)
    equivalent = engine._equivalent_inputs(s, actor, pid, form, artifact, inherited, selection, authorized)
    if (inherited - authorized.keys() - equivalent.keys()
            or tuple(equivalent.get(rid, rid) for rid in plan.roles.direct) != plan.required):
        return None
    if not ordinary and not any(a != b for a, b in zip(plan.roles.direct, plan.required)):
        return None
    sources = [authorized[rid] for rid in plan.required]
    if cited_sources(evidence_body(point.content), plan.required) != set(plan.required):
        return None
    index = source_index(sources, stable_source=plan.stable_source, terms=plan.terms)
    try:
        verify_article(point.content, plan.required, index)
        if not retained_codes(point.content, point.content, plan.required, sources, index=index, revision_context=plan.context):
            return None
    except DomainError:
        return None
    generation = {
        **old, "request_key": key, "local_rebind": True, "context_digest": context_digest(form),
        "lineage_digest": plan_digest(plan), "input_revision_ids": [equivalent.get(rid, rid) for rid in inputs],
        "local_maintenance": form._maintenance,
    }
    result = {
        "title": point.name, "explanation": point.content, "confidence": old["confidence"],
        "model_id": old["model_id"], "unknowns": list(old.get("unknowns", [])), "cached": True,
        "binding_id": current["id"] if ordinary else None, "saved": ordinary,
        "sections": current["sections"] if ordinary else sources, "selection_version": version,
        "retrieval": "本地逐项核对原文与引用",
    }
    if not ordinary:
        result["revision_context"] = [{**item, "citation": item["position"]} for item in plan.context]
        result["baseline"] = {
            "title": point.name, "explanation": point.content, "sections": current["sections"],
            "point_revision_id": point.id, "binding_version": current["binding_version"],
        }
    return LocalRenewal(result, generation, key, stamp, equivalent, plan.required, plan.roles.supplements)


def reject_unverified_refresh(engine, s, actor, pid, form, analysis, selection, config):
    """A refusal-only check. A successful check still needs the complete corpus."""
    from .association_grounding import protected_passages
    from .association_lineage import resolve_lineage
    from .models import Entity
    from .prototype_evidence import proof_key

    if (not s.info.get("vks_read_only") or not form._automatic_update or form._maintenance
            or form.instruction or form.additional_section_revision_ids or form.base_preview_id
            or form.batch_id or form._previous_evidence or form._verified_entry or analysis.state == "frozen"):
        return
    checking_rules = False
    try:
        current = engine._reassociation_guard(s, actor, pid, form)
        if (not current or current["origin"] != "model" or current["validity_status"] != "valid"
                or current["package_id"] != form.package_id or current["target"] != form.target.model_dump()):
            return
        point = s.get(Revision, current["point_revision_id"])
        if (not point or not point.content or point.content != current["summary"] or point.name != current["title"]
                or any(point.metadata_json.get(k) for k in ("applicability", "outcome", "exceptions"))):
            return
        direct = point.metadata_json.get("citation_revision_ids")
        rows = current["sections"]
        if not direct or [r["revision_id"] for r in rows[:-1]] != direct:
            return
        # The binding projection already validated membership. Check its
        # full text, selected document and scope in this same read snapshot.
        selected = {}
        for item in rows:
            chapter = s.get(Revision, item["revision_id"])
            doc = s.get(Revision, item["document_revision_id"])
            if (not chapter or not doc or selection.get(doc.entity_id) != doc.id
                    or not engine.service._visible_revision(s, actor, pid, doc)
                    or chapter.name != item["name"] or not chapter.content or chapter.content != item["content"]
                    or doc.name != item["document_name"] or chapter.artifact_id != doc.artifact_id):
                return
            entity = s.get(Entity, doc.entity_id)
            if not entity or entity.stable_key != chapter.metadata_json.get("document_key"):
                return
            if item is rows[-1]:
                if entity.type != "prototype_proof" or not (
                    entity.stable_key == proof_key(current) or
                    entity.stable_key.startswith("material.") and doc.metadata_json.get("legacy_inspection")
                ):
                    return
            elif entity.type != "document":
                return
            selected[chapter.id] = item
        plan = resolve_lineage(engine.service, s, actor, analysis, current, selection, selected,
                               allow_source=config["allow_source"])
        if (not plan.roles.supplements or plan.changed or plan.required != plan.roles.direct
                or tuple(r["revision_id"] for r in plan.context) != plan.roles.direct):
            return
        index = source_index((selected[rid] for rid in plan.required), stable_source=plan.stable_source, terms=plan.terms)
        # A partial view cannot disprove a terminology declaration.
        from .association_terms import needs_terms

        if needs_terms(point, plan.stable_source):
            return
        checking_rules = True
        protected_passages(point.content, plan.required, index, revision_context=plan.context)
    except Exception as error:
        # Only this exact failure from protected_passages can replace a
        # full-corpus check. All other failures retry the authoritative path.
        if (checking_rules and isinstance(error, DomainError) and error.code == "VKS_EVIDENCE_STALE"
                and error.details.get("reason_code") == "unverified_rule"):
            raise


def current_plan(engine, s, actor, pid, form, current, state):
    from .association_lineage import resolve_lineage

    analysis = s.get(Analysis, form.analysis_set_id)
    selection = engine.links.reader.scope(s, actor, pid, analysis.id, None)[2]
    authorized = {row["revision_id"]: row for row in state[1]}
    if form.package_id != current["package_id"] or form.target.model_dump(exclude={"open_steps"}) != {
        key: value for key, value in current["target"].items() if key != "open_steps"
    }:
        blocked("source_invalid")
    point = s.get(Revision, current["point_revision_id"])
    if point and any(point.metadata_json.get(k) for k in ("applicability", "outcome", "exceptions")):
        # The generated title/summary format cannot round-trip these fields.
        blocked("unverified_rule")
    plan = resolve_lineage(engine.service, s, actor, analysis, current, selection, authorized,
                           allow_source=state[0]["allow_source"])
    return plan, selection, authorized


def recheck(engine, s, actor, pid, form, current, state, generation, output=None):
    if generation.get("increment"):
        from .association_increment import recheck as verify_increment

        return verify_increment(engine, s, actor, pid, form, current, state, generation, output)
    if not current or current["origin"] != "model":
        return
    plan, selection, authorized = current_plan(engine, s, actor, pid, form, current, state)
    if plan.diagrams and not generation.get("citation_recovery"):
        blocked("source_invalid")
    if generation.get("lineage_digest") != plan_digest(plan):
        blocked("citation_mismatch")
    if generation.get("citation_recovery"):
        from .association_recovery import recover
        from .association_recovery_review import verify_review

        if generation.get("verified_entry"):
            form = form.model_copy()
            form._maintenance = True
            form._verified_entry = generation["verified_entry"]
        recovered = recover(engine, s, actor, pid, form, current, plan, selection, authorized, state[3], state[4], None)
        if not recovered:
            blocked("source_changed")
        candidate, witnesses = recovered
        if (any(generation.get(k) != v for k, v in candidate.generation.items())
                or not verify_review(generation, len(witnesses), witnesses=witnesses)):
            blocked("citation_mismatch")
    elif generation.get("local_rebind"):
        # Private maintenance flags are not in the serialized public form.
        # Only the service's immutable preview can supply this provenance.
        if generation.get("local_maintenance"):
            form = form.model_copy()
            form._maintenance = True
        verified = exact_renewal(engine, s, actor, pid, form, current, plan, selection, authorized,
                                 state[3], state[4], None)
        if not verified:
            blocked("source_changed")


def complete_local(engine, actor, pid, form, candidate, validate_scope, record_preview, preview, *, usage_id=None):
    result = candidate.result
    if result["saved"]:
        return result
    if preview:
        preview_id = engine._save_reassociation_preview(
            actor, pid, form, result, candidate.key, candidate.generation, validate_scope,
            usage_id=usage_id, record_preview=record_preview, required_sources=candidate.required,
            rebuilt_from_current_sources=bool(candidate.generation.get("citation_recovery")),
            equivalent_inputs=candidate.equivalent, initial_version=result["selection_version"],
            initial_stamp=candidate.stamp,
        )
        if form._maintenance:
            result["_verified_supplements"] = candidate.supplements
        return {**result, "preview_id": preview_id, "can_confirm": True}
    from .interactive import InteractiveBinding
    from .prototype_edit import PointText

    def validate(s, _analysis, _choices):
        current = engine._reassociation_guard(s, actor, pid, form)
        if validate_scope:
            validate_scope(s)
        state = engine._unchanged(actor, pid, form, candidate.key, result["selection_version"], s)
        recheck(engine, s, actor, pid, form, current, state, candidate.generation)

    payload = InteractiveBinding(
        analysis_set_id=form.analysis_set_id, package_id=form.package_id, target=form.target,
        point=PointText(title=result["title"], summary=result["explanation"]),
        section_revision_ids=list(candidate.required), binding_id=form.binding_id,
        binding_version=form.binding_version, point_revision_id=form.point_revision_id,
    )
    saved = engine.links.save(actor, pid, payload, None, "assistant-local." + candidate.key,
                              generation=candidate.generation, validate=validate)
    return {k: v for k, v in {**result, **saved, "saved": True}.items() if k not in {"revision_context", "baseline"}}
