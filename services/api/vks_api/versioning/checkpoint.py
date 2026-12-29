"""Prepare a named workspace review without occupying the SQLite writer."""

from contextlib import contextmanager
from threading import BoundedSemaphore, Event, Lock
from weakref import WeakValueDictionary

from sqlalchemy import or_, select
from sqlalchemy.exc import OperationalError

from ..business_graphs import BusinessGraphService
from ..graph_read_facts import sidecar_stamp
from ..graph_stability import pending_update
from ..models import Entity, Idempotency, Selection
from ..reading import ReadingService, chunks
from ..service import DomainError
from .commits import working_analysis
from .models import ProjectCommit, ProjectHead
from .projection import WorkspaceProjection
from .state_tree import StateTree


class _Preparation:
    def __init__(self):
        self.lock = Lock()
        self.editing = Event()


def note_document_edit(service, pid):
    """A hint to yield the speculative scan, never evidence of a commit."""
    if pool := getattr(service, "_checkpoint_locks", None):
        guard, lanes, _ = pool
        with guard:
            if lane := lanes.get(pid):
                lane.editing.set()


def check_document_pins(s, pid, aid, expected):
    """The early check avoids wasted work. The writer always repeats it."""
    for batch in chunks(expected, 400):
        pins = dict(s.execute(
            select(Entity.id, Selection.entity_revision_id)
            .join(Selection, Selection.entity_id == Entity.id)
            .where(
                Entity.project_id == pid, Entity.type == "document", Selection.analysis_set_id == aid,
                Entity.id.in_([item["document_id"] for item in batch]),
            )
        ).all())
        if any(pins.get(item["document_id"]) != item["revision_id"] for item in batch):
            raise DomainError("VKS_VERSION_CONFLICT", "待保存的文档修订已变化，请重新读取当前资料", 412)


def _prepare(service, s, actor, pid, payload, key, expected):
    from .graphs import graph_workspace, review_graph_gap_statuses
    from .service import VersionService

    VersionService(service)._authorize(s, actor, pid, "knowledge:edit")
    if s.scalar(select(Idempotency.id).where(
        Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
        or_(
            (Idempotency.operation == "snapshot.save") & (Idempotency.key == "material-snapshot." + key),
            (Idempotency.operation == "version.workspace.name") & (Idempotency.key == key),
        ),
    ).limit(1)):
        return None
    aid = payload["analysis_set_id"]
    head = s.get(ProjectHead, pid)
    if not head or expected is not None and expected != head.workspace_generation:
        return None
    analysis = working_analysis(s, pid)
    if (not analysis or analysis.id != aid or pending_update(s, pid, aid)
            or payload.get("expected_selection_version") not in (None, analysis.selection_version)):
        return None
    check_document_pins(s, pid, aid, payload.get("expected_documents", ()))
    root = s.get(ProjectCommit, head.head_commit_id).root_hash
    if not graph_workspace(StateTree.for_read(service.objects, s), pid, root):
        return None
    identity = actor, pid, aid, analysis.selection_version, head.head_commit_id, root
    review = review_graph_gap_statuses(service, s, actor, pid, aid)
    return identity, review, WorkspaceProjection.matches_parent(service, s, analysis, head)


def _version(connection):
    # SQLite data_version is meaningful only on the very same DBAPI connection.
    return connection.connection.driver_connection, connection.exec_driver_sql("PRAGMA main.data_version").scalar_one()


@contextmanager
def workspace_session(service, actor, pid, payload, key, *, session=None, expected=None, intermediate=False):
    """Only standalone public saves speculate. The writer repeats all barriers.

    Keep a single physical connection across two independent transactions. No
    read cursor, grant, ORM row or open WAL snapshot survives to BEGIN IMMEDIATE.
    Any intervening commit discards the result, even one from another process
    which did not update the workspace head.
    """
    from ..inference_pipeline import READ_SESSION, WRITE_SESSION

    if session is not None:
        yield session
        return
    engine = service.engine
    if (intermediate or not payload.get("analysis_set_id") or not service.catalogue_writes
            or engine.dialect.name != "sqlite" or engine.url.database in (None, "", ":memory:")
            or WRITE_SESSION.get() or READ_SESSION.get()):
        with service.db() as s:
            yield s
        return
    # Two simultaneous preparations for the same project would invalidate
    # each other at publication and push a full review under the writer lock.
    # Wait here, before borrowing a connection or blocking unrelated writes.
    guard, locks, slots = service.__dict__.setdefault(
        "_checkpoint_locks", (Lock(), WeakValueDictionary(), BoundedSemaphore(2)),
    )
    with guard:
        lane = locks.setdefault(pid, _Preparation())
    with lane.lock, slots:
        lane.editing.clear()
        service._check_data_volume()
        graphs = BusinessGraphService(service)
        with engine.connect() as connection:
            try:
                with ReadingService(service).db(bound=connection) as reader:
                    reader.info["vks_checkpoint_editor"] = lane.editing
                    initial = _version(connection)
                    files = sidecar_stamp(graphs, pid)
                    prepared = _prepare(service, reader, actor, pid, payload, key, expected)
            except (DomainError, OSError, OperationalError):
                # Report authoritative failures through the normal sync
                # receipt path and give a concurrent repair a chance to win.
                prepared = None
            with service.db(bound=connection) as writer:
                if prepared and initial == _version(connection):
                    try:
                        if files == sidecar_stamp(graphs, pid):
                            writer.info["vks_checkpoint_review"] = prepared
                    except OSError:
                        pass
                yield writer
