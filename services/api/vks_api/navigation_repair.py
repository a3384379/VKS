"""Maintain generated cross-references without treating authored assertions as labels."""

import re
from collections import defaultdict

from .models import Artifact, Entity, Evidence, Relation, Revision, Selection
from .prototype_edit import BindingEdit, PointText, PrototypeEditor, _edges, _evidence, _select


def unchanged_reference(s, analysis, edge, before, after):
    """Local document edit fast path. Never clear a pre-existing review flag."""
    if (edge.relation_type != "supported_by_section" or edge.excluded or edge.validity_status != "valid"
            or before == after or edge.project_id != analysis.project_id):
        return False
    old, current = s.get(Revision, before), s.get(Revision, after)
    if not old or not current or old.project_id != current.project_id or current.project_id != edge.project_id:
        return False
    if (old.entity_id != current.entity_id or old.name != current.name or old.content != current.content
            or old.semantic_content_sha256 != current.semantic_content_sha256):
        return False
    proofs = [s.get(Evidence, key) for key in edge.evidence_ids]
    prior = [p for p in proofs if p and p.project_id == edge.project_id and p.stable_key.startswith("prototype.")]
    if len(prior) != 1 or prior[0].stable_key != "prototype." + old.id or prior[0].artifact_id != old.artifact_id:
        return False
    fresh = _evidence(s, analysis, current, s.get(Artifact, current.artifact_id))
    edge.evidence_ids = [fresh if key == prior[0].id else key for key in edge.evidence_ids]
    return True


def pointer(point):
    """Only the two generated pointer grammars, with no authored qualifications."""
    if any(point.metadata_json.get(key) for key in ("applicability", "outcome", "exceptions", "origin")):
        return None
    match = re.fullmatch(
        r"(?:「(?P<label>[^「」\n]{1,160})」的操作和适用范围|操作、适用条件与原文)"
        r"见「(?P<section>[^「」\n]{1,160})」。\s*\[1\]", point.content.strip(),
    )
    if match and (not match["label"] or point.name == match["label"]):
        return match["section"]
    return None


def verified_pointers(service, s, actor, pid, aid, rows, stale):
    """Require both a unique active binding and independent current page/control evidence."""
    from .prototype_evidence import available, inspect_targets, marker, safe_package

    grouped = defaultdict(list)
    for row in rows:
        rid = row["point_revision_id"]
        if (rid in stale and row["origin"] == "manual" and row["validity_status"] == "valid"
                and pointer(s.get(Revision, rid))):
            grouped[row["package_id"]].append(row)
    verified = {}
    proofs = available(service, s, actor, pid, aid, [item for group in grouped.values() for item in group])
    for package_id, entries in grouped.items():
        package = s.get(Artifact, package_id)
        if not safe_package(s, pid, package):
            continue
        facts = inspect_targets(service.read_artifact(package, session=s), entries)
        topics = {
            (other["target"]["route"], ref["revision_id"])
            for other in entries if other["target"]["selector"] == "body"
            and not other["target"].get("state") and not other["target"].get("open_steps")
            for ref in other["sections"] if ref["name"] in other["target"]["label"]
            and ref["name"] in facts.get(marker(other), ([],))[0]
        }
        for row in entries:
            target = row["target"]
            if marker(row) not in facts or target.get("state") or target.get("open_steps"):
                continue
            captions, _, details = facts[marker(row)]
            label = target["label"]
            if not label.strip() or len(label) > 160 or any(x in label for x in "「」\n"):
                continue
            for section in row["sections"]:
                title = section["name"]
                if not title.strip() or len(title) > 160 or any(x in title for x in "「」\n"):
                    continue
                if target["selector"] == "body":
                    if title not in label or title not in captions:
                        continue
                else:
                    if label not in captions or not details:
                        continue
                    if label != title:
                        proof = proofs.get(marker(row))
                        if not proof or proof.id not in {ref["revision_id"] for ref in row["sections"]}:
                            continue
                        # A caption alone cannot prove the control belongs to this topic.
                        if (target["route"], section["revision_id"]) not in topics:
                            continue
                    elif label not in section["content"]:
                        continue
                verified[row["point_revision_id"], section["revision_id"]] = {
                    **row, "control_proof": proofs[marker(row)].id if marker(row) in proofs else None,
                }
    return verified


def carry_pointer_answer(service, s, actor, pid, ref, point, data, *, original_artifact_id=None):
    """The new point orders edges by citation IDs. Keep the answer's independent numbering."""
    from .explanation_batches import store_bound_explanation

    ids = point.metadata_json["citation_revision_ids"]
    if sorted(ids) != sorted(ref["section_ids"]) or not set(data["section_ids"]) <= set(ids):
        raise ValueError("Pointer sources changed")
    item = {**ref, "point_revision_id": point.id, "section_ids": ids}
    return store_bound_explanation(service, s, actor, pid, item, data, original_artifact_id=original_artifact_id)


def migrate_pointer(service, s, actor, analysis, row, edge, current):
    from .explanation_batches import binding_reference, readable_capabilities, saved_explanations

    pid = analysis.project_id
    prior = s.get(Revision, edge.from_revision_id)
    old_title = pointer(prior)
    if not old_title or not current.content.strip() or not service._can(s, actor, pid, "knowledge:edit"):
        return False
    edges = [e for e in _edges(s, analysis, prior.id) if not e.excluded]
    bindings = [e for e in edges if e.relation_type == "has_business_point"]
    refs = [e for e in edges if e.relation_type == "supported_by_section"]
    if (len(bindings) != 1 or bindings[0].id != row["id"] or not bindings[0].manual_lock
            or len(edges) != len(refs) + 1 or any(e != edge and e.validity_status != "valid" for e in edges)
            or not all(service._visible_relation(s, actor, pid, e) for e in edges)):
        return False
    original = prior.metadata_json.get("citation_revision_ids", [])
    if not original or len(original) != len(refs) or len(refs) > 20:
        return False
    old = s.get(Revision, original[0])
    if (not old or old.entity_id != current.entity_id or old.project_id != pid
            or not service._visible_revision(s, actor, pid, old)):
        return False
    binding = bindings[0]
    label = row["target"]["label"]
    if old_title == current.name:
        return False  # No rename: do not waive the ordinary introduction check.
    if label == current.name and prior.name != old_title:
        return False
    if row["target"]["selector"] == "body":
        if prior.name.replace(old_title, current.name) != label:
            return False
    elif label != current.name and not any(
        x.to_revision_id == row["control_proof"] and x != edge for x in refs
    ):
        return False
    ids = [current.id, *[x for x in original[1:] if x != current.id]]
    if set(ids) != {x.to_revision_id for x in refs} or set(ids) != set(binding_reference(row)["section_ids"]):
        return False
    selection = s.get(Selection, (analysis.id, prior.entity_id))
    if not selection or selection.entity_revision_id != prior.id:
        return False
    text = PointText(title=label, summary=f"操作、适用条件与原文见「{current.name}」。[1]")
    ref = binding_reference(row)
    saved = saved_explanations(service, s, pid, [ref], readable_capabilities(service, s, actor, pid), unordered=True)
    point = PrototypeEditor(service)._point_revision(
        s, pid, s.get(Revision, binding.from_revision_id), s.get(Entity, prior.entity_id), prior,
        BindingEdit.model_construct(point=text, section_revision_ids=ids), [s.get(Revision, rid) for rid in ids],
    )
    _select(s, analysis, point)
    binding.to_revision_id = point.id
    binding.evidence_ids = [_evidence(s, analysis, point, s.get(Artifact, point.artifact_id))]
    binding.row_version += 1
    for link in refs:
        link.from_revision_id = point.id
        if link != edge:
            link.row_version += 1
    s.flush()
    if binding.id in saved:
        carry_pointer_answer(service, s, actor, pid, ref, point, saved[binding.id][1],
                             original_artifact_id=saved[binding.id][0])
    service.audit(s, actor, pid, "prototype.pointer.refresh", point.id)
    return True
