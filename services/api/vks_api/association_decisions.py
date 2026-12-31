"""Coordinate overlapping previews and skip previously verified abstentions."""

import threading
from contextlib import contextmanager
from copy import deepcopy
from weakref import WeakKeyDictionary

from sqlalchemy import select

from .models import Idempotency
from .service import canonical, sha

# No text, model answers or source identifiers are written into the refusal record.
OPERATION = "prototype.renewal.abstain.v1"
TERMINAL = {"SCOPE_MISMATCH", "SOURCE_CONFLICT", "MISSING_EVIDENCE"}
_guard = threading.Lock()
_active = WeakKeyDictionary()


@contextmanager
def participating(lock, form=None):
    # Register before waiting for the control lock. Only overlapping callers
    # can see a completed answer. A later explicit refresh starts a fresh group.
    with _guard:
        group = _active.setdefault(lock, [0, {}])
        group[0] += 1
    try:
        if form is not None:
            form._overlap = group[1]
        yield
    finally:
        if form is not None:
            form._overlap = None
        with _guard:
            group[0] -= 1
            if not group[0]:
                _active.pop(lock, None)


def request_identity(actor, pid, form, lineage, config, corpus, settings, body):
    return sha(canonical([
        OPERATION, actor.id, actor.project_id, sorted(actor.scopes), actor.credential_id, actor.human,
        pid, form.analysis_set_id, form.package_id, form.binding_id, form.binding_version,
        form.point_revision_id, form.base_preview_id, lineage, config, corpus, settings, body,
    ]))


def reuse(form, fingerprint):
    if form._overlap and fingerprint in form._overlap:
        return deepcopy(form._overlap[fingerprint])
    return None


def publish(form, fingerprint, response, usage_id):
    if form._overlap is not None and not getattr(form, "_corrected", False):
        form._overlap[fingerprint] = deepcopy(response), usage_id


def prior_refusal(s, actor, pid, key):
    result = s.scalar(select(Idempotency.response_json).where(
        Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
        Idempotency.operation == OPERATION, Idempotency.key == key,
    ))
    return result.get("code") if result and result.get("code") in TERMINAL else None


def remember_refusal(service, s, actor, pid, key, code):
    if code in TERMINAL:
        service.idem(s, actor, pid, OPERATION, key, {"input": key}, lambda: {"code": code})


def lecture_identity(actor, pid, key, body):
    # key includes the binding revision, effective configuration, UI
    # context and authorized corpus. A new proof or prompt must retry.
    return sha(canonical([
        "bound-lecture.v1", actor.id, actor.project_id, actor.credential_id, actor.human,
        sorted(actor.scopes), pid, key, body,
    ]))


def explicit_gap(answer):
    return (answer["section_revision_ids"] == [] and answer["confidence"] < .5
            and answer["explanation"].strip() == "依据不足"
            and any(note.strip() for note in answer["unknowns"]))
