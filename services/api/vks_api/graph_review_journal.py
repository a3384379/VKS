"""Private per-phase review receipts. These are never final business decisions."""

import json
import re
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select

from packages.private_files import read_private_file, write_private_file

from .graph_review_citations import quote_positions
from .models import Idempotency
from .service import DomainError, canonical, sha

_LIMIT = 1024 * 1024
_PROVIDER_ID = re.compile(r"(?:req[_-]|resp[_-]|chatcmpl-)[A-Za-z0-9_-]{1,116}|[A-Fa-f0-9-]{16,64}")


def usage_basis(meta, usage):
    """A failed legacy dispatch can carry a full budget or a rejected reply."""
    basis = meta.get("usage_basis")
    if usage.state == "not_sent" and basis in (None, "not_sent"):
        return "not_sent"
    if usage.state == "succeeded" and basis in (None, "actual"):
        return "actual"
    if usage.state == "failed":
        if basis == "actual":
            return "actual"
        if basis in (None, "estimated") and usage.input_tokens + usage.output_tokens == usage.reservation_tokens:
            return "estimated"
    return "unknown"


def receipt_status(meta, *, manage):
    """The accounting outcome and the ability to apply a judgment are independent."""
    if meta.get("state") != "unconfirmed":
        return {}
    response = meta.get("response_state", "legacy")
    if response == "recorded":
        disposition = "receipt_requires_validation"
    elif response == "legacy" and not meta.get("client_request_id"):
        disposition = "legacy_missing_receipt"
    elif meta.get("metering"):
        disposition = "metered_without_result"
    else:
        disposition = "awaiting_provider"
    result = {"disposition": disposition}
    if manage and meta.get("metering"):
        result["provider_usage"] = meta["metering"]
    return result


def review_bases(s, pid, usages):
    indexed = {row.id: row for row in usages}
    if not indexed:
        return {}
    bases = {}
    for actor, meta in s.execute(select(Idempotency.actor_id, Idempotency.response_json).where(
        Idempotency.project_id == pid, Idempotency.operation == "graph.gaps.attempt",
        Idempotency.response_json["usage_id"].as_string().in_(indexed),
    )):
        usage = indexed[meta["usage_id"]]
        if actor == usage.actor_id:
            bases[usage.id] = usage_basis(meta, usage) if usage.id not in bases else "unknown"
    return bases


def review_timeout(input_tokens, output_limit):
    """Response socket timeout only. Never extend the connect/retry deadline."""
    return min(90, 30 + (input_tokens + 499) // 500 + (output_limit + 99) // 100)


@dataclass
class RequestTrace:
    client_request_id: str
    metadata: dict = field(default_factory=dict)

    def note(self, name, value):
        if isinstance(value, str) and _PROVIDER_ID.fullmatch(value):
            self.metadata[name] = value


def _binding(row, items):
    data = row.response_json
    return [
        1, row.project_id, row.actor_id, row.id, row.key, row.payload_hash,
        data["operation_id"], data["generation"], data["gap_id"], data["graph_key"],
        data["input_digest"], data["phase"], data["usage_id"], sha(canonical(items)),
    ]


def _path(service, row):
    return service.data_dir / "evaluation-results" / str(UUID(row.project_id)) / f"review-{UUID(row.id)}.json"


def _save(service, row, items, decision, output):
    # Persist only the parsed judgment and pointers into the original inputs,
    # never the transport response, prompt or chapter bodies.
    item, = items
    resolved = decision[item["key"]]["_resolved"]
    refs = [[chapter, start, len(quote)] for (chapter, start), (_, _, quote) in
            zip(quote_positions(item, resolved), resolved, strict=True)]
    parsed = output.model_dump(exclude={"quotes", "supports"})
    if hasattr(output, "supports"):
        parsed["supports"] = [v.model_dump(exclude={"quote"}) for v in output.supports]
    raw = canonical({"binding": _binding(row, items), "decision": parsed, "refs": refs}).encode()
    if len(raw) > _LIMIT:
        raise ValueError("超出回执大小限制")
    path = _path(service, row)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    write_private_file(path, raw, create_only=True)
    if read_private_file(path, _LIMIT) != raw:
        raise OSError("回执复读不一致")
    return sha(raw)


def read_result(service, attempt, items):
    """Recheck a single reply against freshly authorized ordered materials.

    The caller still has to verify scope, caller, policy, billing cursor, later
    attempts, evidence coverage and writeback. Never bypass a pending correction.
    """
    from .association_inference import response_for
    from .business_graph_gap_ai import _structured_judgments, check_denial

    try:
        meta = attempt.response_json
        if (attempt.operation != "graph.gaps.attempt" or meta.get("response_state") != "recorded"
                or meta.get("usage_basis") != "actual" or not meta.get("receipt_digest")):
            return None
        raw = read_private_file(_path(service, attempt), _LIMIT)
        if sha(raw) != meta["receipt_digest"]:
            return None
        saved = json.loads(raw)
        if saved["binding"] != _binding(attempt, items):
            return None
        item, = items
        output = saved["decision"]
        quotes = [item["excerpts"][idx][start:start + size] for idx, start, size in saved["refs"]]
        if "supports" in output:
            for support, quote in zip(output["supports"], quotes, strict=True):
                support["quote"] = quote
        else:
            output["quotes"] = quotes
        wire = response_for({"decisions": [output]}, "responses", (0, 0), ())
        result = _structured_judgments("responses", wire, items)
        check_denial(item, result[item["key"]])
        return result
    except (OSError, AttributeError, ValueError, TypeError, IndexError, KeyError, DomainError, RecursionError):
        return None


def settle_review(ai, usage_id, config, tokens, state, code, result, *, slot_id, correction, trace, items, output):
    """Commit accounting and receipt metadata in one transaction before any follow-up."""
    failed = False

    def journal(s, usage):
        nonlocal failed
        row = s.scalar(select(Idempotency).filter_by(
            project_id=usage.project_id, actor_id=usage.actor_id, operation="graph.gaps.attempt",
            key=f"{slot_id}:{2 if correction else 1}",
        ).with_for_update())
        # Reservation can be cancelled before the send checkpoint exists.
        if not row and state == "not_sent":
            return
        if (not row or row.response_json.get("usage_id") != usage_id
                or row.response_json.get("phase") != ("correction" if correction else "original")
                or row.response_json.get("state") != "unconfirmed"):
            raise DomainError("VKS_STATE_CONFLICT", "本次用量与发送记录不符，需核对原请求", 409)
        data = {**row.response_json, **trace.metadata}
        if state == "not_sent":
            data.update(usage_basis="not_sent", response_state="not_sent")
        else:
            data.update(usage_basis="estimated" if tokens[0] is None else "actual", response_state="unavailable")
            if isinstance(result, DomainError):
                data.update(response_state="rejected")
            elif result is not None:
                try:
                    digest = _save(ai.service, row, items, result, output)
                except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError):
                    failed = True
                else:
                    data.update(receipt_digest=digest, response_state="recorded")
        row.response_json = data

    ai.settle(usage_id, config, *tokens, state, code, on_settled=journal)
    if failed:
        raise DomainError("VKS_STATE_CONFLICT", "模型已返回，私有回执未能保存，请核对用量，不要重发", 409)
