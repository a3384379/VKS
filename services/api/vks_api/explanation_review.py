"""Explicit, version-fenced evidence renewal for missing draft explanations."""

from sqlalchemy import select

from .business_graph_gap_ai import gap_model_config
from .explanation_batches import binding_reference, readable_capabilities, saved_explanations
from .knowledge_prototype_review import business_proofs
from .materials import ROOT, ActivateMaterials, MaterialService, MaterialSource, StudioWorkspace
from .models import Artifact, Entity, Relation, Revision
from .prototype_edit import version
from .prototype_evidence import (
    attach_supplements,
    available,
    eligible,
    executor_links,
    inspect_targets,
    marker,
    observation_document,
    safe_package,
    supplement_point,
)
from .reassociation_batches import MIGRATION_BLOCKED, pending_migration
from .service import DomainError


def conflict():
    raise DomainError("VKS_VERSION_CONFLICT", "草稿或关联证据已变化，请刷新后重试", 412)


def review(service, s, actor, pid, analysis, ids, expected):
    """Only append independently verified evidence. Never replace an existing citation."""
    aid = analysis.id
    version(analysis.selection_version, expected)
    workspace = s.get(StudioWorkspace, pid)
    if not workspace or workspace.analysis_set_id != aid:
        conflict()
    if pending_migration(s, pid, aid):
        raise DomainError("VKS_STATE_CONFLICT", MIGRATION_BLOCKED, 409)
    gap_model_config(service, actor, pid, session=s)
    manager = MaterialService(service)
    rows = {b["id"]: b for b in executor_links(service, s, actor, pid, aid)}
    selected = [rows.get(key) for key in dict.fromkeys(ids)]
    if any(not b or b["excluded"] or b["validity_status"] != "valid" or not b["sections"] for b in selected):
        conflict()
    packages = {b["package_id"] for b in selected}
    if len(packages) != 1:
        conflict()
    package = s.get(Artifact, packages.pop())
    saved = saved_explanations(
        service, s, pid, [binding_reference(b) for b in selected], readable_capabilities(service, s, actor, pid),
        unordered=True,
    )
    candidates = []
    if safe_package(s, pid, package):
        for item in selected:
            if item["id"] in saved or not eligible(s, item):
                continue
            ref = binding_reference(item)
            if business_proofs(s, aid, ref) != set(ref["section_ids"]):
                continue
            if supplement_point(s, analysis, item, None):
                candidates.append(item)
    existing = available(service, s, actor, pid, aid, candidates)
    reuse = [b for b in candidates if marker(b) in existing
             and supplement_point(s, analysis, b, existing[marker(b)])]
    routes = {marker(b): b for b in candidates if marker(b) not in existing}
    facts = inspect_targets(service.read_artifact(package, session=s), routes.values()) if routes else {}
    facts = {k: facts[k] for k in sorted(facts)[:16]}
    documents = {}
    if facts:
        title, files, parsed = observation_document(routes, facts)
        form = MaterialSource(analysis_set_id=aid, kind="documents", name=title)
        manager._prepare_access(s, actor, pid, analysis, form)
        staged = manager._prepare(s, actor, pid, analysis, form, parsed, files)
        if staged.get("unchanged"):
            conflict()
        root = s.get(Revision, staged["revision_id"])
        manager._activate(
            s, actor, pid, analysis,
            ActivateMaterials(analysis_set_id=aid, revision_ids=[root.id], prepared=True, auto_migrate=False),
            expected, None,
        )
        for rid in root.metadata_json[ROOT]["members"]:
            if s.get(Entity, s.get(Revision, rid).entity_id).type == "document":
                documents[files[0][0]] = rid
        if len(documents) != 1:
            conflict()
    group = reuse + [routes[k] for k in facts]
    if group:
        if attach_supplements(service, s, actor, pid, analysis, group) != len(group):
            conflict()
        if not facts:
            analysis.selection_version += 1
        service.audit(s, actor, pid, "prototype.supplement", aid)
        s.flush()
    return {"selection_version": analysis.selection_version, "documents": documents, "added": len(group)}


def prepare_proof(service, s, actor, pid, item, form):
    """Derive private citation roles only from the current authorized selection."""
    ref = binding_reference(item)
    inspected = set(s.scalars(select(Relation.to_revision_id).where(
        Relation.analysis_set_id == form.analysis_set_id,
        Relation.from_revision_id == ref["point_revision_id"],
        Relation.relation_type == "supported_by_section",
        Relation.metadata_json["origin"].as_string() == "prototype_inspection",
        ~Relation.excluded,
    )))
    if not inspected:
        return
    business = business_proofs(s, form.analysis_set_id, ref)
    proof = available(service, s, actor, pid, form.analysis_set_id, [item]).get(marker(item))
    if not proof or inspected != {proof.id} or set(ref["section_ids"]) - business != inspected:
        conflict()
    form._control_proof = proof.id
    form._business_proofs = business
    form.context.page_title = ""
    form.context.section_title = (
        "首段只核对原型位置和可见内容 [1]。空一行后根据独立原文说明适用范围和核对步骤 [2]。静态界面不证明执行结果。"
        if business else "仅根据原型核对记录 [1] 说明位置、可见内容与核对方法。不得推断业务规则或执行结果。"
    )
