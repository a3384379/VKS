"""Persist only immutable input digests for the unsent suffix of a review."""

import math
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.encoders import jsonable_encoder

from .service import DomainError, canonical, sha


def plan(prepared, config):
    dependencies, record, requests, indexes, supplements, _ = prepared
    result = {}
    for key, request in requests.items():
        identity = record.get("gap_ids", {}).get(key)
        if not identity or identity in result:
            return {}
        title, menu, scenario, documents, refs, prior = dependencies[key]
        inputs = [key, title, menu, scenario, sorted(documents), refs, prior, request,
                  asdict(indexes[key]), supplements.get(key), config]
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
        "token": str(uuid4()), "remaining": remaining,
        "after": (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(),
        "failure_class": error.details["failure_class"],
        "connection_attempts": error.details.get("connection_attempts", 0),
    }


def recovery_status(data):
    pause = data.get("paused")
    if not pause:
        return {}
    seconds = (datetime.fromisoformat(pause["after"]) - datetime.now(UTC)).total_seconds()
    return {
        "recovery_state": "waiting_connection", "resume_token": pause["token"],
        "retry_after_seconds": max(0, math.ceil(seconds)), "failure_class": pause["failure_class"],
        "connection_attempts": pause["connection_attempts"], "safe_to_retry": False,
    }


def claim(row, token):
    # Under the original idempotency lock. A duplicate or stale token must
    # never claim a later outage or start a fresh operation.
    data = row.response_json if row else {}
    paused = data.get("paused")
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
        **{field: data[field] for field in ("gap_blockers", "citation_diagnostics") if field in data},
    }
    return remaining
