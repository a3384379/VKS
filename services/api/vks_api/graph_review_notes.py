"""Authorize maintenance appends as context for a new review, never as proof or equivalence."""

from sqlalchemy import select

from .business_graph_contracts import GraphEvidenceInput
from .business_graphs import graph_gap_key
from .graph_material import graph_evidence
from .graph_review_sources import same_scope
from .knowledge_maintenance_models import KnowledgeMaintenanceRun
from .models import Artifact, Entity, Job, Revision
from .service import DomainError, canonical, sha


def _append_digest(before, after, key):
    """Recognize the exact append performed by knowledge_graph_notes.revise."""
    start, end = f"<!-- vks:note:{key} -->", f"<!-- /vks:note:{key} -->"
    if start in before or end in before or after.count(start) != 1 or after.count(end) != 1:
        return None
    note = after[after.index(start):after.index(end) + len(end)]
    body = before.rstrip()
    if note and body + "\n\n" + note + before[len(body):] == after:
        return sha(note)
    return None


def _receipt(service, s, actor, pid, aid, graph, gap, key, digest):
    from .knowledge_assessments import authorize_history_id
    from .knowledge_maintenance import run_projection

    run = KnowledgeMaintenanceRun
    rows = list(s.scalars(select(run).where(
        run.project_id == pid, run.analysis_set_id == aid,
        run.checkpoint_json["note_hashes"][key].as_string().is_not(None),
        run.checkpoint_json["new_revision_ids"][0].as_string().is_not(None),
    ).limit(2)))
    if len(rows) != 1:
        return None
    origin = rows[0]
    checkpoint = origin.checkpoint_json
    changes = [item for item in checkpoint.get("note_changes", ()) if item.get("key") == key]
    if (checkpoint.get("note_hashes", {}).get(key) != digest or len(changes) != 1
            or changes[0].get("kind") != "supplement"):
        return None
    change = changes[0]
    assessment = change.get("assessment")
    job = s.get(Job, origin.job_id)
    if (not job or job.project_id != pid or job.kind != "knowledge_maintenance_run" or job.state != "succeeded"
            or job.input_json.get("run_id") != origin.id or not assessment
            or assessment not in checkpoint.get("assessment_ids", ())):
        return None
    visible = run_projection(service, s, actor, origin, compact=True)
    if visible["state"] != "completed":
        return None
    authorize_history_id(service, s, actor, pid, assessment)
    metadata = s.get(Artifact, assessment).metadata_json
    if (metadata.get("analysis_set_id") != aid or metadata.get("graph_key") != graph.graph_key
            or metadata.get("gap_key") != graph_gap_key(graph.graph_key, gap)):
        return None
    return change, visible["new_revision_ids"]


def _verified_append(graphs, s, actor, pid, aid, graph, gap, doc, section, latest, current):
    service = graphs.links.service
    key = sha(canonical([doc.entity_id, section.entity_id, graph.graph_key, gap.target_key, gap.question]))
    digest = _append_digest(section.content, current.content, key)
    if not digest:
        return False
    receipt = _receipt(service, s, actor, pid, aid, graph, gap, key, digest)
    if not receipt:
        return False
    change, results = receipt
    base, part = (s.get(Revision, change[name]) if change.get(name) else None for name in ("base", "section"))
    outputs = [row for rid in results if (row := s.get(Revision, rid)) and row.entity_id == doc.entity_id]
    if len(outputs) != 1:
        return False
    output = outputs[0]

    def visible(row):
        return row and row.project_id == pid and service._visible_revision(s, actor, pid, row)

    if (not all(visible(row) for row in (base, part, output)) or graph_evidence(base) or graph_evidence(output)
            or not same_scope(doc, base, section, part) or part.content != section.content):
        return False
    entity = s.get(Entity, doc.entity_id)
    members = graphs.links.documents.section_members
    if part.id not in members(s, entity, base, {part.id}):
        return False
    # Later edits to other chapters can issue new physical revision IDs. Check
    # the actual output, including membership and its exact logical chapter.
    possible = s.scalars(select(Revision.id).filter_by(project_id=pid, entity_id=part.entity_id))
    selected = members(s, entity, output, possible)
    if len(selected) != 1:
        return False
    result = s.get(Revision, next(iter(selected)))
    return (visible(result) and same_scope(output, latest, result, current)
            and result.content == current.content and latest.content.count(current.content) == 1
            and base.content.count(part.content) == 1
            and base.content.replace(part.content, current.content, 1) == output.content)


def review_note_inputs(graphs, s, actor, pid, aid, choices, graph, gap, candidates):
    """Return only selected direct chapters. The caller must restrict all aliases to context."""
    matching = [g for g in graph.gaps if g.target_key == gap.target_key and g.question == gap.question]
    if not candidates or matching != [gap]:
        return {}
    refs = {e.key: e for e in graph.evidence}
    accepted, checked = {}, {}
    for key in gap.evidence_keys:
        if key not in candidates:
            continue
        ref, original = candidates[key], refs.get(key)
        if not original or any(getattr(ref, field) != getattr(original, field)
                               for field in ("key", "claim", "document_revision_id", "section_revision_id")):
            continue
        doc, section = (s.get(Revision, str(rid)) for rid in (ref.document_revision_id, ref.section_revision_id))
        if (not doc or not section or doc.project_id != pid or section.project_id != pid
                or section.content_sha256 != original.content_sha256 or graph_evidence(doc)
                or doc.entity_id not in choices or section.entity_id not in choices):
            continue
        latest, current = (s.get(Revision, choices[row.entity_id]) for row in (doc, section))
        if not current or current.id == section.id or not latest or graph_evidence(latest):
            continue
        replacement = GraphEvidenceInput(
            key=key, claim=ref.claim, document_revision_id=latest.id, section_revision_id=current.id,
            content_sha256=current.content_sha256,
        )
        pair = doc.id, section.id
        try:
            if pair not in checked:
                checked[pair] = (
                    all(graphs.links.service._visible_revision(s, actor, pid, row) for row in (doc, section))
                    and key in graphs._evidence(s, actor, pid, choices, [replacement])
                    and same_scope(doc, latest, section, current)
                    and _verified_append(graphs, s, actor, pid, aid, graph, gap, doc, section, latest, current)
                )
            if checked[pair]:
                accepted[key] = replacement
        except DomainError as error:
            if error.status not in (403, 404) and error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                raise
    return accepted
