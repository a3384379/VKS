"""A durable work list for checking already valid, model-owned associations."""

from sqlalchemy import select

from .ai_gateway import ModelPolicy, ModelUsage, PolicyInput
from .explanation_batches import readable_capabilities
from .models import Idempotency, KnowledgeOriginEvent, Relation, Revision, uid
from .reading import chunks
from .service import DomainError, canonical, sha
from .token_budget import association_policy

OPERATION = "prototype.maintenance.enrichment.v1"


def _scope(engine, s, actor, pid, aid):
    settings = s.scalar(select(ModelPolicy.settings).where(ModelPolicy.project_id == pid)) or {}
    policy = association_policy(PolicyInput.model_validate(settings).model_dump())
    return sha(canonical([
        # A signed-in human's session ID rotates and is absent from worker
        # jobs. It is not a new input. Non-human grants retain their identity.
        OPERATION, aid, actor.human, None if actor.human else actor.credential_id,
        readable_capabilities(engine.service, s, actor, pid),
        {k: policy[k] for k in (
            "enabled", "allow_external", "connection_id", "model_id", "protocol", "endpoint",
            "allow_source", "max_input_tokens", "max_output_tokens",
        )},
    ]))


def _key(scope, item):
    # Include the parent document, not just the already cited revisions. Newly
    # added sibling chapters are candidates. Other documents, unrelated point
    # edits, lecture saves and the global selection counter are not inputs.
    return sha(canonical([
        scope, item["id"], item["point_revision_id"], item["package_id"], item["target"],
        [(r["revision_id"], r["document_revision_id"]) for r in item["sections"]],
    ]))


def select_bindings(rows, filters):
    requested = set(filters.get("binding_ids") or ())
    return [
        item for item in rows if item["origin"] == "model" and not item["excluded"]
        and item["validity_status"] == "valid" and item["sections"]
        and (not requested or item["id"] in requested)
        and (not filters.get("module_only") or item["scope"] == "module")
    ]


def _held(task_id, key):
    return sha(canonical(["held", task_id, key]))


def pending(engine, s, actor, pid, aid, valid, task_id=None):
    items = {item["id"]: item for item in select_bindings(valid, {})}
    if not items:
        return {}
    scope = _scope(engine, s, actor, pid, aid)
    eligible = {
        rid: _key(scope, items[rid])
        for batch in chunks(items)
        for rid in s.scalars(select(Relation.id).where(
            Relation.project_id == pid, Relation.analysis_set_id == aid, Relation.id.in_(batch),
            Relation.relation_type == "has_business_point", ~Relation.manual_lock,
            ~Relation.excluded, Relation.validity_status == "valid",
        ))
    }
    # A preflight that never sent may be rechecked in a new task. Never
    # cycle on it within this sweep, including after a worker restart.
    held = {key: _held(task_id, key) for key in eligible.values()}
    taken = {
        k for batch in chunks([*eligible.values(), *held.values()])
        for k in s.scalars(select(Idempotency.key).where(
            Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
            Idempotency.operation == OPERATION, Idempotency.key.in_(batch),
        ))
    }
    return {rid: key for rid, key in eligible.items() if key not in taken and held[key] not in taken}


def guard(engine, s, actor, pid, aid, item, key):
    if _key(_scope(engine, s, actor, pid, aid), item) != key:
        raise DomainError("VKS_VERSION_CONFLICT", "关联检查期间授权或模型配置已变化", 412)
    edge = s.get(Relation, item["id"])
    if (not edge or edge.project_id != pid or edge.analysis_set_id != aid or edge.manual_lock
            or edge.excluded or edge.validity_status != "valid" or edge.relation_type != "has_business_point"
            or edge.row_version != item["binding_version"] or edge.to_revision_id != item["point_revision_id"]):
        raise DomainError("VKS_VERSION_CONFLICT", "原关联已变化，保留当前版本", 412,
                          details={"reason_code": "target_changed"})


def reserve(service, s, actor, pid, key):
    # Written in the same transaction as the job's budget reservation. A
    # stopped worker or ambiguous response cannot cause an automatic resubmit.
    fresh = False

    def claim():
        nonlocal fresh
        fresh = True
        return {"claimed": True}

    service.idem(s, actor, pid, OPERATION, key, {"input": key}, claim)
    return fresh


def verified_unsent(s, actor, pid, form):
    if not form or not form._receipts:
        return True
    if len(form._receipts) != 1:
        return False
    receipt = form._receipts[0]
    record = s.get(ModelUsage, receipt["usage_id"])
    return (receipt["stage"] == "renewal" and record is not None and record.project_id == pid
            and record.actor_id == actor.id and record.state == "not_sent")


def release_unsent(s, actor, pid, key, *, hold_for=None):
    row = s.scalar(select(Idempotency).where(
        Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
        Idempotency.operation == OPERATION, Idempotency.key == key,
    ).with_for_update())
    if row:
        if hold_for:
            row.key = _held(hold_for, key)
            row.payload_hash = sha(canonical({"input": row.key}))
        else:
            s.delete(row)


def mark_saved(engine, s, actor, pid, aid, binding_id):
    """Cover the new immutable result in its confirmation transaction."""
    s.flush()
    rows = engine.links.bindings(actor, pid, aid, session=s, binding_id=binding_id)
    if len(rows) != 1 or rows[0]["validity_status"] != "valid" or rows[0]["excluded"] or not rows[0]["sections"]:
        raise DomainError("VKS_INVALID_EVIDENCE", "未能核对完善后的关联与引用", 422)
    reserve(engine.service, s, actor, pid, _key(_scope(engine, s, actor, pid, aid), rows[0]))


def catch_up(service, s, rule, latest, prior, version):
    """Wake a completed pre-upgrade subscription once, without rerunning other phases."""
    from .jobs import current_actor
    from .reassociation_batches import pending_migration

    pid, aid = rule.project_id, latest.analysis_set_id
    digest = sha(canonical([OPERATION, rule.id, rule.row_version, version]))
    if (s.scalar(select(KnowledgeOriginEvent.id).where(KnowledgeOriginEvent.input_sha256 == digest).limit(1))
            or pending_migration(s, pid, aid)):
        return
    try:
        actor = current_actor(service, rule.owner_id, pid, s, job=prior)
        service.require(s, actor, pid, "knowledge:edit")
    except DomainError:
        return
    candidates = s.scalars(select(Relation).join(Revision, Revision.id == Relation.to_revision_id).where(
        Relation.project_id == pid, Relation.analysis_set_id == aid, Relation.relation_type == "has_business_point",
        ~Relation.excluded, ~Relation.manual_lock, Relation.validity_status == "valid",
        Revision.project_id == pid, Revision.metadata_json["origin"].as_string() == "model",
    ))
    if not any(service._visible_relation(s, actor, pid, edge) for edge in candidates):
        return
    s.add(KnowledgeOriginEvent(
        id=uid(), actor_id=rule.owner_id, project_id=pid, analysis_set_id=aid,
        kind="watch_catchup", processed=False, input_sha256=digest,
        inputs_json={"watch": rule.id, "policy_version": rule.row_version, "selection_version": version,
                     "enrichment_catchup": latest.id, "prototype_only": True, "enrichment": {"module_only": False}},
    ))
