"""Local import of trusted per-request metering attestations. Never authorizes a dispatch."""

from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from sqlalchemy import select

from packages.private_files import read_private_file

from .ai_gateway import ModelUsage
from .graph_review_journal import _PROVIDER_ID, usage_basis
from .models import Idempotency
from .service import DomainError, canonical, sha


def _invalid():
    return DomainError("VKS_INVALID_INPUT", "对账凭据不可信、重复冲突或无法唯一关联原请求", 422)


def _claims(service, pid, raw):
    # The verifier belongs to the instance, never to the uploaded statement.
    path = service.data_dir / "usage-verifiers" / (str(UUID(pid)) + ".pem")
    if path.parent.is_symlink():
        raise _invalid()
    fields = {"iss", "aud", "sub", "exp", "iat", "model_id", "request_id", "input_tokens", "output_tokens"}
    try:
        key = load_pem_public_key(read_private_file(path, 4096))
        if not isinstance(key, Ed25519PublicKey) or len(raw) > 16384:
            raise _invalid()
        data = jwt.decode(raw, key, algorithms=["EdDSA"], audience=pid, issuer="vks-usage-export",
                          options={"require": sorted(fields), "strict_aud": True})
        if (set(data) != fields or str(UUID(data["sub"])) != data["sub"]
                or not _PROVIDER_ID.fullmatch(data["request_id"])
                or not isinstance(data["model_id"], str) or not data["model_id"]
                or any(type(data[k]) is not int or not 0 <= data[k] < 2**53
                       for k in ("input_tokens", "output_tokens", "exp", "iat"))
                or data["iat"] >= data["exp"]):
            raise _invalid()
        return data
    except (jwt.PyJWTError, OSError, ValueError, TypeError, AttributeError, RecursionError):
        raise _invalid() from None


def import_usage(service, pid, raw, *, apply=False):
    """Separate external metering from the budget ledger and the missing business judgment."""
    from .business_graph_generation import GraphGenerator
    from .business_graphs import BusinessGraphService
    from .graph_review_maintenance import _owner
    from .graph_review_usage import attempts

    data = _claims(service, pid, raw)
    with GraphGenerator(BusinessGraphService(service))._write_session(pid) if apply else service.Session() as s:
        actor = _owner(service, s, pid)
        service.require(s, actor, pid, "project:manage")
        usage = s.get(ModelUsage, data["sub"])
        if not usage or usage.project_id != pid or usage.model_id != data["model_id"]:
            raise _invalid()
        meta = Idempotency.response_json
        query = select(Idempotency).filter_by(project_id=pid, operation="graph.gaps.attempt")
        rows = list(s.scalars(query.where(
            (meta["usage_id"].as_string() == usage.id)
            | (meta["provider_request_id"].as_string() == data["request_id"])
            | (meta["metering"]["request_id"].as_string() == data["request_id"])
        )))
        if len(rows) != 1:
            raise _invalid()
        attempt, = rows
        info = attempt.response_json
        # A local usage UUID from an older implementation was never sent upstream.
        if (attempt.actor_id != usage.actor_id or info.get("usage_id") != usage.id
                or info.get("client_request_id") != usage.id or not info.get("request_timeout_seconds")
                or info.get("provider_request_id", data["request_id"]) != data["request_id"]
                or info.get("state") != "unconfirmed" or usage_basis(info, usage) != "estimated"):
            raise _invalid()
        operation = s.scalar(select(Idempotency).filter_by(project_id=pid, operation="graph.gaps.review",
                              actor_id=usage.actor_id, key=info["operation_id"]))
        slot = s.get(Idempotency, attempt.key.partition(":")[0])
        if (not operation or not slot or slot.operation != "graph.gaps.uncertain"
                or slot.response_json.get("state") != "unconfirmed"
                or attempt.key != f"{slot.id}:{slot.response_json.get('attempt')}"
                or slot.payload_hash != sha(canonical([info["graph_key"], info["gap_id"]]))
                or any(slot.response_json.get(k) != info.get(k)
                       for k in ("operation_id", "graph_key", "gap_id", "generation", "input_digest"))
                or slot.project_id != pid or slot.actor_id != usage.actor_id
                or slot.key != attempt.payload_hash or slot.response_json.get("attempt_id") != attempt.id
                or slot.response_json.get("operation_id") != operation.key
                or not any(rec.id == attempt.id for rec, _ in attempts(s, operation, operation.response_json["bindings"]))):
            raise _invalid()
        evidence = {k: data[k] for k in ("request_id", "input_tokens", "output_tokens")}
        existing = info.get("metering")
        if existing is not None and existing != evidence:
            raise _invalid()
        if apply and existing is None:
            attempt.response_json = {**info, "metering": evidence, "metering_digest": sha(raw)}
            service.audit(s, actor, pid, "graph.review.metering", attempt.id,
                          metadata={"usage_id": usage.id, "digest": sha(raw), "model_calls": 0})
        return {"existing": existing is not None, "applied": apply and existing is None,
                "safe_to_retry": False, "result_restored": False, "budget_changed": False}
