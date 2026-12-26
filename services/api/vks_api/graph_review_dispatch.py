"""Durable billing checkpoints for a single review, under the project write lock."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from .models import Idempotency, Project
from .service import DomainError, canonical, sha


def _cursor_scope(s, pid):
    # Project-owned, non-public marker. The composite uniqueness index covers
    # the project, owner, namespace and each requested question, across callers.
    return {"project_id": pid, "operation": "graph.gaps.billing"}


def billing_cursors(s, pid, graph_key, identities):
    """Pin the last confirmed charge even when a rejection left no graph change."""
    keys = {sha(canonical([graph_key, identity])): identity for identity in identities}
    result = dict.fromkeys(keys.values())
    if keys:
        for row in s.scalars(select(Idempotency).filter_by(**_cursor_scope(s, pid)).where(Idempotency.key.in_(keys))):
            if result[keys[row.key]] is not None:
                raise _conflict()
            result[keys[row.key]] = row.response_json["attempt_id"]
    return result


def _advance(s, slot, attempt_id):
    scope = _cursor_scope(s, slot.project_id)
    marker = s.scalar(select(Idempotency).filter_by(**scope, key=slot.key))
    if marker is None:
        marker = Idempotency(**scope, actor_id=s.get(Project, slot.project_id).owner_id, key=slot.key, payload_hash=slot.key)
        s.add(marker)
    marker.response_json = {"attempt_id": attempt_id}


def _conflict():
    return DomainError("VKS_STATE_CONFLICT", "本题核实进行中或发送结果未确认，请先查询原操作并核对用量。", 409)


def verify_evidence_binding(authoring, s, actor, pid, form, initial, binding):
    """An unconsumed intent must never authorize evaluation of a later edit."""
    _, current = authoring._read(s, actor, pid, form.graph_key, binding["release_id"], writing=True)
    key = binding["gap_key"]
    if (current.graph_version != binding["graph_version"] or len(form.gap_ids) != 1
            or initial[1].get("gap_ids", {}).get(key) != form.gap_ids[0]):
        raise DomainError("VKS_VERSION_CONFLICT", "补证后问题或图谱已变化，请回读后再核实。", 412)


def _dispatch_key(form, identity, item):
    # Delivery deduplication is deliberately separate from proof validation.
    # Section ordering, wire IDs and packaging newlines cannot authorize a resend.
    chapters = {f"C{i}": sha(text.rstrip("\r\n")) for i, text in enumerate(item["excerpts"], 1)}
    claims = sorted({(chapters[ref["chapter"]], ref["quote"]) for ref in item["focus"]})
    return sha(canonical([form.graph_key, identity, item["key"], item["target"],
                          sorted(set(chapters.values())), claims]))


def _cancel_unstarted(s, service, config, row):
    """The slot never crossed the transactional dispatch checkpoint."""
    from .ai_gateway import AiService, ModelUsage

    usage = s.get(ModelUsage, row.response_json["usage_id"], with_for_update=True)
    if (not usage or usage.project_id != row.project_id or usage.actor_id != row.actor_id
            or usage.state not in {"reserved", "not_sent"}):
        raise _conflict()
    # No model request, hence zero actual tokens regardless of a rate change.
    AiService(service).settle(usage.id, config, 0, 0, "not_sent", "VKS_OPERATION_EXPIRED", session=s)


def claim_slot(s, actor, pid, form, question, identity, item, *, service, config, run):
    """Serialize work across actors. A new operation ID is not proof of non-delivery."""
    key = sha(canonical([form.graph_key, identity]))
    legacy = sha(canonical([form.graph_key, question]))
    # The rendered question already excludes progress, the graph version, source
    # revision envelopes, model configuration and transport operation IDs.
    signature = _dispatch_key(form, identity, item)
    binding = run.bindings.get(identity, {})
    if (identity not in run.plan or binding.get("gap_key") != question
            or run.plan[identity] != binding.get("input_digest") or "billing_cursor" not in binding):
        raise _conflict()
    if (billing_cursors(s, pid, form.graph_key, [identity])[identity] != binding["billing_cursor"]):
        raise DomainError("VKS_STATE_CONFLICT", "本题已有更新的模型调用，请先回读原操作和用量。", 409)
    held = s.scalar(select(Idempotency).filter_by(
        project_id=pid, operation="graph.gaps.uncertain", key=signature,
    ))
    if held:
        raise _conflict()
    # Older versions deleted the short lease even after a timeout. A legacy
    # checkpoint with a possible send has no reliable input fingerprint, so
    # it cannot safely be superseded by a new UUID or a different actor.
    legacy_item = Idempotency.response_json["reviews"][identity]
    unresolved = s.scalar(select(Idempotency.id).filter_by(
        project_id=pid, operation="graph.gaps.review",
    ).where(
        Idempotency.response_json["generation"].as_integer().is_(None),
        legacy_item["model_calls"].as_integer() > 0,
        legacy_item["outcome"].as_string().in_(("unconfirmed", "not_sent")),
        Idempotency.response_json["code"].as_string().is_distinct_from("VKS_VERSION_CONFLICT"),
    ).limit(1))
    if unresolved:
        raise _conflict()
    previous = list(s.scalars(select(Idempotency).filter_by(
        project_id=pid, operation="graph.gaps.inflight",
    ).where(Idempotency.key.in_([key, legacy]))))
    for row in previous:
        data = row.response_json
        if data.get("state") in ("written", "failed", "rejected", "not_sent"):
            # A local commit may have completed immediately before a crash.
            s.delete(row)
            continue
        expired = datetime.fromisoformat(row.created_at) + timedelta(hours=1) <= datetime.now(UTC)
        # Only an explicitly initiated review can take over a pre-dispatch
        # lease. Never expire an attempt or an uncertain send by wall clock.
        reclaimed = (run.expected is not None and identity in run.expected
                     and row.actor_id == actor.id and data.get("operation_id") == str(run.operation_id)
                     and data.get("generation", run.generation) < run.generation)
        if not reclaimed and not (expired and form.operation_id and form.gap_ids):
            raise _conflict()
        if data.get("attempt_id") or data.get("attempt") or (data and data.get("state") != "claimed"):
            raise _conflict()
        if data.get("usage_id"):
            _cancel_unstarted(s, service, config, row)
        s.delete(row)
    s.flush()
    slot = Idempotency(
        project_id=pid, actor_id=actor.id, operation="graph.gaps.inflight", key=key, payload_hash=key,
        response_json={"state": "claimed", "signature": signature, "gap_id": identity,
                       "input_digest": binding["input_digest"], "graph_key": form.graph_key,
                       "operation_id": str(run.operation_id), "generation": run.generation},
    )
    s.add(slot)
    s.flush()
    return slot.id


def _slot(s, slot_id):
    slot = s.get(Idempotency, slot_id, with_for_update=True)
    if not slot or slot.operation != "graph.gaps.inflight":
        raise _conflict()
    return slot


def bind_usage(s, slot_id, usage_id):
    """Bind the budget reservation in its own transaction, before preflight."""
    slot = _slot(s, slot_id)
    data = slot.response_json
    if data.get("usage_id") or data.get("state") not in ("claimed", "unconfirmed"):
        raise _conflict()
    slot.response_json = {**data, "usage_id": usage_id}


def _record(s, slot, outcome):
    if attempt := slot.response_json.get("attempt_id"):
        record = s.get(Idempotency, attempt)
        if not record or record.operation != "graph.gaps.attempt" or record.response_json["state"] != "unconfirmed":
            raise _conflict()
        record.response_json = {**record.response_json, "state": outcome, "updated_at": datetime.now(UTC).isoformat()}
        if outcome != "not_sent":
            _advance(s, slot, attempt)


def reserve_attempt(s, slot_id, operation_id, identity, *, attempt):
    """Called in the same transaction as the public operation checkpoint."""
    slot = _slot(s, slot_id)
    data = dict(slot.response_json)
    if (data["gap_id"] != identity or data.get("operation_id") != str(operation_id)
            or not data.get("input_digest") or attempt not in (1, 2) or attempt != data.get("attempt", 0) + 1
            or data["state"] != ("claimed" if attempt == 1 else "unconfirmed")):
        raise _conflict()
    # Reaching the correction preflight means the first output was received
    # and rejected. Never overwrite or replay that billable first attempt.
    if attempt == 2:
        _record(s, slot, "rejected")
    details = {
        "operation_id": str(operation_id), "gap_id": identity, "usage_id": data.pop("usage_id", None),
        "phase": "original" if attempt == 1 else "correction", "state": "unconfirmed",
        "generation": data["generation"], "input_digest": data["input_digest"], "graph_key": data["graph_key"],
    }
    row = Idempotency(
        project_id=slot.project_id, actor_id=slot.actor_id, operation="graph.gaps.attempt",
        key=f"{slot_id}:{attempt}", payload_hash=data["signature"], response_json=details,
    )
    s.add(row)
    s.flush()
    slot.response_json = {**data, "attempt_id": row.id, "attempt": attempt, "state": "unconfirmed"}


def finish_attempt(s, slot_id, outcome="written"):
    slot = _slot(s, slot_id)
    _record(s, slot, outcome)
    slot.response_json = {**slot.response_json, "state": outcome}


def release_slot(s, slot_id):
    slot = s.get(Idempotency, slot_id)
    if not slot or slot.operation != "graph.gaps.inflight":
        return
    if slot.response_json.get("state") == "unconfirmed":
        # Keep a distinct guard per actual input, even after other evidence
        # has been reviewed and the original input later reappears.
        slot.operation = "graph.gaps.uncertain"
        slot.key = slot.response_json["signature"]
    else:
        s.delete(slot)
