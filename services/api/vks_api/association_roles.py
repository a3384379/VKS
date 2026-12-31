"""Fail-closed validation of a point's numbered citations and later inspection edges."""

from dataclasses import dataclass

from .models import Analysis, Artifact, Entity, Evidence, Relation, Revision
from .service import DomainError


def blocked(reason):
    # Never include a withheld section's title, position or identity in diagnostics.
    raise DomainError("VKS_EVIDENCE_STALE", "原关联与当前可用依据无法完整核对，保留原稿", 422,
                      details={"reason": reason, "reason_code": reason})


@dataclass(frozen=True)
class CitationRoles:
    direct: tuple[str, ...]
    supplements: tuple[str, ...]
    body_edges: tuple[Relation, ...]
    inspection_edges: tuple[Relation, ...]


def ordered_edges(point, edges):
    """SQL row order isn't the point's citation order. Reconstruct it before projection."""
    direct = point.metadata_json.get("citation_revision_ids")
    if not isinstance(direct, list) or not all(isinstance(r, str) for r in direct):
        return edges
    positions = {rid: index for index, rid in enumerate(direct)}
    return sorted(edges, key=lambda e: positions.get(e["to_revision_id"] if isinstance(e, dict)
                                                     else e.to_revision_id, len(positions)))


def checked_evidence(service, s, actor, pid, edge, revision, *, inspection=False, evidence_id=None):
    reason = "supplement_invalid" if inspection else "source_invalid"
    if edge.project_id != pid or not service._visible_relation(s, actor, pid, edge):
        blocked("source_unavailable")
    if edge.causal_basis != "not_established" or (not evidence_id and len(edge.evidence_ids) != 1):
        blocked(reason)
    proof = s.get(Evidence, evidence_id or edge.evidence_ids[0])
    art = s.get(Artifact, revision.artifact_id)
    if not proof or not art or art.project_id != pid:
        blocked(reason)
    if not service._visible_evidence(s, actor, pid, proof):
        blocked("source_unavailable")
    if (proof.analysis_set_id != edge.analysis_set_id or proof.stable_key != "prototype." + revision.id
            or proof.locator.get("revision_id") != revision.id or proof.artifact_id != art.id
            or proof.content_sha256 != art.sha256 or proof.excerpt != revision.content[:8000]):
        blocked(reason)
    if edge.relation_type == "supported_by_section" and (
        proof.evidence_kind != "manual" or proof.claim != "当前修订的维护说明或原文章节"
    ):
        blocked(reason)
    if edge.relation_type == "has_business_point" and revision.metadata_json.get("origin") == "model" and (
        proof.evidence_kind != "inferred" or proof.claim != "模型根据原文章节推断的控件知识关联"
    ):
        blocked(reason)
    return proof


def _moved_edge(service, s, actor, pid, edge, prior, row):
    """Document edits retarget an edge but leave its numbered point immutable.

    Accept only the original prototype evidence plus verified edit receipts from
    this very entity, or an exact unchanged_reference replacement. Neither path
    can certify that a changed passage is equivalent for local reuse.
    """
    if (not service._visible_revision(s, actor, pid, prior)
            or not service._visible_revision(s, actor, pid, row)
            or prior.entity_id != row.entity_id
            or prior.metadata_json.get("document_key") != row.metadata_json.get("document_key")):
        blocked("source_unavailable")
    if len(edge.evidence_ids) == 1:
        if (prior.name != row.name or prior.content != row.content
                or prior.semantic_content_sha256 != row.semantic_content_sha256):
            blocked("citation_mismatch")
        checked_evidence(service, s, actor, pid, edge, row)
        return
    if not edge.evidence_ids or edge.validity_status not in {"stale", "broken"}:
        blocked("source_invalid")
    checked_evidence(service, s, actor, pid, edge, prior, evidence_id=edge.evidence_ids[0])
    reached = False
    for eid in edge.evidence_ids[1:]:
        proof = s.get(Evidence, eid)
        if not service._visible_evidence(s, actor, pid, proof):
            blocked("source_unavailable")
        if (proof.analysis_set_id != edge.analysis_set_id or proof.evidence_kind != "manual"
                or not proof.stable_key.startswith("document-edit.")):
            blocked("source_invalid")
        chapter = s.get(Revision, proof.stable_key.removeprefix("document-edit."))
        art = s.get(Artifact, proof.artifact_id)
        if (not service._visible_revision(s, actor, pid, chapter) or chapter.entity_id != prior.entity_id
                or not art or art.id != chapter.artifact_id or proof.content_sha256 != art.sha256
                or chapter.content != proof.excerpt):
            blocked("source_invalid")
        reached |= chapter.id == row.id
    if not reached:
        blocked("source_invalid")


def resolve_roles(service, s, actor, pid, binding, point, action, selection, *, edges=None,
                  projected=None, authorized=None, allow_source=False, automatic=True, migrating=False):
    """Validate all unfiltered edges, including those omitted from a caller's projection."""
    from .prototype_evidence import available, marker
    from .reading import permits_project_model

    if (not point or not action or not binding or binding.project_id != pid or binding.excluded
            or binding.relation_type != "has_business_point" or binding.from_revision_id != action.id
            or binding.to_revision_id != point.id or binding.validity_status not in {"valid", "stale"}):
        blocked("source_invalid")
    if automatic and (binding.manual_lock or point.metadata_json.get("origin") != "model"):
        blocked("binding_locked")
    if not all(service._visible_revision(s, actor, pid, row) for row in (point, action)):
        blocked("source_unavailable")
    if any(selection.get(row.entity_id) != row.id for row in (point, action)):
        blocked("source_unselected")
    anchor = action.metadata_json.get("interactive_anchor")
    package = s.get(Artifact, action.artifact_id)
    if (not anchor or not package or anchor.get("package_id") != package.id
            or anchor.get("sha256") != package.sha256 or package.project_id != pid):
        blocked("source_invalid")
    checked_evidence(service, s, actor, pid, binding, point)
    from .documents import canonical, digest

    if digest(canonical({
        "artifact_id": point.artifact_id, "name": point.name, "content": point.content,
        "locator": point.locator, "metadata": point.metadata_json, "schema_version": "1.0",
    })) != point.content_sha256:
        blocked("citation_mismatch")
    direct = point.metadata_json.get("citation_revision_ids")
    if not isinstance(direct, list) or not direct or not all(isinstance(r, str) and r for r in direct):
        blocked("citation_mismatch")
    if edges is None:
        from .prototype_edit import _edges

        edges = _edges(s, s.get(Analysis, binding.analysis_set_id), point.id)
    active = []
    for edge in edges:
        if (not edge.excluded and edge.id != binding.id and point.id in (edge.from_revision_id, edge.to_revision_id)
                and (edge.relation_type != "supported_by_section" or edge.from_revision_id != point.id)):
            blocked("source_invalid")
        if edge.relation_type != "supported_by_section" or edge.from_revision_id != point.id:
            continue
        if edge.analysis_set_id != binding.analysis_set_id:
            blocked("source_invalid")
        if edge.excluded:
            if edge.to_revision_id in direct:
                blocked("source_removed")
            continue
        active.append(edge)
    ordered = ordered_edges(point, active)
    body, extras = ordered[:len(direct)], ordered[len(direct):]
    moved = set()
    if [e.to_revision_id for e in body] != direct:
        # A raw SQL edge has no ordinal. Reconstruct each position from the
        # immutable logical entity and only accept a proven edit chain.
        prior = [s.get(Revision, rid) for rid in direct]
        if not all(service._visible_revision(s, actor, pid, r) for r in prior):
            blocked("source_unavailable")
        by_entity = {r.entity_id: r for r in prior}
        if len(by_entity) != len(direct):
            blocked("citation_mismatch")
        resolved, extras = {}, []
        for edge in active:
            row = s.get(Revision, edge.to_revision_id)
            if not service._visible_revision(s, actor, pid, row):
                blocked("source_unavailable")
            original = by_entity.get(row.entity_id)
            if original is None:
                extras.append(edge)
                continue
            if original.id in resolved:
                blocked("citation_mismatch")
            if original.id != row.id:
                _moved_edge(service, s, actor, pid, edge, original, row)
                moved.add(edge.id)
            resolved[original.id] = edge
        if any(rid not in resolved for rid in direct):
            blocked("citation_mismatch")
        body = [resolved[rid] for rid in direct]
    if len(extras) > 1:
        blocked("supplement_invalid")
    visible = []
    for edge in ordered:
        supplemental = edge in extras
        row = s.get(Revision, edge.to_revision_id)
        if not row or not service._visible_revision(s, actor, pid, row):
            blocked("source_unavailable")
        active_id = selection.get(row.entity_id)
        if active_id == row.id:
            visible.append(row.id)
        elif binding.validity_status == "valid" and not migrating:
            blocked("source_unselected")
        if edge.validity_status != "valid" and (
            active_id == row.id or binding.validity_status != "stale" or edge.validity_status not in {"stale", "broken"}
        ):
            blocked("source_invalid")
        entity = s.get(Entity, row.entity_id)
        if not entity or entity.type != "section" or entity.project_id != pid:
            blocked("source_invalid")
        inspected = edge.metadata_json.get("origin") == "prototype_inspection"
        if supplemental and (not inspected or edge.manual_lock):
            blocked("supplement_invalid")
        if edge.id not in moved:
            checked_evidence(service, s, actor, pid, edge, row, inspection=supplemental)
        if (authorized is not None and (active_id == row.id and row.id not in authorized
                or not permits_project_model(s, pid, s.get(Artifact, row.artifact_id), allow_source=allow_source))):
            blocked("source_unavailable")
        if (inspected or row.metadata_json.get("origin") == "prototype_inspection"
                or (row.name.endswith("· 原型核对 " + marker(anchor)))):
            # A prototype citation may have been numbered in the original body.
            # It needs both its exact position AND a live, target-specific proof.
            proof = available(service, s, actor, pid, binding.analysis_set_id, [anchor]).get(marker(anchor))
            if not proof or proof.id != row.id:
                blocked("supplement_invalid")
    if projected is not None and visible != [r["revision_id"] for r in projected]:
        blocked("citation_mismatch")
    return CitationRoles(tuple(direct), tuple(e.to_revision_id for e in extras), tuple(body), tuple(extras))
