"""Apply a prepared state-tree update at the workspace generation boundary."""

from __future__ import annotations

from itertools import batched

from sqlalchemy import insert, select

from ..models import Analysis, Project, uid
from ..service import DomainError
from .models import CommitChange, ProjectCommit, ProjectHead, RetentionRoot
from .state_tree import StateTree


def _conflict():
    return DomainError("VKS_VERSION_CONFLICT", "工作区版本已变化，请重新读取后操作", 412)


def locked_head(session, project_id, expected=None):
    """Serialize commit creation even for a project that does not yet have a head."""
    project = session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    if project is None:
        raise DomainError("VKS_NOT_FOUND", "未找到项目", 404)
    head = session.get(ProjectHead, project_id, populate_existing=True)
    generation = head.workspace_generation if head else 0
    if expected is not None and expected != generation:
        raise _conflict()
    return head


def commit_dto(commit):
    return {
        "project_id": commit.project_id,
        "commit_id": commit.id,
        "parent_id": commit.parent_id,
        "workspace_generation": commit.sequence,
        "root_hash": commit.root_hash,
        "operation_id": commit.operation_id,
        "kind": commit.kind,
        "actor_id": commit.actor_id,
        "created_at": commit.created_at,
        "restore_source_id": commit.restore_source_id,
        **({"new_stored_bytes": commit.new_stored_bytes} if commit.new_stored_bytes is not None else {}),
    }


def publish(
    session,
    objects,
    actor_id,
    analysis,
    changes,
    *,
    expected,
    kind,
    operation_id=None,
    restore_source=None,
    tree=None,
):
    """Publish content, indexed changes, and the current pointer in one transaction.

    The caller authorizes the operation and holds the same transaction for its
    projection writes. Receipt replay belongs to the application operation so
    it can check its full request hash and current permissions.
    """
    head = locked_head(session, analysis.project_id, expected)
    from ..integration_sync import record
    from .storage import write_fence

    write_fence(session)
    if analysis.state != "draft":
        raise DomainError("VKS_VERSION_CONFLICT", "只能提交工作区草稿", 412)
    parent = session.get(ProjectCommit, head.head_commit_id) if head else None
    before = parent.root_hash if parent else None
    tree = tree or StateTree(objects, session)
    after = tree.update(analysis.project_id, before, changes)
    if before == after:
        record(session, analysis.project_id, "commit", parent.id, role="observed")
        return {**commit_dto(parent), "no_op": True, "new_stored_bytes": 0}
    if restore_source:
        source = session.get(ProjectCommit, restore_source)
        if source is None or source.project_id != analysis.project_id:
            raise DomainError("VKS_NOT_FOUND", "未找到恢复来源", 404)
    commit = ProjectCommit(
        id=uid(),
        project_id=analysis.project_id,
        analysis_set_id=analysis.id,
        sequence=(head.workspace_generation if head else 0) + 1,
        parent_id=parent.id if parent else None,
        root_hash=after,
        operation_id=operation_id or uid(),
        actor_id=actor_id,
        kind=kind,
        restore_source_id=restore_source,
        new_stored_bytes=session.info.pop("vks_catalogue_added_bytes", 0),
    )
    session.add(commit)
    session.flush()
    # A path-copy update can only change the supplied logical members.
    statement = insert(CommitChange.__table__)
    graph_sources_changed = False
    for collection, updates in changes.items():
        for batch in batched(updates.items(), 500):
            previous = (
                tree.find_many(analysis.project_id, before, collection, (identity for identity, _ in batch))
                if before
                else {}
            )
            entries = [
                {
                    "commit_id": commit.id,
                    "project_id": commit.project_id,
                    "sequence": commit.sequence,
                    "collection": collection,
                    "stable_id": identity,
                    "before_ref": previous.get(identity),
                    "after_ref": ref,
                }
                for identity, ref in batch
                if previous.get(identity) != ref
            ]
            if entries:
                session.execute(statement, entries)
                graph_sources_changed |= collection in {"entities", "embeds", "references", "material_trash", "graphs"}
    session.add(RetentionRoot(kind="commit", owner_id=commit.id, root_hash=after))
    if head is None:
        session.add(
            ProjectHead(
                project_id=commit.project_id,
                head_commit_id=commit.id,
                workspace_generation=commit.sequence,
                projection_generation=commit.sequence,
            )
        )
    else:
        head.head_commit_id = commit.id
        head.workspace_generation = commit.sequence
        head.projection_generation = commit.sequence
    record(session, commit.project_id, "commit", commit.id)
    if graph_sources_changed and kind not in {"graph.scan.checkpoint", "graph.review.restore", "graph.gap_evidence"}:
        from ..graph_evolution_schedule import record_event

        record_event(session, commit.project_id, "workspace")
    return {**commit_dto(commit), "no_op": False}


def working_analysis(session, project_id):
    from ..materials import StudioWorkspace

    return session.scalar(
        select(Analysis)
        .join(StudioWorkspace, StudioWorkspace.analysis_set_id == Analysis.id)
        .where(StudioWorkspace.project_id == project_id, Analysis.project_id == project_id, Analysis.state == "draft")
        .with_for_update(of=Analysis)
    )
