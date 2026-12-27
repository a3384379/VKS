"""Durable billing checkpoints for a single review, under the project write lock."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from .models import Idempotency, Project
from .service import DomainError, canonical, sha


def _cursor_scope(s, pid):
    # Project-owned, non-public marker. The composite uniqueness index covers
    # the project, owner, namespace and each requested question, across callers.
    return {"project_id": pid, "operation": "graph.gaps.billing"}


def slot_cursors(s, pid, keys):
    result = dict.fromkeys(keys)
    if result:
        for row in s.scalars(select(Idempotency).filter_by(**_cursor_scope(s, pid)).where(Idempotency.key.in_(result))):
            if result[row.key] is not None:
                raise _conflict()
            result[row.key] = row.response_json["attempt_id"]
    return result


def billing_cursors(s, pid, graph_key, identities):
    """Pin the last confirmed charge even when a rejection left no graph change."""
    keys = {sha(canonical([graph_key, identity])): identity for identity in identities}
    return {keys[key]: cursor for key, cursor in slot_cursors(s, pid, keys).items()}


def advance_billing(s, pid, key, attempt_id):
    """Both review attempts and stored maintenance results invalidate older plans."""
    scope = _cursor_scope(s, pid)
    marker = s.scalar(select(Idempotency).filter_by(**scope, key=key))
    if marker is None:
        marker = Idempotency(**scope, actor_id=s.get(Project, pid).owner_id, key=key, payload_hash=key)
        s.add(marker)
    marker.response_json = {"attempt_id": attempt_id}


def pending_slots(s, pid, graph_key, *, exclude_slot=None):
    """Use the same delivery barriers for interactive, background and recovery work."""
    return pending_for_graphs(s, pid, {graph_key}, exclude_slot=exclude_slot)


def pending_for_graphs(s, pid, graphs, *, exclude_slot=None):
    """One read of each dispatch namespace for all visible graphs."""
    data = Idempotency.response_json
    slots = {}
    for operation, key, payload in s.execute(select(
        Idempotency.operation, Idempotency.key, Idempotency.payload_hash,
    ).where(Idempotency.project_id == pid,
            Idempotency.id != exclude_slot,
            Idempotency.operation.in_(("graph.gaps.inflight", "graph.gaps.uncertain")))):
        if operation == "graph.gaps.uncertain":
            # The key is an input signature, the payload is the permanent slot.
            slots[payload] = "uncertain_send"
            slots[key] = "uncertain_send"
        else:
            slots.setdefault(key, "inflight")
    # Older versions released the lease after an ambiguous timeout. Only a
    # known version conflict or zero model calls can clear that legacy signal.
    scope = data["scope"]["graph_key"].as_string()
    legacy = select(scope, data["reviews"]).where(
        Idempotency.project_id == pid, Idempotency.operation == "graph.gaps.review",
        data["generation"].as_integer().is_(None),
        data["code"].as_string().is_distinct_from("VKS_VERSION_CONFLICT"),
        scope.in_(graphs) | scope.is_(None),
    )
    for graph, reviews in s.execute(legacy):
        for identity, review in (reviews or {}).items():
            if review["model_calls"] and review["outcome"] in ("unconfirmed", "not_sent"):
                for name in (graphs if graph is None else (graph,)):
                    slots[sha(canonical([name, identity]))] = "uncertain_send"
    pending = select(data["graph_slot"].as_string()).where(
        Idempotency.project_id == pid, Idempotency.operation == "evaluation.maintenance",
        data["state"].as_string().in_(("unconfirmed", "response_unavailable")),
    )
    for slot in s.scalars(pending):
        # Pre-upgrade maintenance stored only irreversible request digests.
        # Without a subject we cannot prove that a different input is safe.
        slots[slot or None] = "uncertain_send"
    return slots


def mark_review_holds(s, pid, view):
    """Annotate authorized live questions only. Never include another caller's identifiers."""
    modules = [m for m in view.modules if getattr(m, "gaps", None)]
    if not modules:
        return
    slots = pending_for_graphs(s, pid, {m.graph_key for m in modules})
    if not slots:
        return
    for module in modules:
        for gap in module.gaps:
            reasons = {slots.get(sha(canonical([module.graph_key, key]))) for key in (gap.gap_id, gap.key) if key}
            if slots.get(None):
                gap.review_hold = "unknown_scope"
            elif "uncertain_send" in reasons:
                gap.review_hold = "uncertain_send"
            elif "inflight" in reasons:
                gap.review_hold = "inflight"


def _conflict():
    return DomainError("VKS_STATE_CONFLICT", "本题核实进行中或发送结果未确认，请先查询原操作并核对用量。", 409)


def verify_evidence_binding(authoring, s, actor, pid, form, initial, binding):
    """An unconsumed intent must never authorize evaluation of a later edit."""
    revision = binding.get("live_revision_id")
    if revision and initial[1].get("revision_id") != revision:
        raise DomainError("VKS_VERSION_CONFLICT", "补证后图谱再次变化，未调用模型。", 412)
    _, current = authoring._read(s, actor, pid, form.graph_key, binding["release_id"], writing=not revision)
    key = binding["gap_key"]
    if (current.graph_version != binding["graph_version"] or len(form.gap_ids) != 1
            or initial[1].get("gap_ids", {}).get(key) != form.gap_ids[0]):
        raise DomainError("VKS_VERSION_CONFLICT", "补证后问题或图谱已变化，请回读后再核实。", 412)


def delivery_signature(graph, identity, question, item):
    # Delivery deduplication is deliberately separate from proof validation.
    # Section ordering, wire IDs and packaging newlines cannot authorize a resend.
    chapters = {f"C{i}": sha(text.rstrip("\r\n")) for i, text in enumerate(item["excerpts"], 1)}
    claims = sorted({(chapters[ref["chapter"]], ref["quote"]) for ref in item.get("focus", ())})
    return sha(canonical([graph, identity, question, item.get("target"),
                          sorted(set(chapters.values())), claims]))


def delivered(s, pid, signatures):
    """A prior delivery can veto repeat cost, never authorize reusing its result.

    The gap key already covers the target, question and missing facts. Both
    senders use the real key even when the wire uses a synthetic label.
    Interactive attempts have always stored this signature in payload_hash.
    """
    if not signatures:
        return set()
    data = Idempotency.response_json
    review = Idempotency.operation == "graph.gaps.attempt"
    maintenance = Idempotency.operation.in_(("evaluation.maintenance", "evaluation.maintenance.result"))
    states = ("written", "recorded", "rejected", "failed")
    rows = s.execute(select(Idempotency.payload_hash, data["signature"].as_string()).where(
        Idempotency.project_id == pid, data["state"].as_string().in_(states),
        (review & Idempotency.payload_hash.in_(signatures))
        | (maintenance & data["signature"].as_string().in_(signatures)),
    ))
    return {value for row in rows for value in row if value in signatures}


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
    signature = delivery_signature(form.graph_key, identity, question, item)
    binding = run.bindings.get(identity, {})
    if (identity not in run.plan or binding.get("gap_key") != question
            or run.plan[identity] != binding.get("input_digest") or "billing_cursor" not in binding):
        raise _conflict()
    if (billing_cursors(s, pid, form.graph_key, [identity])[identity] != binding["billing_cursor"]):
        raise DomainError("VKS_STATE_CONFLICT", "本题已有更新的模型调用，请先回读原操作和用量。", 409)
    pending = pending_slots(s, pid, form.graph_key)
    if any(pending.get(k) == "uncertain_send" for k in (None, key, legacy, signature)):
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
            advance_billing(s, slot.project_id, slot.key, attempt)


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
    details["client_request_id"] = details["usage_id"]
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
        # Preserve the attempted input signature without losing the permanent
        # slot in payload_hash. Editing evidence cannot release this guard.
        slot.operation = "graph.gaps.uncertain"
        slot.key = slot.response_json["signature"]
    else:
        s.delete(slot)


def describe_hold(s, actor, pid, form, gap):
    """Explain a hold only to the original actor and never use it as retry authority."""
    from uuid import UUID

    if gap.review_hold != "uncertain_send" or not gap.gap_id:
        return
    graph = form.graph_key
    operations = set()
    payload = Idempotency.response_json
    query = select(Idempotency).where(
        Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
        ((Idempotency.operation == "graph.gaps.uncertain") & (payload["gap_id"].as_string() == gap.gap_id))
        | ((Idempotency.operation == "graph.gaps.review") & payload["generation"].as_integer().is_(None)
           & payload["reviews"][gap.gap_id]["model_calls"].as_integer().is_not(None)),
    )
    for row in s.scalars(query):
        data = row.response_json
        if row.operation == "graph.gaps.uncertain":
            if data.get("gap_id") != gap.gap_id or data.get("graph_key") != graph:
                continue
            operation = data.get("operation_id")
        else:
            if data.get("generation") is not None or data.get("code") == "VKS_VERSION_CONFLICT":
                continue
            scope = data.get("scope") or {}
            if scope.get("graph_key", graph) != graph or scope.get("analysis_set_id", str(form.analysis_set_id)) != str(form.analysis_set_id):
                continue
            review = data.get("reviews", {}).get(gap.gap_id, {})
            if not review.get("model_calls") or review.get("outcome") not in ("not_sent", "unconfirmed"):
                continue
            operation = review.get("operation_id")
            if operation != row.key:
                continue
        try:
            operations.add(UUID(str(operation)))
        except ValueError:
            continue
    if len(operations) == 1:
        gap.review_operation_id = operations.pop()
    gap.review_notice = "历史发送结果未确认，请先核对原操作和用量，禁止重发。"
