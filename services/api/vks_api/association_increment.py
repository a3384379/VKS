"""Authenticate the existing article independently of any newly selected text."""

from dataclasses import dataclass

from sqlalchemy import select

from .association_drafts import draft_allowed
from .association_enrichment import (
    apply_enrichment,
    enrichment_candidates,
    enrichment_prompt,
    parent_ids,
    review_worthy,
    reviewed_decision,
)
from .association_grounding import conflict
from .association_rebind import context_digest
from .association_recovery import _complete, _origin_citations, citation_groups
from .association_roles import blocked
from .models import Analysis, Artifact, Idempotency, Relation, Revision
from .prototype_edit import PointText, _edges
from .service import DomainError, canonical, sha
from .token_budget import request_input_tokens

_COVERED = "prototype.increment.covered.v1"


def _all_covered(answer, candidates):
    # Called only after strict decoding, complete review and a current-scope
    # readback. Never remember low confidence, unsupported or uncertain replies.
    return (answer["choice"] == 0 and answer["confidence"] >= .7
            and bool(answer.get("reviews")) and len(answer["reviews"]) == len(candidates)
            and set(answer["reviews"].values()) == {"covered"})


@dataclass
class Check:
    direct: tuple
    supplements: tuple
    groups: list
    candidates: list
    authorized: dict
    data: dict
    label: str
    draft_id: str
    equivalents: dict

    def fingerprint(self):
        return sha(canonical([self.data, self.candidates, self.groups, self.label, self.draft_id, self.equivalents]))


def inspect(engine, s, actor, pid, form, current, state):
    """Only the active, unchanged source IDs can be carried. No remapping or rewording."""
    from .reading import review_policy_scope

    if s.info.get("vks_policy_traversal") is not None:
        return _inspect(engine, s, actor, pid, form, current, state)
    # Only share immutable policy lookups during this one read. A new
    # request, delivery or write must obtain a fresh scope.
    with review_policy_scope(s):
        return _inspect(engine, s, actor, pid, form, current, state)


def _inspect(engine, s, actor, pid, form, current, state):
    from .association_lineage import resolve_lineage
    from .association_refresh import _matching_inputs
    from .document_embeds import may_have_embeds
    from .reassociation_batches import pending_migration

    if pending_migration(s, pid, form.analysis_set_id):
        blocked("source_changed")
    config, chapters, _, _, _, editable = state
    if (not editable or not current or current["origin"] != "model" or current["validity_status"] != "valid"
            or current["excluded"] or current["target"] != form.target.model_dump()
            or current["package_id"] != form.package_id or form.release_id or form.base_preview_id
            or form.additional_section_revision_ids or form.mode != "documents"):
        blocked("source_invalid")
    service = engine.service
    binding = s.get(Relation, current["id"])
    if (not binding or binding.analysis_set_id != form.analysis_set_id
            or binding.row_version != form.binding_version or binding.to_revision_id != form.point_revision_id
            or binding.validity_status != "valid"):
        blocked("source_changed")
    selected = engine.links.reader.scope(s, actor, pid, form.analysis_set_id, None)[2]
    point = s.get(Revision, binding.to_revision_id)
    action = s.get(Revision, binding.from_revision_id)
    allowed = {r["revision_id"]: r for r in chapters}
    edges = _edges(s, s.get(Analysis, form.analysis_set_id), point.id)
    plan = resolve_lineage(service, s, actor, s.get(Analysis, form.analysis_set_id), current, selected,
                           allowed, allow_source=config["allow_source"], pinned=True)
    roles = plan.roles
    direct = roles.direct
    if (point.content != current["summary"] or point.name != current["title"]
            or action.metadata_json["interactive_anchor"]["target"] != current["target"]
            or [e.to_revision_id for e in roles.body_edges] != list(direct)
            or any(point.metadata_json.get(k) for k in ("applicability", "outcome", "exceptions"))):
        blocked("source_changed")
    art = s.get(Artifact, point.artifact_id)
    wording = PointText(title=point.name, summary=point.content).model_dump(mode="json")
    if sha(canonical(wording)) != art.sha256 or sha(service.read_artifact(art)) != art.sha256:
        blocked("citation_mismatch")
    old = art.metadata_json.get("interactive_generation", {})
    inputs = old.get("input_revision_ids")
    # Hold projected rows for the duration of this transaction. Both
    # preview and point receipts recheck each input, including visibility.
    if isinstance(inputs, list) and all(isinstance(rid, str) for rid in inputs):
        pinned = engine.links.reader.reading.revision_rows(s, inputs, metadata_only=True)
        if len(pinned) != len(inputs):
            blocked("source_invalid")
    if (not old.get("request_key") or old.get("origin") != "model" or type(old.get("confidence")) not in (float, int)
            or not .7 <= old["confidence"] <= 1 or not old.get("model_id") or not isinstance(inputs, list)
            or not inputs or not all(isinstance(rid, str) and rid for rid in inputs)
            or not _matching_inputs(s, pid, inputs, art)
            or len(inputs) != len(set(inputs))
            or not _origin_citations(engine, s, actor, pid, point, art, old, direct)):
        blocked("source_invalid")
    # The point may retain its first prototype through package updates.
    # The committed preview binds the last generation to its actual package.
    receipt = art
    if old.get("preview_id"):
        previous = engine._read_reassociation_preview(s, actor, pid, old["preview_id"])
        receipt = s.get(Artifact, old["preview_id"])
        origin, result = previous["form"], previous["result"]
        if (previous.get("generation") != {k: v for k, v in old.items() if k != "preview_id"}
                or previous.get("request_key") != old.get("request_key") or not old.get("request_key")
                or any(origin.get(k) != form.model_dump()[k] for k in ("analysis_set_id", "package_id", "target"))
                or origin.get("binding_id") not in (None, binding.id)
                or result.get("title") != point.name or result.get("explanation") != point.content
                or not _matching_inputs(s, pid, inputs, receipt)):
            blocked("source_changed")
    if receipt.metadata_json.get("original_artifact_id") != form.package_id:
        blocked("source_invalid")
    groups = (citation_groups(point, direct) if "citation_groups" in point.metadata_json
              else [[rid] for rid in direct])
    if not groups or not _complete(point.content, len(groups)):
        blocked("citation_mismatch")
    rows = {}
    for rid in direct:
        chapter = s.get(Revision, rid)
        row = allowed[rid]
        if (may_have_embeds(chapter) or chapter.name != row["name"] or chapter.content != row["content"]
                or selected.get(chapter.entity_id) != rid):
            blocked("source_changed")
        did = row["document_revision_id"]
        doc = s.get(Revision, did)
        ids = doc.metadata_json.get("section_revision_ids", ())
        if (selected.get(doc.entity_id) != did or rid not in ids or not service._visible_revision(s, actor, pid, doc)):
            blocked("source_invalid")
        # A filtered-out parent makes the section hierarchy ambiguous. Do
        # not infer siblings from a permission-filtered or ranked subset.
        if all(i in allowed and allowed[i]["document_revision_id"] == did for i in ids):
            rows.update((i, allowed[i]) for i in ids)
    label = form.target.label
    if plan.changed or plan.required != direct:
        blocked("source_changed")
    if not set(direct) <= rows.keys():
        blocked("source_unavailable")
    # Rank exactly the authorized full documents admitted above. A
    # target-specific inspection outside them must not rebuild a global
    # index or change a sibling's rank. Never cache an access decision.
    scope_key = ("increment", tuple((rid, row["document_revision_id"]) for rid, row in rows.items()))
    index = engine._index(scope_key, list(rows.values()))
    choices = enrichment_candidates(index, rows, list(direct), point.content, label, groups=groups)
    excluded = {s.get(Revision, e.to_revision_id).entity_id for e in edges
                if e.excluded and e.from_revision_id == point.id and e.relation_type == "supported_by_section"}
    eligible = []
    for option in choices:
        source = s.get(Revision, option["revision_id"])
        # A retired revision cannot veto a newer, explicitly active citation
        # of the same entity. resolve_roles rejects excluded direct IDs.
        if ((source.id not in direct and source.entity_id in excluded) or may_have_embeds(source)
                or source.metadata_json.get("origin") == "prototype_inspection"
                or source.id in roles.supplements):
            continue
        eligible.append(option)
    parents = parent_ids(eligible, rows)
    for rid in {i for ids in parents.values() for i in ids}:
        parent = s.get(Revision, rid)
        if (not parent or may_have_embeds(parent) or parent.name != rows[rid]["name"]
                or parent.content != rows[rid]["content"]
                or selected.get(parent.entity_id) != rid or not service._visible_revision(s, actor, pid, parent)):
            blocked("source_unavailable")
    lecture = None
    if eligible:
        from .association_lectures import increment_lecture
        from .explanation_batches import binding_reference

        lecture = increment_lecture(service, s, actor, pid, binding_reference(current))
        if lecture and lecture.status != "reusable" and roles.supplements:
            # An unresolved lecture must retain the exact input order. Do
            # not insert a new section before a pinned prototype supplement.
            eligible = [option for option in eligible if option["revision_id"] in direct]
            parents = parent_ids(eligible, rows)
    equivalents, original_ids, draft_id = {}, [], art.id
    if eligible and old.get("citation_recovery"):
        from .association_origin import original_draft

        draft_id, equivalents, original_ids = original_draft(
            engine, s, actor, pid, form, config, point, selected, allowed,
        )
    elif eligible:
        equivalents = engine._equivalent_inputs(s, actor, pid, form, receipt, set(inputs), selected, allowed)
        if (not draft_allowed(service, s, actor, pid, config, art)
                or not draft_allowed(service, s, actor, pid, config, receipt)
                or set(inputs) - allowed.keys() - equivalents.keys()):
            blocked("draft_restricted")
    if eligible and not form.instruction.strip() and not review_worthy(eligible, point.content):
        eligible = []
    data = {"original_inputs": original_ids, "ancestors": {rid: [[i, sha(rows[i]["content"])] for i in ids] for rid, ids in parents.items()},
            "lecture": [lecture.artifact_id, lecture.status, sha(canonical(lecture.original))] if lecture else None,
            "point": point.content_sha256, "binding": binding.id, "version": binding.row_version,
            "edges": [[x.id, x.row_version, x.to_revision_id, x.evidence_ids] for x in (
                *roles.body_edges, *roles.inspection_edges)], "confidence": old["confidence"],
            "unknowns": old.get("unknowns", [])}
    return Check(direct, roles.supplements, groups, eligible, rows, data, label, draft_id, equivalents)


def unchanged(current, config, version):
    return {**{k: current[k] for k in ("citation_groups", "recovery") if k in current},
            "title": current["title"], "explanation": current["summary"], "confidence": 0,
            "sections": current["sections"], "binding_id": current["id"], "unknowns": [],
            "model_id": config["model_id"], "saved": False, "cached": False, "enrichment": "unchanged",
            "selection_version": version, "retrieval": "没有核实到可新增的内容，原关联保持不变"}


def prepare(engine, actor, pid, form, state, current, check, stamp, pipeline):
    from .association_decisions import request_identity, reuse
    from .interactive_ai import PreparedInference, prototype_target

    config, chapters, corpus, key, version, editable = state
    if not check.candidates:
        return {**unchanged(current, config, version), "cached": True}
    messages, schema = enrichment_prompt(check.candidates, current["summary"], check.label, form.instruction, authorized=check.authorized)
    spec = {"name": "association_enrichment", "strict": True, "schema": schema}
    if config["protocol"] == "responses":
        body = {"model": config["model_id"], "input": messages, "store": False,
                "text": {"format": {"type": "json_schema", **spec}}, "max_output_tokens": config["max_output_tokens"]}
    else:
        body = {"model": config["model_id"], "messages": messages, "response_format": {
            "type": "json_schema", "json_schema": spec}, "max_completion_tokens": config["max_output_tokens"]}
    bound = request_input_tokens(body)
    if bound > config["max_input_tokens"]:
        raise DomainError("VKS_LIMIT_EXCEEDED", "增量复核超出模型预算，已保留原关联", 422)

    def reserve():
        return engine.ai.reserve(actor, pid, config, bound, prototype_target=prototype_target(form), purpose="association")

    identity = request_identity(actor, pid, form, check.fingerprint(), config, corpus, {"rule": _COVERED}, body)
    # An explicit single refresh or a directed retry can always reassess.
    # Never cache a source permission, model answer, or a positive choice.
    if (not form.instruction.strip() and not config.get("_chatgpt_plan")
            and (form._maintenance or form._enrich or form.batch_id and not form.base_preview_id)):
        with engine.links.reader.reading.db() as s:
            covered = s.scalar(select(Idempotency.response_json).where(
                Idempotency.actor_id == actor.id, Idempotency.project_id == pid,
                Idempotency.operation == _COVERED, Idempotency.key == identity,
            ))
        if covered == {"covered": True}:
            return {**unchanged(current, config, version), "cached": True}
    previous = reuse(form, identity) if not config.get("_chatgpt_plan") else None
    usage = previous[1] if previous else None if pipeline else reserve()
    return PreparedInference(config, chapters, key, version, editable, current, check.candidates, body,
                             usage, reserve, model_draft_ids=(check.draft_id,), inference_key=identity,
                             overlap_response=previous[0] if previous else None, preview_stamp=stamp, increment=check)


def render(check, choice, current):
    text, order = apply_enrichment(check.candidates, choice, check.authorized, list(check.direct),
                                   current["summary"], check.label, groups=check.groups)
    if not choice or not text.startswith(current["summary"] + "\n\n") or [i for i in order if i in check.direct] != list(check.direct):
        conflict()
    PointText(title=current["title"], summary=text)
    return text, order


def _mapping(check, order):
    if all(len(g) == 1 for g in check.groups):
        return {}
    return {"citation_groups": check.groups + [[i] for i in order if i not in check.direct]}


def recheck(engine, s, actor, pid, form, current, state, generation, output=None):
    check = inspect(engine, s, actor, pid, form, current, state)
    receipt = generation["increment"]
    if check.fingerprint() != receipt["fingerprint"]:
        blocked("source_changed")
    text, order = render(check, receipt["choice"], current)
    groups = _mapping(check, order).get("citation_groups")
    if (groups != generation.get("citation_groups") or output is not None and output.get("citation_groups") != groups
            or sha(text) != receipt["digest"] or order != receipt["order"]
            or output is not None and (output.get("enrichment") != "added" or output["explanation"] != text
                                       or output["title"] != current["title"]
                                       or output["sections"] != [check.authorized[i] for i in order])):
        conflict()


def finish(engine, actor, pid, form, prepared, response, validate_scope, record_preview, preview, tokens):
    from .association_inference import decoded

    check = prepared.increment
    config, current = prepared.config, prepared.current
    try:
        answer = decoded(response, config["protocol"])
    except (ValueError, TypeError, KeyError, IndexError):
        conflict()
    choice, confidence = reviewed_decision(answer, check.candidates, current["summary"])
    if not choice:
        with engine.links.reader.reading.db() as s:
            if validate_scope:
                validate_scope(s)
            active = engine._reassociation_guard(s, actor, pid, form)
            state = engine._unchanged(actor, pid, form, prepared.key, None, s)
            if inspect(engine, s, actor, pid, form, active, state).fingerprint() != check.fingerprint():
                blocked("source_changed")
        result = unchanged(current, config, state[4])
    else:
        text, order = render(check, choice, current)
        inputs = list(dict.fromkeys([*check.direct, *check.supplements, *check.data["original_inputs"], *(r["revision_id"] for r in check.candidates),
                                     *(i for ids in check.data["ancestors"].values() for i, _ in ids)]))
        generation = {**_mapping(check, order), "origin": "model", "model_id": config["model_id"], "confidence": min(confidence, check.data["confidence"]),
                      "unknowns": check.data["unknowns"], "context_digest": context_digest(form),
                      "request_key": prepared.key, "input_revision_ids": inputs,
                      "increment": {"fingerprint": check.fingerprint(), "choice": choice,
                                    "digest": sha(text), "order": order}}
        result = {**_mapping(check, order), "title": current["title"], "explanation": text, "confidence": generation["confidence"],
                  "binding_id": current["id"], "saved": False, "cached": False, "model_id": config["model_id"],
                  "unknowns": generation["unknowns"], "enrichment": "added", "selection_version": prepared.version,
                  "sections": [check.authorized[rid] for rid in order], "retrieval": "保留原稿，追加已核实的原文段落",
                  "baseline": {"title": current["title"], "explanation": current["summary"],
                               "sections": current["sections"], "point_revision_id": current["point_revision_id"],
                               "binding_version": current["binding_version"]}}
        preview_id = engine._save_reassociation_preview(
            actor, pid, form, result, prepared.key, generation, validate_scope, usage_id=prepared.usage_id,
            record_preview=record_preview, initial_version=prepared.version, initial_stamp=prepared.preview_stamp,
            required_sources=check.direct, model_draft_ids=prepared.model_draft_ids,
            equivalent_inputs=check.equivalents,
        )
        if preview:
            result.update(preview_id=preview_id, can_confirm=True)
            if form._maintenance:
                result["_verified_supplements"] = list(check.supplements)
        else:
            saved = engine.confirm_reassociations(actor, pid, [preview_id], validate_scope=validate_scope)
            result.update(saved=True, selection_version=saved["selection_version"])
    if prepared.overlap_response is None:
        def remember(s, _usage):
            if (not choice and not config.get("_chatgpt_plan") and not form.instruction.strip()
                    and _all_covered(answer, check.candidates)):
                key = prepared.inference_key
                engine.service.idem(s, actor, pid, _COVERED, key, {"input": key}, lambda: {"covered": True})

        engine.ai.settle(prepared.usage_id, config, *tokens, "succeeded", on_settled=remember)
        if not config.get("_chatgpt_plan"):
            from .association_decisions import publish

            publish(form, prepared.inference_key, response, prepared.usage_id)
    else:
        result["cached"] = True
    return result
