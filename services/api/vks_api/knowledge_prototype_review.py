"""Refresh model-owned stale bindings and missing bound explanations."""

from .explanation_batches import binding_reference, readable_capabilities, saved_explanations
from .interactive_ai import ExplanationInput, InteractiveAssistant, ReassociationInput
from .materials import MaterialService, SaveMaterialVersion
from .models import Analysis, KnowledgeOriginEvent, Relation
from .reassociation_batches import pending_migration
from .service import DomainError, canonical, sha


def maintain_prototype(executor, actor, pid, aid, version, step):
    service = executor.service
    engine = InteractiveAssistant(service)

    def validate(s):
        executor._fence(s)
        service._version(s.get(Analysis, aid).selection_version, version)
        if pending_migration(s, pid, aid):
            raise DomainError("VKS_VERSION_CONFLICT", "资料正在迁移", 412)

    with executor.reader.db() as s:
        _, run, _, config = executor._fence(s)
        if run.checkpoint_json.get("model_calls", 0) >= config.limits.max_model_calls or pending_migration(s, pid, aid):
            return False
        validate(s)
        rows = [b for b in engine.links.bindings(actor, pid, aid, session=s) if not b["excluded"]]
        stale = [
            b
            for b in rows
            if b["origin"] == "model"
            and b["validity_status"] == "stale"
            and (edge := s.get(Relation, b["id"]))
            and not edge.manual_lock
        ]
        valid = [b for b in rows if b["validity_status"] == "valid" and b["sections"]]
        caps = readable_capabilities(service, s, actor, pid)
        saved = saved_explanations(service, s, pid, [binding_reference(b) for b in valid], caps) if not stale else {}
        candidates = stale or [b for b in valid if b["id"] not in saved]
        if not candidates:
            return False
        event = s.get(KnowledgeOriginEvent, run.event_id)
        tried = event.inputs_json.get("prototype_tried", [])
        candidates = [b for b in candidates if b["id"] not in tried]
        if not candidates:
            return False
        item = candidates[0]
        ref = binding_reference(item)
    key = sha(canonical(ref))
    if executor._claim_model("prototype." + key, key) is not True:
        return False
    if (len(candidates) > 1 or stale) and len(tried) < 7:
        executor._change(lambda s, j, r, a, c, state: state.update(prototype_tried=[*tried, item["id"]]))
    target = item["target"]
    options = {
        "analysis_set_id": aid,
        "package_id": item["package_id"],
        "target": target,
        "context": {"scope": "module" if target["selector"] == "body" else "control", "page_title": target["label"]},
    }
    try:
        if stale:
            form = ReassociationInput(
                **options,
                mode="documents",
                binding_id=item["id"],
                binding_version=item["binding_version"],
                point_revision_id=item["point_revision_id"],
            )
            result = engine.reassociate(actor, pid, form, validate_scope=validate)
            done = result["saved"]
            expected = result["selection_version"]
        else:
            engine.run(actor, pid, ExplanationInput(**options), validate_scope=validate, persist_bound=True)
            with executor.reader.db() as s:
                validate(s)
                done = bool(saved_explanations(service, s, pid, [ref], readable_capabilities(service, s, actor, pid)))
            expected = version
    except DomainError as error:
        if error.code in {"VKS_CANCELLED", "VKS_VERSION_CONFLICT", "VKS_FORBIDDEN", "VKS_UNAUTHENTICATED"}:
            raise
        executor._record_step(step("prototype", "waiting_input", code=error.code))
        return False
    if not done:
        executor._record_step(step("prototype", "waiting_input", code="NO_DIRECT_ANSWER"))
        return False

    def save(s, job, run, principal, policy, checkpoint):
        release = MaterialService(service).save_workspace_version(
            principal,
            pid,
            SaveMaterialVersion.model_construct(
                analysis_set_id=aid, name="自动维护 · 原型关联与讲解", expected_selection_version=expected
            ),
            "maintenance." + run.id,
            session=s,
        )
        checkpoint["evaluation_calls"] = {**checkpoint["evaluation_calls"], "prototype." + key: "completed"}
        checkpoint["release_id"] = release["id"]
        checkpoint["steps"] = [
            *checkpoint.get("steps", []),
            step("refresh_binding" if stale else "save_explanation"),
            step("save_snapshot"),
        ]

    executor._change(save)
    return True
