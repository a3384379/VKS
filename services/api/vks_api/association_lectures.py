"""Carry a pinned answer after a verified one-to-one repair of its binding."""

from .association_continuity import boundary_note
from .association_recovery import _failure_note, _neutral_note
from .document_embeds import may_have_embeds
from .explanation_batches import binding_reference, readable_capabilities, saved_explanations, store_bound_explanation
from .models import Revision
from .reading import revision_policy


def _compatible_source(service, s, actor, pid, before, after, *, cited):
    source = s.get(Revision, before)
    target = s.get(Revision, after)
    if not all(row and row.project_id == pid and service._visible_revision(s, actor, pid, row)
               for row in (source, target)):
        return False
    if may_have_embeds(source) or may_have_embeds(target):
        return False
    if before == after:
        return True
    if (source.entity_id != target.entity_id or source.name != target.name
            or any(source.metadata_json.get(k) != target.metadata_json.get(k)
                   for k in ("material_package_id", "document_key", "heading_path", "origin"))
            or revision_policy(s, source) != revision_policy(s, target)):
        return False
    if source.content == target.content:
        return source.semantic_content_sha256 == target.semantic_content_sha256
    if cited:
        return False
    # The transaction has already rechecked the full scope proof. For an
    # unquoted input allow only a separately attested, standalone addition.
    old = {"name": source.name, "content": source.content}
    new = {"name": target.name, "content": target.content}
    note = boundary_note(old, new)
    return bool(note and (_neutral_note(note) or _failure_note(old, new, note)))


def carry_recovered_lecture(service, s, actor, pid, prior, point, binding, package_id, target, roles, direct):
    """Run only after the recovery, scope, access and draft checks in the binding transaction."""
    from .interactive import InteractiveKnowledgeService

    old, new = list(roles.direct), list(direct)
    proof = list(roles.supplements)
    if (prior.content != point.content or prior.name != point.name or not old or len(old) != len(new)
            or prior.metadata_json.get("citation_revision_ids") != old
            or prior.metadata_json.get("citation_groups", [[x] for x in old]) != [[x] for x in old]
            or point.metadata_json.get("citation_revision_ids") != new
            or point.metadata_json.get("citation_groups") != [[x] for x in new]
            or len(set(new + proof)) != len(new + proof)):
        return False
    original = {"id": binding.id, "point_revision_id": prior.id, "section_ids": old + proof,
                "package_id": package_id, "target": target}
    caps = readable_capabilities(service, s, actor, pid)
    match = saved_explanations(service, s, pid, [original], caps, unordered=True).get(binding.id)
    if not match:
        return False
    parent, data = match
    # An answer has its own numbered subset, often starting with the inspection.
    # Never substitute a split, a changed business claim or a new observation.
    mapping = dict(zip(old + proof, new + proof, strict=True))
    chosen = data["section_ids"]
    if not all(_compatible_source(service, s, actor, pid, rid, dest, cited=rid in chosen)
               for rid, dest in mapping.items()):
        return False
    rows = InteractiveKnowledgeService(service).bindings(
        actor, pid, aid=binding.analysis_set_id, session=s, binding_id=binding.id,
    )
    if len(rows) != 1 or rows[0]["excluded"] or rows[0]["validity_status"] != "valid":
        return False
    current = binding_reference(rows[0])
    if current != {**original, "point_revision_id": point.id, "section_ids": new + proof}:
        return False
    updated = {**data, "section_ids": [mapping[rid] for rid in chosen]}
    return store_bound_explanation(service, s, actor, pid, current, updated, original_artifact_id=parent)


def increment_lecture(service, s, actor, pid, original):
    """Distinguish absence from a hidden, corrupt or still unverified lecture."""
    from .association_roles import blocked
    from .explanation_batches import assess_explanations

    reserved = set()
    item = assess_explanations(service, s, pid, [original], readable_capabilities(service, s, actor, pid),
                               unordered=True, reserved=reserved).get(original["id"])
    if reserved and (not item or not item.verified_inputs or item.status not in {"reusable", "gap", "pending"}):
        blocked("lecture_pending")
    return item


def _preserve_unresolved(service, s, actor, pid, original, updated, old):
    """Keep the same immutable object pinned as unresolved, never as an answer."""
    from .association_roles import blocked
    from .explanation_batches import _roles, anchor_digest, assess_explanations
    from .exports import allow_artifact, read_original
    from .models import Artifact
    from .prototype_edit import _artifact
    from .reading import ReadingService, artifact_policy, inherited_input_policy, review_policy_scope

    service.require(s, actor, pid, "knowledge:edit")
    caps = readable_capabilities(service, s, actor, pid)
    parent = s.get(Artifact, old.artifact_id)
    reserved = set()
    assess_explanations(service, s, pid, [updated], caps, unordered=True, reserved=reserved)
    if (reserved or not old.verified_inputs or old.status not in {"gap", "pending"}
            or not parent or parent.project_id != pid or not allow_artifact(parent, caps, s)
            or updated["section_ids"][:len(original["section_ids"])] != original["section_ids"]
            or parent.metadata_json.get("point_revision_id") != original["point_revision_id"]
            or parent.metadata_json.get("anchor_digest") != anchor_digest(updated)):
        blocked("lecture_pending")
    # A lecture may use its own order. Preserve that order, including the
    # order of the full input receipt, even if the binding is enumerated differently.
    ids = parent.metadata_json["section_ids"] + [i for i in updated["section_ids"] if i not in original["section_ids"]]
    rows = [s.get(Revision, rid) for rid in [updated["point_revision_id"], *ids]]
    with review_policy_scope(s):
        ReadingService._preload_policy_records(s, pid, {r.artifact_id for r in rows if r and r.artifact_id})
        if not all(r and r.project_id == pid and service._visible_revision(s, actor, pid, r) for r in rows):
            blocked("lecture_pending")
        proof = [{"revision_id": r.id, "entity_id": r.entity_id, "sha256": r.content_sha256,
                  "artifact_id": r.artifact_id, **revision_policy(s, r)} for r in rows]
    pack = s.get(Artifact, updated["package_id"])
    link = _artifact(s, service, pid, pack.snapshot_id, "prototype-explanations", read_original(service, parent),
                     "generated", "application/json", {
                         "point_revision_id": rows[0].id, "anchor_digest": anchor_digest(updated),
                         "section_ids": ids, "lecture_roles": _roles(rows), "input_revision_provenance": proof,
                         "original_artifact_id": parent.id, "lecture_input_sha256": parent.sha256,
                         "preserved_status": old.status,
                         **inherited_input_policy(parent, artifact_policy(s, parent)),
                     })
    if link.sha256 != parent.sha256 or link.object_key != parent.object_key:
        blocked("lecture_pending")


def carry_unchanged_lecture(service, s, actor, pid, prior, point, binding, package_id, target, roles, direct):
    """An appendix cannot change a lecture, its citation order or its existing evidence."""
    from .association_recovery import citation_groups
    from .association_roles import blocked
    from .interactive import InteractiveKnowledgeService

    before = list(roles.direct)
    proof = list(roles.supplements)
    old_groups = citation_groups(prior, before) if "citation_groups" in prior.metadata_json else [[i] for i in before]
    new_groups = citation_groups(point, direct) if "citation_groups" in point.metadata_json else [[i] for i in direct]
    if (not old_groups or not new_groups or new_groups != old_groups + [[i] for i in direct if i not in before]
            or point.name != prior.name or not point.content.startswith(prior.content + "\n\n")
            or [i for i in direct if i in before] != before or len(direct) not in (len(before), len(before) + 1)
            or point.metadata_json["citation_revision_ids"] != direct):
        blocked("citation_mismatch")
    original = {"id": binding.id, "point_revision_id": prior.id, "section_ids": before + proof,
                "package_id": package_id, "target": target}
    rows = InteractiveKnowledgeService(service).bindings(
        actor, pid, aid=binding.analysis_set_id, session=s, binding_id=binding.id,
    )
    updated = {**original, "point_revision_id": point.id, "section_ids": direct + proof}
    if len(rows) != 1 or rows[0]["validity_status"] != "valid" or binding_reference(rows[0]) != updated:
        blocked("citation_mismatch")
    old = increment_lecture(service, s, actor, pid, original)
    if not old:
        return
    if old.status != "reusable":
        _preserve_unresolved(service, s, actor, pid, original, updated, old)
    elif not store_bound_explanation(service, s, actor, pid, updated, old.original, original_artifact_id=old.artifact_id):
        blocked("lecture_pending")
    s.flush()
    new = increment_lecture(service, s, actor, pid, updated)
    if (not new or old.original != new.original or new.status != old.status
            or new.gaps != old.gaps or new.candidate != old.candidate):
        blocked("lecture_pending")
