"""Persist only immutable input digests for the unsent suffix of a review."""

import math
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.encoders import jsonable_encoder

from .graph_review_binding import scope
from .service import DomainError, canonical, sha


def pending(form, *, evidence_pending=False):
    return {"completed": False, "state": "pending", "scope": scope(form), "generation": 0,
            **({"evidence_pending": True} if evidence_pending else {})}


def preparing(s, pid, form):
    """The target set is not known yet. Only this exact head can authorize a new plan."""
    from .graph_review_dispatch import billing_cursors
    from .versioning.models import ProjectHead

    data = pending(form)
    if form.gap_ids:
        data["preparation_cursors"] = billing_cursors(s, pid, form.graph_key, form.gap_ids)
    if head := s.get(ProjectHead, pid):
        data.update(preparation_head=head.head_commit_id, intent_until=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    return data


def check_preparation(s, pid, expected):
    from .versioning.models import ProjectHead

    head = s.get(ProjectHead, pid)
    if not head or head.head_commit_id != expected:
        raise DomainError("VKS_VERSION_CONFLICT", "原核实计划尚未保存，工作区已变化，请重新读取。", 412)


def stage_plan(authoring, actor, pid, run):
    """Persist the authorized unsent set before any slot or budget reservation."""
    from sqlalchemy import select

    from .models import Idempotency

    if not run.plan:
        return
    with authoring.generator._write_session(pid) as s:
        authoring.graphs.links.service.require(s, actor, pid, "knowledge:edit")
        row = s.scalar(select(Idempotency).filter_by(
            project_id=pid, actor_id=actor.id, operation="graph.gaps.review", key=str(run.operation_id),
        ))
        run.ensure_owner(row)
        if row.response_json.get("completed"):
            raise DomainError("VKS_STATE_CONFLICT", "核实任务已结束，请查询原操作。", 409)
        row.response_json = {
            "state": "running", "updated_at": datetime.now(UTC).isoformat(), "completed": False,
            "reviews": run.public_log(), "unfinished": sorted(run.unfinished), **run.diagnostic_fields(),
        }


def plan(prepared, config, *, legacy=False):
    dependencies, record, requests, indexes, supplements, _ = prepared
    result = {}
    for key, request in requests.items():
        identity = record.get("gap_ids", {}).get(key)
        if not identity or identity in result:
            return {}
        title, menu, scenario, documents, refs, prior = dependencies[key]
        if legacy:
            prior = tuple(record.get(field, {}).get(key) for field in (
                "gap_ids", "gap_judgments", "auto_resolved_gaps", "gap_proof_sets",
                "gap_reviews", "gap_statuses", "gap_invalidations", "review_history",
            ))
        inputs = [key, title, menu, scenario, sorted(documents), refs, prior, request,
                  asdict(indexes[key]), supplements.get(key), config]
        if not legacy:
            inputs.extend(["v2", list(indexes[key].inputs.items())])
        result[identity] = sha(canonical(jsonable_encoder(inputs)))
    return result


def pause(run, identity, error, *, include_current=True):
    if not run.operation_id or identity not in run.plan or not error.retryable:
        return
    if error.details.get("failure_class") not in {
        "circuit_open", "connection_error", "connect_timeout", "tls_handshake", "dns_temporary",
    }:
        return
    remaining = {k: v for k, v in run.plan.items() if (include_current and k == identity) or k not in run.receipts}
    if not remaining or any(row.outcome == "unconfirmed" for row in run.receipts.values()):
        return
    delay = error.details.get("retry_after_seconds", 5)
    run.paused = {
        "version": 2, "token": str(uuid4()), "remaining": remaining,
        "after": (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(),
        "failure_class": error.details["failure_class"],
        "connection_attempts": error.details.get("connection_attempts", 0),
    }


def lease(plan, version=2):
    return {"version": version, "token": str(uuid4()), "remaining": dict(plan),
            "after": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}


def resumable(data):
    if data.get("paused"):
        return data["paused"]
    checkpoint = data.get("lease")
    if (not checkpoint or data.get("state") != "running" or data.get("completed")
            or datetime.fromisoformat(checkpoint["after"]) > datetime.now(UTC)):
        return None
    # A committed reservation is never evidence of non-delivery. A crash
    # before the first reservation or between commits can safely yield its
    # still-unsent suffix; never derive that suffix from the present graph.
    reviews = data.get("reviews", {})
    if any(row["outcome"] == "unconfirmed" for row in reviews.values()):
        return None
    pending_ids = {k: v for k, v in checkpoint["remaining"].items()
                   if k not in reviews or (reviews[k]["outcome"] == "not_sent" and not reviews[k]["model_calls"])}
    return {**checkpoint, "remaining": pending_ids} if pending_ids else None


def recovery_status(data):
    pause = resumable(data)
    if not pause:
        return {}
    seconds = (datetime.fromisoformat(pause["after"]) - datetime.now(UTC)).total_seconds()
    return {
        "recovery_state": "waiting_connection" if data.get("paused") else "interrupted",
        "resume_token": pause["token"],
        "retry_after_seconds": max(0, math.ceil(seconds)), "failure_class": pause.get("failure_class", "interrupted"),
        "connection_attempts": pause.get("connection_attempts", 0), "safe_to_retry": False,
    }


def claim(row, token):
    # Under the original idempotency lock. A duplicate or stale token must
    # never claim a later outage or start a fresh operation.
    data = row.response_json if row else {}
    paused = resumable(data)
    if not paused or paused["token"] != str(token):
        raise DomainError("VKS_STATE_CONFLICT", "断点已使用或不存在，请查询原操作。", 409)
    status = recovery_status(data)
    if status["retry_after_seconds"]:
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "连接冷却中，请稍后续跑。", 503, status)
    remaining = paused["remaining"]
    reviews = data["reviews"]
    if not remaining or any(
        entry["outcome"] == "unconfirmed" or
        (key in remaining and (entry["model_calls"] or entry["outcome"] != "not_sent"))
        for key, entry in reviews.items()
    ):
        raise DomainError("VKS_STATE_CONFLICT", "无法确认发送状态，禁止自动重发。", 409)
    # Claim consumes only the token. Keep previous diagnostics visible even
    # if the process stops before the next dispatch reservation.
    row.response_json = {
        "state": "running", "updated_at": datetime.now(UTC).isoformat(), "reviews": reviews,
        "unfinished": sorted(set(data.get("unfinished", [])) - remaining.keys()),
        "lease": lease(remaining, paused.get("version", 1)), "generation": data.get("generation", 0) + 1,
        **{field: data[field] for field in ("gap_blockers", "citation_diagnostics", "scope", "bindings", "restored")
           if field in data},
    }
    return remaining


def pending_intent(data):
    """Only a versioned, unplanned intent is claimable before its first lease."""
    if (not (data.get("evidence_binding") or data.get("preparation_head"))
            or data.get("reviews") or data.get("completed") or data.get("lease")):
        return False
    if data.get("evidence_pending"):
        return True
    return bool(data.get("intent_until") and datetime.fromisoformat(data["intent_until"]) <= datetime.now(UTC))


def claim_intent(row):
    # The exact original payload is checked by the idempotency lock. Until
    # the first dispatch checkpoint retain the binding across worker death.
    data = row.response_json
    row.response_json = {
        "state": "running", "scope": data["scope"],
        **{k: data[k] for k in ("preparation_head", "preparation_cursors", "evidence_binding") if k in data},
        "generation": data.get("generation", 0) + 1, "updated_at": datetime.now(UTC).isoformat(),
        "intent_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }


def prepare_visible(prepare, graphs, s, actor, pid, form, config, view, items):
    """Split an explicit batch only on deterministic, question-local preflight errors."""
    local = {"VKS_EVIDENCE_STALE", "VKS_INVALID_EVIDENCE", "VKS_STATE_CONFLICT"}
    try:
        return prepare(graphs, s, actor, pid, form, config, view=view)
    except DomainError as error:
        if error.code not in local or len(form.gap_ids) < 2 or set(form.gap_ids) - items.keys():
            raise
        result = None
        skipped = {}
        for identity in dict.fromkeys(form.gap_ids):
            single = form.model_copy(update={"gap_ids": [identity]})
            try:
                item = prepare(graphs, s, actor, pid, single, config, view=view)
            except DomainError as exc:
                if exc.code not in local:
                    raise
                skipped[items[identity].key] = "本题依据无法核实，已跳过。"
                continue
            if result is None:
                result = item
                continue
            if item[1] != result[1] or item[2].keys() & result[2].keys():
                raise DomainError("VKS_VERSION_CONFLICT", "核实范围已变化，请重新读取。", 412)
            for index in (0, 2, 3, 4, 5):
                result[index].update(item[index])
        if result is None:
            raise
        result[5].update(skipped)
        return result
