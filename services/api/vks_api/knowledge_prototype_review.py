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
        event = s.get(KnowledgeOriginEvent, run.event_id)
        tried = event.inputs_json.get("prototype_tried", [])
        stale = [b for b in stale if b["id"] not in tried]
        saved = saved_explanations(service, s, pid, [binding_reference(b) for b in valid], caps)
        missing = [b for b in valid if b["id"] not in saved and b["id"] not in tried]
        # A restricted reassociation must not starve accessible explanations.
        candidates = (missing + stale) if len(tried) % 2 else (stale + missing)
        if not candidates:
            return False
        item = candidates[0]
        reassociating = item["validity_status"] == "stale"
        ref = binding_reference(item)
    key = sha(canonical(ref))
    if executor._claim_model("prototype." + key, key) is not True:
        return False
    if len(candidates) > 1 and len(tried) < config.limits.max_model_calls - 1:
        executor._change(lambda s, j, r, a, c, state: state.update(prototype_tried=[*tried, item["id"]]))
    target = item["target"]
    options = {
        "analysis_set_id": aid,
        "package_id": item["package_id"],
        "target": target,
        "context": {"scope": "module" if target["selector"] == "body" else "control", "page_title": target["label"]},
    }
    try:
        if reassociating:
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
        if error.code in {"VKS_CANCELLED", "VKS_VERSION_CONFLICT", "VKS_UNAUTHENTICATED"}:
            raise
        if error.code == "VKS_FORBIDDEN":
            with executor.reader.db() as s:
                validate(s)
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
            step("refresh_binding" if reassociating else "save_explanation"),
            step("save_snapshot"),
        ]

    executor._change(save)
    return True


def carry_explanations(service, s, actor, pid, aid, pairs):
    """Rebind immutable explanations only across identical, visible section revisions."""
    from .document_embeds import may_have_embeds
    from .explanation_batches import store_bound_explanation
    from .interactive import InteractiveKnowledgeService
    from .reading import ReadingService, revision_policy

    reader = ReadingService(service)
    previous = {}
    versions = {}
    for before, after in pairs:
        if before.entity_id != after.entity_id or may_have_embeds(before) or may_have_embeds(after):
            continue
        old = {r.entity_id: r for r in reader.revision_rows(s, before.metadata_json.get("section_revision_ids", []))}
        for section in reader.revision_rows(s, after.metadata_json.get("section_revision_ids", [])):
            source = old.get(section.entity_id)
            if (
                source and source.id != section.id and source.project_id == section.project_id == pid
                and source.semantic_content_sha256 == section.semantic_content_sha256
                and source.content == section.content
            ):
                previous[section.id] = source.id
                versions[section.id] = source, section
    if not previous:
        return 0
    links = InteractiveKnowledgeService(service)
    current = {
        b["id"]: binding_reference(b) for b in links.bindings(actor, pid, aid, session=s)
        if not b["excluded"] and b["validity_status"] == "valid"
        and any(section["revision_id"] in previous for section in b["sections"])
    }
    if not current:
        return 0
    caps = readable_capabilities(service, s, actor, pid)
    existing = saved_explanations(service, s, pid, list(current.values()), caps)
    prior = [
        {**ref, "section_ids": [previous.get(key, key) for key in ref["section_ids"]]}
        for key, ref in current.items() if key not in existing
    ]
    remap = {old: new for new, old in previous.items()}
    # Only traverse provenance for sources actually used by reusable explanations.
    # Sections of one revision share a document artifact. No policy result is
    # retained beyond this transaction or shared with another actor.
    policies = {}
    allowed = {}

    def policy(row):
        if row.artifact_id not in policies:
            policies[row.artifact_id] = revision_policy(s, row)
        return policies[row.artifact_id]

    def compatible(rid):
        if rid not in versions:
            return True
        if rid not in allowed:
            source, section = versions[rid]
            allowed[rid] = (
                service._visible_revision(s, actor, pid, source)
                and service._visible_revision(s, actor, pid, section)
                and policy(source) == policy(section)
            )
        return allowed[rid]

    count = 0
    for key, (_, data) in saved_explanations(service, s, pid, prior, caps, unordered=True).items():
        if not all(compatible(rid) for rid in current[key]["section_ids"]):
            continue
        updated = {**data, "section_ids": [remap.get(rid, rid) for rid in data["section_ids"]]}
        if set(updated["section_ids"]) <= set(current[key]["section_ids"]):
            checked = {rid: policy(versions[rid][1]) for rid in current[key]["section_ids"] if rid in versions}
            count += store_bound_explanation(service, s, actor, pid, current[key], updated, checked_sections=checked)
    return count
