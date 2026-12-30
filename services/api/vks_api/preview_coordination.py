"""Local scheduling hints. Database fences remain authoritative across processes."""

from contextlib import contextmanager
from threading import RLock
from time import monotonic

from sqlalchemy import select

from .corpus_validation import aggregate
from .input_versions import cached_projection
from .models import Entity, Selection
from .service import sha

_lock = RLock()
_active = {}


def draft_stamp(s, aid):
    """Only independent action/point revisions may move during preview.

    Never key the point digest on the source epoch: point writes deliberately
    don't invalidate that epoch. The caller separately verifies the exact
    target binding, model inputs, provenance and actor in its transaction.
    """
    query = (
        select(Entity.id, Entity.type, Selection.entity_revision_id)
        .join(Selection, Selection.entity_id == Entity.id)
        .where(Selection.analysis_set_id == aid)
        .order_by(Entity.id)
    )
    points = Entity.type.in_(("business_point", "action"))

    def digest(condition):
        return sha(aggregate(s, query.where(condition)))

    return {
        "sources": cached_projection(s.bind, s, ("preview_sources", aid), lambda: digest(~points)),
        "points": digest(points),
    }


def independent_change(s, aid, prior):
    if not prior:
        return False
    current = draft_stamp(s, aid)
    return prior["sources"] == current["sources"] and prior["points"] != current["points"]


@contextmanager
def foreground(service, pid, aid, targets, jid=None):
    token = object()
    with _lock:
        _active[token] = (service, pid, aid, jid, set(targets), {})
    try:
        yield
    finally:
        with _lock:
            _active.pop(token, None)


def prioritized(service, pid, aid):
    with _lock:
        return {key for owner, project, draft, _, keys, _ in _active.values()
                if owner is service and project == pid and draft == aid for key in keys}


def phase(service, form, name):
    if not form.batch_id:
        return
    with _lock:
        for owner, _, _, jid, _, phases in _active.values():
            if owner is service and jid == form.batch_id:
                if name:
                    phases[form.item_id] = (name, monotonic())
                else:
                    phases.pop(form.item_id, None)


def progress(service, jid, visible):
    with _lock:
        return {key: {"phase": name, "seconds": int(monotonic() - started)}
                for owner, _, _, job, _, phases in _active.values() if owner is service and jid == job
                for key, (name, started) in phases.items() if key in visible}
