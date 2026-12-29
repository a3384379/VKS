"""Track workspace writes at the application transaction boundary."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import event, inspect, select

from ..models import Analysis
from .models import ProjectCommit, ProjectHead

if TYPE_CHECKING:
    from .projection import VerifiedInputs

ANALYSIS_SCOPED = {
    "analysis_set_entity",
    "analysis_set_source",
    "document_presentation",
    "document_reference_index",
    "evidence",
    "relation",
}
PROJECT_SCOPED = {
    "studio_workspace",
    "prototype_settings",
    "knowledge_property_schema",
    "material_trash",
    "v5_graph_selection",
}


@dataclass
class DocumentChanges:
    analysis_id: str
    relations: set[str] = field(default_factory=set)
    new_evidence: set[str] = field(default_factory=set)
    rewrote_evidence: bool = False
    verified: "VerifiedInputs | None" = None

    def projection_options(self):
        if self.rewrote_evidence:
            return {}
        return {"relation_changes": self.relations, "evidence_additions": self.new_evidence}


def track_document(service, session, pid, analysis_id):
    """Only opt in from a dedicated document writer, before its first change."""
    from ..inference_pipeline import WRITE_SESSION
    from .checkpoint import note_document_edit
    from .projection import VerifiedInputs

    if (WRITE_SESSION.get() is None and session.bind.dialect.name == "sqlite"
            and not session.info.get("v5_changed_scopes")
            and not (session.new or session.dirty or session.deleted)):
        head = session.get(ProjectHead, pid)
        if head is not None:
            note_document_edit(service, pid)
            root = session.get(ProjectCommit, head.head_commit_id).root_hash
            verified = VerifiedInputs.current(service, session, pid, analysis_id, root)
            session.info.setdefault("v5_document_changes", DocumentChanges(analysis_id, verified=verified))


def _collect(session, _context, _instances):
    # ORM flushes may occur midway through a business operation. Retain the
    # identities until the outer transaction is ready to commit.
    candidates = session.info.setdefault("v5_changed_scopes", set())
    document = session.info.get("v5_document_changes")
    new = session.new
    for row in new | session.dirty | session.deleted:
        table = getattr(type(row), "__tablename__", None)
        if table in ANALYSIS_SCOPED:
            candidates.add((None, row.analysis_set_id))
            if document is not None and row.analysis_set_id == document.analysis_id:
                if table in ("relation", "evidence") and row.id is None:
                    # A database-generated identity is unavailable until flush.
                    document.rewrote_evidence = True
                elif table == "relation":
                    document.relations.add(row.id)
                elif table == "evidence":
                    if row in new:
                        document.new_evidence.add(row.id)
                    else:
                        document.rewrote_evidence = True
        elif table in PROJECT_SCOPED or table == "knowledge_saved_view" and (
            row.visibility == "project" or "project" in inspect(row).attrs.visibility.history.deleted
        ):
            candidates.add((row.project_id, None))
        elif table == "analysis_set":
            candidates.add((row.project_id, row.id))


def start(session):
    event.listen(session, "before_flush", _collect)


def record_reference_insertions(session, analysis_id, values):
    changes = session.info.get("v5_document_changes")
    if changes is not None and changes.analysis_id == analysis_id:
        changes.relations.update(row["id"] for row in values)


def attach_initial_import(session, pid, aid):
    """Establish a workspace for an API import under its existing project lock."""
    from ..materials import StudioWorkspace

    if session.get(StudioWorkspace, pid) is None:
        analysis = session.get(Analysis, aid)
        if analysis is not None and analysis.project_id == pid and analysis.state == "draft":
            session.add(StudioWorkspace(project_id=pid, analysis_set_id=aid))


def finish(service, session):
    if not session.in_transaction() or not session.is_active:
        return
    from ..materials import StudioWorkspace
    from .service import capture_workspace

    if not any(row for row in session.new | session.dirty | session.deleted) and not session.info.get(
        "v5_changed_scopes"
    ):
        return
    session.flush()
    scopes = session.info.pop("v5_changed_scopes", set())
    if not scopes:
        return
    finished = session.info.get("v5_captured_projects", set())
    actors = session.info.get("v5_audit_actors", {})
    project_ids = {pid for pid, _aid in scopes if pid}
    analysis_ids = {aid for _pid, aid in scopes if aid}
    for start_index in range(0, len(analysis_ids), 400):
        batch = sorted(analysis_ids)[start_index : start_index + 400]
        project_ids.update(
            session.scalars(select(StudioWorkspace.project_id).where(StudioWorkspace.analysis_set_id.in_(batch)))
        )
    for pid in sorted(project_ids - finished):
        if not service.catalogue_writes and session.get(ProjectHead, pid) is None:
            continue
        workspace = session.get(StudioWorkspace, pid)
        active = session.get(Analysis, workspace.analysis_set_id) if workspace else None
        if active is not None and active.state == "draft":
            actor_id, kind = actors.get(pid, (active.created_by, "workspace.update"))
            document = session.info.get("v5_document_changes")
            options = {}
            if document and document.analysis_id == active.id:
                # A first edit after restart, an untracked SQL change or a
                # rewritten evidence row always receives a full projection.
                options["check_document"] = True
                if document.verified and not document.rewrote_evidence:
                    options.update(document.projection_options(), document_base=document.verified)
            capture_workspace(service, session, actor_id, pid, kind=kind, **options)
