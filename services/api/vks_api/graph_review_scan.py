"""Administrative, read-only inventory of graph delivery barriers. No graph contents."""

import re
from collections import defaultdict
from uuid import UUID

from sqlalchemy import select

from packages.private_files import read_private_file

from .ai_gateway import ModelUsage
from .graph_review_journal import _PROVIDER_ID, receipt_status, usage_basis
from .graph_review_maintenance import _owner
from .models import Idempotency, Project
from .service import DomainError, sha


def _id(value):
    try:
        return str(UUID(str(value)))
    except ValueError:
        return None


def _charge(s, row):
    meta = row.response_json
    entry = {"usage_basis": "unknown"}
    if meta.get("phase") in ("original", "correction"):
        entry["phase"] = meta["phase"]
    usage_id = _id(meta.get("usage_id"))
    if not usage_id:
        return entry
    usage = s.get(ModelUsage, usage_id)
    if not usage or usage.project_id != row.project_id or usage.actor_id != row.actor_id:
        return entry
    basis = usage_basis(meta, usage)
    entry.update(usage_id=usage.id, usage_basis=basis)
    if row.operation == "graph.gaps.attempt":
        entry.update(receipt_status(meta, manage=True))
    if basis == "actual":
        entry.update(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens)
    elif basis == "estimated":
        entry["budget_tokens"] = usage.reservation_tokens
    if meta.get("client_request_id") == usage.id:
        entry["client_request_id"] = usage.id
    for key in ("provider_request_id", "provider_response_id"):
        value = meta.get(key)
        if isinstance(value, str) and _PROVIDER_ID.fullmatch(value):
            entry[key] = value
    return entry


def _readable(service, row, stem, expected):
    folder = service.data_dir / "evaluation-results" / str(UUID(row.project_id))
    try:
        return sha(read_private_file(folder / f"{stem}.json", 1024 * 1024)) == expected
    except (OSError, ValueError):
        return False


def _project(service, s, pid):
    actor = _owner(service, s, pid)
    service.require(s, actor, pid, "project:manage")
    query = select(Idempotency).where(Idempotency.project_id == pid)
    seen = set()
    groups = defaultdict(list)
    slots = {}
    for row in s.scalars(query.where(Idempotency.operation.in_(
            ("graph.gaps.inflight", "graph.gaps.uncertain", "graph.gaps.attempt"),
    )).order_by(Idempotency.key)):
        if row.operation == "graph.gaps.attempt":
            groups[(row.actor_id, row.key.partition(":")[0])].append(row)
        else:
            slots[(row.actor_id, row.id)] = row

    for key in sorted(groups.keys() | slots.keys()):
        slot = slots.get(key)
        chain = groups[key]
        origin = slot or chain[-1]
        operation = origin.response_json.get("operation_id")
        phase_rows = []
        reason = slot.operation.split(".")[-1] if slot else None
        for row in chain:
            meta = row.response_json
            if meta.get("operation_id") != operation:
                reason = "binding_mismatch"
                continue
            if meta.get("state") == "unconfirmed":
                reason = reason or "orphan_attempt"
            response = meta.get("response_state", "legacy")
            if response == "recorded" and not _readable(service, row, f"review-{UUID(row.id)}", meta.get("receipt_digest")):
                response = "unreadable"
                reason = reason or "receipt_unreadable"
            if response not in ("legacy", "recorded", "unreadable", "rejected", "unavailable", "not_sent"):
                response = "unknown"
            phase_rows.append(dict(_charge(s, row), attempt_id=row.id, response_state=response))
        if slot and slot.response_json.get("usage_id"):
            phase_rows.append(dict(_charge(s, slot), response_state="preflight"))
        if reason:
            seen.add((origin.actor_id, operation))
            entry = {"kind": "interactive", "issue": reason, "operation_id": _id(operation), "attempts": phase_rows}
            if reason == "uncertain" and phase_rows:
                last = phase_rows[-1]
                entry["disposition"] = ("receipt_unreadable" if last.get("response_state") == "unreadable"
                                        else last.get("disposition", "unlinked"))
            yield entry

    for row in s.scalars(query.where(Idempotency.operation == "graph.gaps.review")):
        data = row.response_json
        legacy = (data.get("generation") is None and data.get("code") != "VKS_VERSION_CONFLICT" and
                  any(r.get("model_calls") and r.get("outcome") in ("unconfirmed", "not_sent")
                      for r in data.get("reviews", {}).values()))
        unlinked = (data.get("generation") is not None and data.get("state") == "unconfirmed"
                    and data.get("code") != "VKS_VERSION_CONFLICT")
        if (legacy or unlinked) and (row.actor_id, row.key) not in seen:
            yield {"kind": "interactive", "issue": "legacy" if legacy else "unlinked",
                   "operation_id": _id(row.key), "attempts": [],
                   "disposition": "legacy_missing_receipt" if legacy else "unlinked"}

    results = {(r.actor_id, r.key): r for r in s.scalars(query.where(
        Idempotency.operation == "evaluation.maintenance.result"))}
    for row in s.scalars(query.where(Idempotency.operation == "evaluation.maintenance")):
        data = row.response_json
        state = data.get("state")
        if state in ("recorded", "rejected"):
            result = results.get((row.actor_id, row.payload_hash))
            if (result and re.fullmatch("[0-9a-f]{64}", row.payload_hash)
                    and result.response_json.get("usage_id") == data.get("usage_id")
                    and _readable(service, row, row.payload_hash, result.response_json.get("digest"))):
                continue
            state = "receipt_unreadable"
        elif state not in ("unconfirmed", "response_unavailable"):
            continue
        yield {"kind": "maintenance", "issue": state, "record_id": row.id, "attempts": [_charge(s, row)]}


def scan_usage(service, project_id=None):
    findings = []
    scanned = 0
    incomplete = False
    with service.Session() as s:
        # SQLite legacy transaction control does not begin a snapshot on SELECT.
        if not s.connection().connection.driver_connection.in_transaction:
            s.connection().exec_driver_sql("BEGIN")
        query = select(Project.id).filter_by(status="active", owner_id=service.owner_id)
        if project_id:
            query = query.where(Project.id == project_id)
        for pid in s.scalars(query.order_by(Project.id)):
            try:
                project = list(_project(service, s, pid))
            except (DomainError, TypeError, ValueError, KeyError, AttributeError):
                incomplete = True
                continue
            findings.extend(dict(entry, project_id=pid) for entry in project)
            scanned += 1
    return {"projects": scanned, "incomplete": incomplete or not scanned,
            "issues": len(findings), "findings": findings}
