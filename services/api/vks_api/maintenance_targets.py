"""Coordinate writers in the local Studio process without sharing private results."""

from threading import RLock
from weakref import WeakValueDictionary

from .service import canonical, sha

_guard = RLock()
_targets = WeakValueDictionary()


def target_lock(service, pid, aid, *identity):
    # Never wait inside a database transaction. Each entrant must authorize and
    # reload the durable target after acquiring this lock, including on failure.
    key = (id(service), pid, str(aid), sha(canonical(identity)))
    with _guard:
        lock = _targets.get(key)
        if lock is None:
            lock = RLock()
            _targets[key] = lock
        return lock


def control_lock(service, pid, aid, package, target):
    # Navigation steps are hints and do not identify a different binding.
    identity = {"state": "", **target}
    identity.pop("open_steps", None)
    return target_lock(service, pid, aid, "control", str(package), identity)
