"""Inspect dispatch and accounting separately. Recovery never enters the model gateway."""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select

from .ai_gateway import ModelUsage
from .graph_review_dispatch import advance_billing, billing_cursors, delivery_signature
from .graph_review_journal import receipt_status, usage_basis
from .models import Idempotency
from .service import DomainError, canonical, sha


def _blocked():
    return DomainError("VKS_STATE_CONFLICT", "未找到可安全恢复的最终回执。请核对原操作和用量，禁止重发。", 409)


def attempts(s, row, bindings):
    """Do not join on a user-supplied usage ID or infer identity from call time."""
    data = Idempotency.response_json
    records = s.execute(select(Idempotency, ModelUsage).join(
        ModelUsage, ModelUsage.id == data["usage_id"].as_string(),
    ).where(
        Idempotency.project_id == row.project_id, Idempotency.actor_id == row.actor_id,
        Idempotency.operation == "graph.gaps.attempt", data["operation_id"].as_string() == row.key,
        ModelUsage.project_id == row.project_id, ModelUsage.actor_id == row.actor_id,
    ).order_by(Idempotency.created_at, Idempotency.key))
    saved = row.response_json
    for attempt, usage in records:
        meta = attempt.response_json
        identity = meta.get("gap_id")
        binding = bindings.get(identity)
        gen = meta.get("generation")
        if (binding and binding.get("input_digest") and binding["input_digest"] == meta.get("input_digest")
                and identity in saved.get("reviews", {}) and meta.get("graph_key") == saved["scope"]["graph_key"]
                and type(gen) is int and type(saved.get("generation")) is int and 0 <= gen <= saved["generation"]):
            yield attempt, usage


def usage_detail(attempt, usage, *, manage):
    meta = attempt.response_json

    basis = usage_basis(meta, usage)
    result = {"attempt_id": attempt.id, "phase": meta["phase"], "gap_id": meta["gap_id"], "generation": meta["generation"],
                  "attempt_state": meta["state"], "usage_state": usage.state, "usage_basis": basis,
                  "response_state": meta.get("response_state", "legacy"), "created_at": attempt.created_at}
    result.update(receipt_status(meta, manage=manage))
    if manage:
        result.update(usage_id=usage.id, model_id=usage.model_id)
        for field in ("client_request_id", "provider_request_id", "provider_response_id", "request_timeout_seconds"):
            if field in meta:
                result[field] = meta[field]
        if basis == "actual":
            result.update(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens)
        elif basis == "estimated":
            result.update(budget_tokens=usage.input_tokens + usage.output_tokens)
    return result


def _recovery_chain(s, row, identity, chain, item):
    """A later unknown attempt must never be masked by a recorded first reply."""
    saved = row.response_json
    binding = saved["bindings"][identity]
    review = saved["reviews"][identity]
    if (review["outcome"] != "unconfirmed" or len(chain) not in (1, 2)
            or review["model_calls"] != len(chain) or "billing_cursor" not in binding):
        return None
    last, usage = chain[-1]
    meta = last.response_json
    graph = saved["scope"]["graph_key"]
    signature = delivery_signature(graph, identity, binding["gap_key"], item)
    slot_key = sha(canonical([graph, identity]))
    slot = s.get(Idempotency, last.key.partition(":")[0])
    if not slot or slot.project_id != row.project_id or slot.actor_id != row.actor_id:
        return None
    if saved.get("state") == "running":
        lease = saved.get("lease", {})
        if not lease.get("after") or datetime.fromisoformat(lease["after"]) > datetime.now(UTC):
            return None
    if slot.operation == "graph.gaps.inflight":
        if slot.key != slot_key or saved.get("state") != "running":
            return None
    elif slot.operation != "graph.gaps.uncertain" or slot.key != signature:
        return None
    data = slot.response_json
    if (slot.payload_hash != slot_key or data.get("signature") != signature
            or data.get("attempt_id") != last.id or data.get("attempt") != len(chain)
            or data.get("state") != "unconfirmed" or data.get("usage_id")
            or meta["state"] != "unconfirmed" or usage.state != "succeeded"
            or meta.get("response_state") != "recorded" or meta.get("usage_basis") != "actual"):
        return None
    expected = binding["billing_cursor"]
    for i, (rec, account) in enumerate(chain, 1):
        part = rec.response_json
        if (rec.key != f"{slot.id}:{i}" or part.get("phase") != ("original" if i == 1 else "correction")
                or rec.payload_hash != signature or part.get("client_request_id") != account.id
                or any(part[k] != data.get(k) for k in ("operation_id", "input_digest", "gap_id", "graph_key", "generation"))):
            return None
        if i < len(chain):
            if (part["state"] != "rejected" or account.state not in {"succeeded", "failed"}
                    or part.get("response_state") not in {"recorded", "rejected"}):
                return None
            expected = rec.id
    if billing_cursors(s, row.project_id, graph, [identity])[identity] != expected:
        return None
    from .graph_review_dispatch import pending_slots

    other = pending_slots(s, row.project_id, graph, exclude_slot=slot.id)
    if any(k in other for k in (None, slot_key, sha(canonical([graph, binding["gap_key"]])), signature)):
        return None
    return slot


def _candidate(service, s, row, identity, chain, current, config):
    from .graph_review_journal import read_result

    binding = row.response_json["bindings"][identity]
    key = binding["gap_key"]
    if not current or key not in current[2]:
        return None
    item = current[2][key]
    # Prior generations can contain transport failures proved not sent.
    # Never discard a billable or unknown attempt based on age or order.
    final_gen = chain[-1][0].response_json["generation"]
    chain = [(a, u) for a, u in chain if not (
        a.response_json["generation"] < final_gen and a.response_json["state"] == u.state == "not_sent"
    )]
    slot = _recovery_chain(s, row, identity, chain, item)
    if slot:
        from .graph_review_resume import plan
        from .knowledge_assessments import model_fingerprint

        if (any(u.model_id != config["model_id"] for _, u in chain)
                or model_fingerprint(config) != binding.get("policy")
                or plan(current, config).get(identity) != binding["input_digest"]):
            return None
        result = read_result(service, chain[-1][0], [item])
        if result and set(result) == {key} and not result[key].get("_unresolved_denial"):
            return slot, result


def attach_usage(service, s, actor, row, status, bindings, prepared):
    if not bindings or not status.get("scope_match"):
        return
    manage = service._can(s, actor, row.project_id, "project:manage")
    details = []
    groups = {}
    for rec, account in attempts(s, row, bindings):
        identity = rec.response_json["gap_id"]
        if identity not in prepared:
            continue
        groups.setdefault(identity, []).append((rec, account))
        details.append(usage_detail(rec, account, manage=manage))
    if details:
        status["usage_attempts"] = details
    if status.get("next_action") == "reconcile_usage":
        from .graph_review_dispatch import pending_slots

        pending = pending_slots(s, row.project_id, row.response_json["scope"]["graph_key"])
        unresolved = {k for k, v in row.response_json.get("reviews", {}).items() if v["outcome"] == "unconfirmed"}
        scoped = bool(unresolved) and unresolved <= groups.keys() and None not in pending
        status.update(safe_to_retry=False, isolation="question_only" if scoped else "check_scope")
        if not groups and row.response_json.get("generation") is None:
            status["disposition"] = "legacy_missing_receipt"
    if status.get("policy_match") is not True:
        return
    from .business_graph_gap_ai import gap_model_config

    for identity, chain in groups.items():
        if chain[-1][0].response_json.get("state") != "unconfirmed":
            continue
        config = gap_model_config(service, actor, row.project_id, session=s)
        if _candidate(service, s, row, identity, chain, prepared[identity], config):
            status.setdefault("recoverable_attempt_ids", []).append(chain[-1][0].id)
            for entry in details:
                if entry["attempt_id"] == chain[-1][0].id:
                    entry["disposition"] = "recoverable"


def reconcile(authoring, actor, pid, form):
    """Explicit, no-send recovery of an exact locally journaled terminal reply."""
    from .graph_gap_review import (
        GraphReviewReceipt,
        ReviewRun,
        apply_decisions,
        gap_model_config,
        overview,
        prepare,
        review_status,
    )
    from .graph_review_binding import authorized_bindings, matches_scope
    from .graph_review_citations import ReplyRejected

    graphs = authoring.graphs
    service = graphs.links.service
    attempt_id = str(form.reconcile_attempt_id)
    with authoring.generator._write_session(pid) as s:
        service.require(s, actor, pid, "knowledge:edit")
        row = s.scalar(select(Idempotency).filter_by(project_id=pid, actor_id=actor.id,
                       operation="graph.gaps.review", key=str(form.operation_id)).with_for_update())
        if not row or not row.response_json.get("scope") or not matches_scope(row, form):
            raise _blocked()
        data = deepcopy(row.response_json)
        if attempt_id not in data.get("reconciled_attempts", []):
            view = overview(graphs, s, actor, pid, form)
            prepared = {}
            allowed = authorized_bindings(graphs, s, actor, pid, form, view, data, prepare, prepared=prepared)
            records = list(attempts(s, row, allowed))
            identity = next((r.response_json["gap_id"] for r, _ in records if r.id == attempt_id), None)
            if not identity or identity not in prepared:
                raise _blocked()
            chain = [(r, u) for r, u in records if r.response_json["gap_id"] == identity]
            last, account = chain[-1]
            single = form.model_copy(update={"gap_ids": [identity]})
            config = gap_model_config(service, actor, pid, session=s)
            current = prepare(graphs, s, actor, pid, single, config)
            if last.id != attempt_id:
                raise _blocked()
            candidate = _candidate(service, s, row, identity, chain, current, config)
            if not candidate:
                raise _blocked()
            slot, decisions = candidate
            run = ReviewRun(form.operation_id)
            run.bindings = data["bindings"]
            run.receipts[identity] = GraphReviewReceipt.model_validate(data["reviews"][identity])
            outcome = "written"
            try:
                with s.begin_nested():
                    apply_decisions(graphs, s, actor, pid, single, config, current, current, identity, run, decisions)
            except ReplyRejected as exc:
                # Delivery is known even if business coverage is insufficient.
                # Roll back the graph, keep the paid rejection and diagnostics.
                outcome = "rejected"
                run.locate(identity, exc)
                run.receipts[identity].citation_issue = exc.details["citation_issue"]
                data.setdefault("citation_diagnostics", {}).update(run.diagnostics)
            # One transaction for graph, attempt, cursor, lease, audit and operation.
            last.response_json = dict(last.response_json, state=outcome, updated_at=datetime.now(UTC).isoformat())
            advance_billing(s, pid, slot.payload_hash, last.id)
            s.delete(slot)
            run.receipts[identity].outcome = outcome
            data["reviews"][identity] = run.public_log()[identity]
            data.setdefault("reconciled_attempts", []).append(last.id)
            data.get("gap_blockers", {}).pop(identity, None)
            unfinished = set(data.get("unfinished", [])) - {identity}
            if outcome == "rejected":
                unfinished.add(identity)
            data["unfinished"] = sorted(unfinished)
            # Fence a worker that may wake after its lease expired. It cannot
            # overwrite this transaction or consume an earlier suffix token.
            if data.get("state") == "running":
                data["generation"] += 1
                for resume in ("paused", "lease"):
                    if data.get(resume):
                        data[resume]["token"] = str(uuid4())
            if not any(r["outcome"] == "unconfirmed" for r in data["reviews"].values()):
                if data.get("lease"):
                    data["lease"]["remaining"] = {
                        k: v for k, v in data["lease"]["remaining"].items()
                        if k not in data["reviews"] or (data["reviews"][k]["outcome"] == "not_sent"
                                                       and not data["reviews"][k]["model_calls"])
                    }
                if not data.get("paused") and not data.get("lease", {}).get("remaining"):
                    data.update(completed=True, state=outcome)
                    for key in ("code", "status", "diagnostics", "lease"):
                        data.pop(key, None)
            row.response_json = data
            service.audit(s, actor, pid, "graph.review.reconcile", attempt_id,
                          metadata={"outcome": outcome, "operation_id": row.key, "usage_id": account.id, "model_calls": 0})
    return review_status(authoring, actor, pid, form)
