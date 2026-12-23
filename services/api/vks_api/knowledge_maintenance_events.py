"""Record maintenance inputs in the transaction that changes the draft."""

from .knowledge_workbench_contracts import OriginEvent
from .models import KnowledgeOriginEvent, uid
from .reading import ReadingService
from .service import canonical, sha


def record_document_change(
    service,
    s,
    actor,
    analysis,
    *,
    change_set_id=None,
    origin=None,
    revision_ids,
    kind="documents_changed",
    defer_graph_update=False,
    package_changes=None,
):
    revision_ids = sorted(set(revision_ids))
    if not revision_ids and not package_changes:
        return None
    revisions = ReadingService(service).revision_rows(s, revision_ids)
    if any(row.project_id != analysis.project_id for row in revisions) or len(revisions) != len(revision_ids):
        raise ValueError("event revisions must belong to the draft project")
    inputs = {
        "revision_ids": revision_ids,
        "selection_version": analysis.selection_version,
        "change_set_id": change_set_id,
        "origin": OriginEvent.model_validate(origin).model_dump(mode="json") if origin is not None else None,
    }
    if package_changes:
        inputs["package_changes"] = package_changes
        # A revert to a previously seen composition is still a new activation.
        fingerprint = sha(canonical([analysis.id, kind, analysis.selection_version, package_changes, revision_ids]))
    else:
        fingerprint = sha(canonical([analysis.id, kind, revision_ids]))
    event = KnowledgeOriginEvent(
        id=uid(),
        project_id=analysis.project_id,
        analysis_set_id=analysis.id,
        actor_id=actor.id,
        kind=kind,
        input_sha256=fingerprint,
        inputs_json=inputs,
    )
    s.add(event)
    # Reuse the existing event. The in-process wakeup runs only after commit.
    s.info.setdefault("vks_changed_drafts", set()).add((analysis.project_id, analysis.id))
    if not revision_ids:
        return event.id
    from .graph_evolution_schedule import record_event

    record_event(s, analysis.project_id, kind)
    from .graph_auto_evolution import queue_document_change

    if not defer_graph_update:
        queue_document_change(service, s, actor, analysis, revision_ids)
    return event.id
