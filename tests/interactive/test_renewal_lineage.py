"""Role-aware renewal on isolated, synthetic project data."""

import pytest
from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.ai_gateway import ModelPolicy, PolicyInput
from vks_api.association_rebind import context_digest
from vks_api.interactive import InteractiveBinding
from vks_api.interactive_ai import AssistanceInput, InteractiveAssistant, ReassociationInput
from vks_api.material_site import site_html
from vks_api.materials import CitationReattachment
from vks_api.models import Analysis, Artifact, Relation, Revision, uid
from vks_api.prototype_evidence import attach_supplements, inspect_targets, marker, store_proofs
from vks_api.service import DomainError

from tests.interactive import test_materials

materials = test_materials.materials
RULE = "仅值班员可以换班。"
DOC = "# 排班\n\n" + RULE + "\n\n## 值班\n\n开始后不得取消。"


@pytest.fixture
def schedule(materials, monkeypatch, request):
    _, service, actor, manager, projects = materials
    pid, aid = projects[0]
    engine = InteractiveAssistant(service)
    raw = site_html("home.html", [("home.html", '<button id="go">换班</button><button id="next">交接</button>'.encode())])
    package = test_materials.stage(service, actor, manager, pid, aid, "prototype", raw)
    doc = test_materials.stage(service, actor, manager, pid, aid, "documents", DOC)
    test_materials.activate(service, actor, manager, pid, aid, [package, doc])
    with service.db() as s:
        s.add(ModelPolicy(id=uid(), project_id=pid, settings=PolicyInput(
            enabled=True, allow_external=True, model_id="synthetic", endpoint="https://api.openai.com/v1"
        ).model_dump()))
    target = {"route": "/home.html", "frame_path": [], "selector": "#go", "label": "换班", "state": "", "open_steps": []}
    options = {"analysis_set_id": aid, "package_id": package["artifact_id"], "target": target}
    ordinary = AssistanceInput(**options, refresh=True)
    _, rows, _, key, version, _ = engine.prepare(actor, pid, ordinary)
    rid = next(row["revision_id"] for row in rows if row["name"] == "排班")
    baseline = getattr(request, "param", RULE)
    form = InteractiveBinding(**options, section_revision_ids=[rid],
                              point={"title": "换班条件", "summary": "## 排班\n\n" + baseline + " [1]"})
    generation = {"origin": "model", "model_id": "synthetic", "confidence": 0.95, "input_revision_ids": [rid],
                  "request_key": key, "context_digest": context_digest(ordinary)}
    engine.links.save(actor, pid, form, str(version), uid(), generation=generation)
    item = engine.links.bindings(actor, pid, aid)[0]
    with service.db() as s:
        analysis = s.get(Analysis, aid)
        art = s.get(Artifact, package["artifact_id"])
        key = marker(item)
        facts = inspect_targets(service.read_artifact(art, session=s), [item])
        assert key in facts
        store_proofs(manager, s, analysis, art, {key: item}, facts)
        assert attach_supplements(service, s, actor, pid, analysis, [item]) == 1
        analysis.selection_version += 1
    body, proof = engine.links.bindings(actor, pid, aid)[0]["sections"]
    assert body["revision_id"] == rid
    monkeypatch.setattr(ai_gateway, "request_model", lambda *a, **kw: pytest.fail("Unexpected model request"))
    return engine, actor, pid, aid, manager, doc, ordinary, rid, proof["revision_id"]


def guided(engine, actor, pid, aid, ordinary, **options):
    item = engine.links.bindings(actor, pid, aid)[0]
    return ReassociationInput(**ordinary.model_dump(), binding_id=item["id"], binding_version=item["binding_version"],
                              point_revision_id=item["point_revision_id"], **options)


def test_refresh_retains_supplement_separately(schedule):
    engine, actor, pid, aid, _, _, ordinary, rid, proof = schedule
    current = engine.links.bindings(actor, pid, aid)[0]
    result = engine.run(actor, pid, ordinary)
    assert result["saved"] and result["cached"]
    assert engine.links.bindings(actor, pid, aid) == [current]
    form = InteractiveBinding(analysis_set_id=aid, package_id=ordinary.package_id, target=ordinary.target,
                              binding_id=current["id"], binding_version=current["binding_version"],
                              point_revision_id=current["point_revision_id"], section_revision_ids=[rid],
                              point={"title": "轮班条件", "summary": "## 排班\n\n" + RULE + " [1]"})
    engine.links.save(actor, pid, form, str(result["selection_version"]), uid())
    after = engine.links.bindings(actor, pid, aid)[0]
    assert [x["revision_id"] for x in after["sections"]] == [rid, proof]
    with engine.service.db() as s:
        assert s.get(Revision, after["point_revision_id"]).metadata_json["citation_revision_ids"] == [rid]


@pytest.mark.parametrize("what", ["forged", "missing", "locked", "causal", "removed"])
def test_invalid_lineage_stops_before_generation(schedule, what):
    engine, actor, pid, _, _, _, ordinary, rid, proof = schedule
    with engine.service.db() as s:
        binding = s.scalar(select(Relation).where(Relation.relation_type == "has_business_point"))
        body = s.scalar(select(Relation).where(Relation.to_revision_id == rid))
        inspection = s.scalar(select(Relation).where(Relation.to_revision_id == proof))
        if what == "forged":
            inspection.evidence_ids = body.evidence_ids
        elif what == "missing":
            s.delete(body)
        elif what == "locked":
            binding.manual_lock = True
        elif what == "causal":
            binding.causal_basis = "correlated_runtime"
        elif what == "removed":
            body.excluded = True
    with pytest.raises(DomainError, match="保留") as caught:
        engine.run(actor, pid, ordinary)
    assert caught.value.details["reason_code"] in {
        "citation_mismatch", "binding_locked", "source_removed", "supplement_invalid", "source_invalid",
    }


def test_stale_rebind_preview_keeps_proof_and_sequence(schedule, monkeypatch):
    engine, actor, pid, aid, manager, doc, ordinary, rid, proof = schedule
    service = engine.service
    update = test_materials.stage(service, actor, manager, pid, aid, "documents", DOC + "请事先预约。", doc["package_id"])
    with monkeypatch.context() as patch:
        patch.setattr(CitationReattachment, "apply", lambda *a, **kw: False)
        test_materials.activate(service, actor, manager, pid, aid, [update])
    form = guided(engine, actor, pid, aid, ordinary)
    preview = engine.reassociate(actor, pid, form, preview=True)
    assert preview["cached"] and preview["can_confirm"]
    assert engine.links.bindings(actor, pid, aid)[0]["validity_status"] == "stale"
    result = engine.confirm_reassociations(actor, pid, [preview["preview_id"]])
    assert engine.confirm_reassociations(actor, pid, [preview["preview_id"]]) == result
    after = engine.links.bindings(actor, pid, aid)[0]
    assert after["validity_status"] == "valid"
    assert after["summary"] == "## 排班\n\n" + RULE + " [1]"
    first, supplement = after["sections"]
    assert first["revision_id"] != rid and supplement["revision_id"] == proof


def test_activation_rebinds_only_numbered_body(schedule):
    engine, actor, pid, aid, manager, doc, _, rid, proof = schedule
    service = engine.service
    before = engine.links.bindings(actor, pid, aid)[0]
    frozen = manager.checkpoint(actor, pid, aid, "调班前", uid())
    update = test_materials.stage(service, actor, manager, pid, aid, "documents", DOC + "请事先预约。", doc["package_id"])
    result = test_materials.activate(service, actor, manager, pid, aid, [update])
    assert result["migration"]["reattached"] == 1
    current = engine.links.bindings(actor, pid, aid)[0]
    assert current["summary"] == before["summary"]
    body, extra = current["sections"]
    assert body["revision_id"] != rid and extra["revision_id"] == proof
    with service.db() as s:
        point = s.get(Revision, current["point_revision_id"])
        assert point.metadata_json["citation_revision_ids"] == [body["revision_id"]]
    assert engine.links.bindings(actor, pid, release_id=frozen["id"])[0]["sections"] == before["sections"]


@pytest.mark.parametrize("mutation", ["revoked", "causal", "removed", "superseded", "cancelled"])
def test_rebind_confirmation_rechecks_write_fence(schedule, monkeypatch, mutation):
    engine, actor, pid, aid, manager, doc, ordinary, _, proof = schedule
    service = engine.service
    update = test_materials.stage(service, actor, manager, pid, aid, "documents", DOC + "请事先预约。", doc["package_id"])
    with monkeypatch.context() as patch:
        patch.setattr(CitationReattachment, "apply", lambda *a, **kw: False)
        test_materials.activate(service, actor, manager, pid, aid, [update])
    form = guided(engine, actor, pid, aid, ordinary)
    preview = engine.reassociate(actor, pid, form, preview=True)
    if mutation == "superseded":
        update = test_materials.stage(service, actor, manager, pid, aid, "documents",
                                     DOC.replace("仅值班员", "仅主管"), doc["package_id"])
        test_materials.activate(service, actor, manager, pid, aid, [update])
    else:
        with service.db() as s:
            edge = s.scalar(select(Relation).where(Relation.to_revision_id == proof))
            evidence = edge.evidence_ids[0]
            if mutation == "causal":
                edge.causal_basis = "correlated_runtime"
            if mutation == "removed":
                edge.excluded = True
        if mutation == "revoked":
            visible = service._visible_evidence
            monkeypatch.setattr(service, "_visible_evidence", lambda a, b, c, e: e.id != evidence and visible(a, b, c, e))

    def fence(_session):
        if mutation == "cancelled":
            raise DomainError("VKS_CANCELLED", "cancelled", 409)

    with pytest.raises(DomainError):
        engine.confirm_reassociations(actor, pid, [preview["preview_id"]], validate_scope=fence)
    with service.db() as s:
        assert s.get(Relation, form.binding_id).to_revision_id == form.point_revision_id


def test_index_must_resolve_in_the_authorized_current_document(materials):
    from vks_api.association_navigation import resolve_index

    _, service, actor, manager, projects = materials
    pid, aid = projects[0]
    engine = InteractiveAssistant(service)
    package = test_materials.stage(service, actor, manager, pid, aid, "prototype", "<title>排班</title>")
    text = "# 排班\n\n[申请](#apply)\n\n## Apply\n\n审批人必须在岗。\n\n## Loop\n\n[循环](#loop)"
    doc = test_materials.stage(service, actor, manager, pid, aid, "documents", text)
    test_materials.activate(service, actor, manager, pid, aid, [package, doc])
    form = AssistanceInput(analysis_set_id=aid, package_id=package["artifact_id"],
                           target={"selector": "body", "route": "/", "frame_path": [], "label": "排班"})
    with engine.links.reader.reading.db() as s:
        rows = engine.prepare(actor, pid, form, session=s, for_model=False)[1]
        allowed = {row["revision_id"]: row for row in rows}
        analysis = s.get(Analysis, aid)
        index, body, cycle = rows
        assert resolve_index(service, s, actor, analysis, index, allowed) == [body]
        with pytest.raises(DomainError):
            resolve_index(service, s, actor, analysis, cycle, allowed)
        del allowed[body["revision_id"]]
        with pytest.raises(DomainError):
            resolve_index(service, s, actor, analysis, index, allowed)


def test_real_proof_for_a_different_target_is_not_a_supplement(schedule):
    from vks_api.association_roles import resolve_roles
    from vks_api.prototype_edit import _evidence
    from vks_api.prototype_evidence import available

    engine, actor, pid, aid, manager, _, _, _, proof = schedule
    service = engine.service
    row = engine.links.bindings(actor, pid, aid)[0]
    other = {**row, "target": {**row["target"], "selector": "#next", "label": "交接"}}
    with service.db() as s:
        analysis = s.get(Analysis, aid)
        package = s.get(Artifact, row["package_id"])
        facts = inspect_targets(service.read_artifact(package, session=s), [other])
        key = marker(other)
        store_proofs(manager, s, analysis, package, {key: other}, facts)
        other_section = available(service, s, actor, pid, aid, [other])[key]
        edge = s.scalar(select(Relation).where(Relation.to_revision_id == proof))
        edge.to_revision_id = other_section.id
        edge.evidence_ids = [_evidence(s, analysis, other_section, package)]
        s.flush()
        binding = s.get(Relation, row["id"])
        point = s.get(Revision, row["point_revision_id"])
        action = s.get(Revision, binding.from_revision_id)
        selection = engine.links.reader.scope(s, actor, pid, aid, None)[2]
        with pytest.raises(DomainError) as error:
            resolve_roles(service, s, actor, pid, binding, point, action, selection)
        assert error.value.details["reason_code"] == "supplement_invalid"


def test_prototype_in_numbered_body_cannot_substitute_for_another_position(schedule):
    from vks_api.association_roles import resolve_roles

    engine, actor, pid, aid, _, _, ordinary, rid, proof = schedule
    row = engine.links.bindings(actor, pid, aid)[0]
    catalog = engine.links.catalog(actor, pid, aid)
    form = InteractiveBinding(
        analysis_set_id=aid, package_id=ordinary.package_id, target=ordinary.target, binding_id=row["id"],
        binding_version=row["binding_version"], point_revision_id=row["point_revision_id"],
        section_revision_ids=[proof, rid], point={"title": "换班条件", "summary": "换班按钮。 [1]\n\n" + RULE + " [2]"},
    )
    engine.links.save(actor, pid, form, str(catalog["selection_version"]), uid())
    current = engine.links.bindings(actor, pid, aid)[0]
    with engine.service.db() as s:
        binding = s.get(Relation, current["id"])
        point = s.get(Revision, current["point_revision_id"])
        action = s.get(Revision, binding.from_revision_id)
        selection = engine.links.reader.scope(s, actor, pid, aid, None)[2]
        inputs = (engine.service, s, actor, pid, binding, point, action, selection)
        roles = resolve_roles(*inputs, projected=current["sections"], automatic=False)
        assert roles.direct == (proof, rid) and not roles.supplements
        for order in ([rid, proof], [rid, rid], [proof], [proof, rid, proof]):
            with pytest.raises(DomainError) as error:
                resolve_roles(*inputs, projected=[{"revision_id": r} for r in order], automatic=False)
            assert error.value.details["reason_code"] == "citation_mismatch"


@pytest.mark.parametrize("mode", ["batch", "maintenance", "automatic"])
def test_local_renewal_entry_points_do_not_reserve_model_usage(schedule, monkeypatch, mode):
    from vks_api.ai_gateway import ModelUsage
    from vks_api.jobs import execute_job
    from vks_api.reassociation_batches import BatchConfirmInput, BatchPreviewInput, ReassociationBatchService

    engine, actor, pid, aid, manager, doc, ordinary, _, proof = schedule
    service = engine.service
    update = test_materials.stage(service, actor, manager, pid, aid, "documents", DOC + "请事先预约。", doc["package_id"])
    with monkeypatch.context() as patch:
        patch.setattr(CitationReattachment, "apply", lambda *a, **kw: False)
        migration = test_materials.activate(service, actor, manager, pid, aid, [update])
    execute_job(service, migration["job_id"])
    form = guided(engine, actor, pid, aid, ordinary)
    if mode == "batch":
        batch = ReassociationBatchService(service)
        job = batch.enqueue(actor, pid, BatchPreviewInput(analysis_set_id=aid, items=[form]))
        execute_job(service, job["job_id"])
        result = batch.listing(actor, pid, job["job_id"])
        assert result["state"] == "succeeded" and result["items"][0]["can_confirm"]
        batch.confirm(actor, pid, BatchConfirmInput(job_id=job["job_id"], preview_ids=[result["items"][0]["preview_id"]]))
    elif mode == "maintenance":
        form._maintenance = True
        form._verified_entry = proof
        form.additional_section_revision_ids = [proof]
        form.instruction = "核实原型入口。"
        preview = engine.reassociate(actor, pid, form, preview=True)
        assert preview["_verified_supplements"] == (proof,)
        engine.confirm_reassociations(actor, pid, [preview["preview_id"]])
    else:
        assert engine.run(actor, pid, ordinary)["saved"]
    after = engine.links.bindings(actor, pid, aid)[0]
    assert after["validity_status"] == "valid" and after["sections"][-1]["revision_id"] == proof
    with service.db() as s:
        assert s.scalar(select(ModelUsage.id).where(ModelUsage.project_id == pid)) is None


def test_legacy_inspection_document_is_filtered_per_authorized_target(materials, monkeypatch):
    from vks_api.prototype_edit import _select
    from vks_api.prototype_evidence import chapter

    _, service, actor, manager, projects = materials
    pid, aid = projects[0]
    engine = InteractiveAssistant(service)
    html = '<button id="go">换班</button><button id="next">交接</button>'
    raw = site_html("home.html", [("home.html", html.encode())])
    package = test_materials.stage(service, actor, manager, pid, aid, "prototype", raw)
    doc = test_materials.stage(service, actor, manager, pid, aid, "documents", DOC)
    test_materials.activate(service, actor, manager, pid, aid, [package, doc])
    forms = [ReassociationInput(
        analysis_set_id=aid, package_id=package["artifact_id"],
        target={"selector": selector, "label": label, "frame_path": [], "route": "/home.html"},
    ) for selector, label in (("#go", "换班"), ("#next", "交接"), ("#unknown", "不存在"))]
    with service.db() as s:
        s.add(ModelPolicy(id=uid(), project_id=pid, settings=PolicyInput(
            enabled=True, allow_external=True, model_id="synthetic", endpoint="https://api.openai.com/v1"
        ).model_dump()))
        analysis = s.get(Analysis, aid)
        art = s.get(Artifact, package["artifact_id"])
        items = [f.model_dump() for f in forms[:2]]
        facts = inspect_targets(service.read_artifact(art, session=s), items)
        key = "material." + uid()
        ids = []
        for item in items:
            content = chapter(item, *facts[marker(item)])
            title = content.splitlines()[0].removeprefix("## ")
            section = manager._revision(s, pid, "section", key + "." + marker(item), art, title, content,
                                        {"document_key": key, "heading_path": [title]})
            ids.append(section.id)
            _select(s, analysis, section)
        document = manager._revision(s, pid, "prototype_proof", key, art, "历史核对批次", "",
                                     {"legacy_inspection": True, "section_revision_ids": ids, "section_count": len(ids)})
        _select(s, analysis, document)
        analysis.selection_version += 1

    def authorized(form):
        rows = engine.prepare(actor, pid, form)[1]
        assert {r["name"] for r in rows if r["revision_id"] not in ids} == {"排班", "值班"}
        return [r["revision_id"] for r in rows if r["revision_id"] in ids]

    for i in (0, 1, 2, 1, 0):
        assert authorized(forms[i]) == ids[i:i + 1]
    visible = service._visible_revision
    can = service._can
    monkeypatch.setattr(service, "_can", lambda *x, **kw: x[-1] != "source:read" and can(*x, **kw))
    monkeypatch.setattr(service, "_visible_revision", lambda s, a, p, r: r.id != ids[0] and visible(s, a, p, r))
    assert not authorized(forms[0])
    assert authorized(forms[1]) == [ids[1]]


@pytest.fixture
def draft(schedule, monkeypatch):
    import json

    from tests.interactive.test_assistant import response

    engine, actor, pid, aid, _, _, ordinary, rid, _ = schedule
    current = engine.links.bindings(actor, pid, aid)[0]
    manual = InteractiveBinding(
        analysis_set_id=aid, package_id=ordinary.package_id, target=ordinary.target, binding_id=current["id"],
        binding_version=current["binding_version"], point_revision_id=current["point_revision_id"],
        section_revision_ids=[rid], point={"title": "私有标题", "summary": "特殊内部规则。 [1]"},
    )
    engine.links.save(actor, pid, manual, str(engine.links.catalog(actor, pid, aid)["selection_version"]), uid())
    form = guided(engine, actor, pid, aid, ordinary, instruction="补充依据")
    with engine.service.db() as s:
        point_artifact_id = s.get(Revision, form.point_revision_id).artifact_id
    calls = []

    def request(config, body):
        calls.append(json.loads(body["input"][1]["content"]))
        return response(rid, explanation=RULE + " [1]")

    monkeypatch.setattr(ai_gateway, "request_model", request)
    return engine, actor, pid, form, point_artifact_id, calls


def restrict_draft(engine, artifact_id, policy):
    with engine.service.db() as s:
        art = s.get(Artifact, artifact_id)
        if policy == "confidential":
            art.sensitivity = policy
        else:
            art.metadata_json = {**art.metadata_json, policy: policy == "requires_trace_read"}


@pytest.mark.parametrize("policy", ["allow_external", "allow_platform_llm", "confidential", "requires_trace_read"])
def test_readable_point_may_require_rebuilding_without_the_draft(draft, policy, monkeypatch):
    from vks_api import interactive_ai

    engine, actor, pid, form, point, calls = draft
    restrict_draft(engine, point, policy)
    form.instruction = "保留原有公式"
    monkeypatch.setattr(interactive_ai, "formula_evidence", lambda *_: pytest.fail("Draft influenced retrieval"))
    result = engine.reassociate(actor, pid, form, preview=True)
    assert "特殊内部规则" in result["baseline"]["explanation"]
    assert len(calls) == 1 and calls[0]["existing_binding"] is None
    assert "私有标题" not in str(calls) and "特殊内部规则" not in str(calls)
    assert calls[0]["chapters"] and not result["can_confirm"]


@pytest.mark.parametrize("policy", ["allow_external", "allow_platform_llm", "confidential", "requires_trace_read"])
def test_previous_preview_denied_before_retrieval_and_reservation(draft, policy, monkeypatch):
    engine, actor, pid, form, _, calls = draft
    first = engine.reassociate(actor, pid, form, preview=True)
    form.base_preview_id = first["preview_id"]
    restrict_draft(engine, form.base_preview_id, policy)
    assert engine.view_preview(actor, pid, form.base_preview_id)["preview_id"] == form.base_preview_id
    monkeypatch.setattr(engine.rag, "hybrid", lambda *a, **kw: pytest.fail("Unexpected retrieval"))
    monkeypatch.setattr(engine.ai, "reserve", lambda *a, **kw: pytest.fail("Unexpected reservation"))
    with pytest.raises(DomainError) as caught:
        engine.reassociate(actor, pid, form, preview=True)
    assert caught.value.code == "VKS_FORBIDDEN" and len(calls) == 1


@pytest.mark.parametrize("artifact", ["point", "prior"])
@pytest.mark.parametrize("when", ["preflight", "response", "confirmation"])
def test_draft_permission_rechecked_at_each_fence(draft, monkeypatch, artifact, when):
    engine, actor, pid, form, point, calls = draft
    first = engine.reassociate(actor, pid, form, preview=True)
    form.base_preview_id = first["preview_id"]
    assert calls[0]["existing_binding"]["title"] == "私有标题"
    denied = point if artifact == "point" else form.base_preview_id

    def change(method):
        def wrapped(*args, **kwargs):
            result = method(*args, **kwargs)
            restrict_draft(engine, denied, "allow_external")
            return result
        return wrapped

    if when == "preflight":
        monkeypatch.setattr(engine.ai, "reserve", change(engine.ai.reserve))
    if when == "response":
        monkeypatch.setattr(ai_gateway, "request_model", change(ai_gateway.request_model))
    with pytest.raises(DomainError) as caught:
        candidate = engine.reassociate(actor, pid, form, preview=True)
        assert when == "confirmation" and candidate["can_confirm"]
        restrict_draft(engine, denied, "allow_external")
        engine.confirm_reassociations(actor, pid, [candidate["preview_id"]])
    assert caught.value.code == "VKS_FORBIDDEN" and len(calls) == (1 if when == "preflight" else 2)
    with engine.service.db() as s:
        assert s.get(Relation, form.binding_id).to_revision_id == form.point_revision_id


@pytest.mark.parametrize("policy", ["allow_external", "allow_platform_llm", "confidential", "requires_trace_read"])
def test_rebuilt_draft_confirms_without_weakening_previous_point_policy(draft, policy):
    from vks_api.reading import permits_project_model

    engine, actor, pid, form, point, calls = draft
    restrict_draft(engine, point, policy)
    result = engine.reassociate(actor, pid, form, preview=True)
    assert result["can_confirm"] and calls[0]["existing_binding"] is None
    engine.confirm_reassociations(actor, pid, [result["preview_id"]])
    with engine.service.db() as s:
        link = s.get(Relation, form.binding_id)
        saved = s.get(Revision, link.to_revision_id)
        assert saved.id != form.point_revision_id and saved.content == RULE + " [1]"
        assert not permits_project_model(s, pid, s.get(Artifact, saved.artifact_id), allow_source=True)


def test_local_copy_keeps_point_restrictions_on_later_regeneration(schedule, monkeypatch):
    engine, actor, pid, aid, manager, doc, ordinary, _, _ = schedule
    service = engine.service
    update = test_materials.stage(service, actor, manager, pid, aid, "documents", DOC + "请事先预约。", doc["package_id"])
    with monkeypatch.context() as patch:
        patch.setattr(CitationReattachment, "apply", lambda *a, **kw: False)
        test_materials.activate(service, actor, manager, pid, aid, [update])
    form = guided(engine, actor, pid, aid, ordinary)
    with service.db() as s:
        point = s.get(Revision, form.point_revision_id).artifact_id
    restrict_draft(engine, point, "allow_external")
    preview = engine.reassociate(actor, pid, form, preview=True)
    assert preview["cached"] and preview["can_confirm"]
    form.base_preview_id = preview["preview_id"]
    with pytest.raises(DomainError) as error:
        engine.reassociate(actor, pid, form, preview=True)
    assert error.value.code == "VKS_FORBIDDEN"
    assert engine.confirm_reassociations(actor, pid, [preview["preview_id"]])["saved"]


def test_inherited_draft_restriction_applies_to_an_earlier_preview(draft, monkeypatch):
    engine, actor, pid, form, _, calls = draft
    with engine.service.db() as s:
        policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
        policy.settings = {**policy.settings, "allow_source": True}
    first = engine.reassociate(actor, pid, form, preview=True)
    form.base_preview_id = first["preview_id"]
    second = engine.reassociate(actor, pid, form, preview=True)
    form.base_preview_id = second["preview_id"]
    with engine.service.db() as s:
        prior = s.get(Artifact, first["preview_id"])
        prior.metadata_json = {**prior.metadata_json, "requires_source_read": True}
    can = engine.service._can
    monkeypatch.setattr(engine.service, "_can", lambda *args, **kw: args[-1] != "source:read" and can(*args, **kw))
    with pytest.raises(DomainError) as caught:
        engine.reassociate(actor, pid, form, preview=True)
    assert caught.value.code == "VKS_FORBIDDEN" and len(calls) == 2


@pytest.mark.parametrize("schedule,case", [
    ("每次换班不得超过三天。", "unverified"),
    ("每次换班不得超过三天。", "revoked"),
    ("每次换班不得超过三天。", "error"),
    ("每次换班不得超过三天。", "expanded"),
    (RULE, "verified"),
], indirect=["schedule"])
def test_automatic_refresh_only_shortcuts_proven_refusal(schedule, case, monkeypatch):
    from vks_api import corpus_cache

    engine, actor, pid, aid, _, _, ordinary, rid, _ = schedule
    if case == "revoked":
        with engine.service.db() as s:
            artifact = s.get(Revision, rid).artifact_id
        restrict_draft(engine, artifact, "allow_external")
    if case in {"error", "expanded"}:
        from dataclasses import replace

        from vks_api import association_lineage

        resolve = association_lineage.resolve_lineage

        def partial(*args, **kwargs):
            if not loads and case == "error":
                raise ValueError("Partial projection unavailable")
            plan = resolve(*args, **kwargs)
            if not loads:
                return replace(plan, context=[*plan.context, dict(plan.context[0], changed=True)])
            return plan

        monkeypatch.setattr(association_lineage, "resolve_lineage", partial)
    before = engine.links.bindings(actor, pid, aid)
    loads = []
    original = corpus_cache.corpus_rows

    def track(*args, **kwargs):
        loads.append(kwargs["proof_key"])
        return original(*args, **kwargs)

    monkeypatch.setattr(corpus_cache, "corpus_rows", track)
    monkeypatch.setattr(engine.ai, "reserve", lambda *a, **kw: pytest.fail("Unexpected reservation"))
    if case == "verified":
        result = engine.run(actor, pid, ordinary)
        assert result["cached"] and result["saved"]
    else:
        with pytest.raises(DomainError) as caught:
            engine.run(actor, pid, ordinary)
        assert caught.value.details["reason_code"] == (
            "source_unavailable" if case == "revoked" else "unverified_rule"
        )
    assert bool(loads) == (case != "unverified")
    assert engine.links.bindings(actor, pid, aid) == before


def test_prototype_proof_does_not_enter_document_search_or_evidence(schedule):
    from vks_api.knowledge_evidence import EvidenceCollect, collect_evidence

    engine, actor, pid, aid, _, _, _, rid, proof = schedule
    service = engine.service
    request = EvidenceCollect(analysis_set_id=aid, question="换班")
    for _ in range(2):  # Cold and reused keyword indexes.
        hits = service.search(actor, pid, {"analysis_set_id": aid, "query": "换班", "retrieval_mode": "keyword",
                                           "kinds": ["document", "section"], "limit": 20})
        ids = {h["entity"]["entity_revision_id"] for h in hits}
        assert rid in ids and proof not in ids
        pack = collect_evidence(service, actor, pid, request.model_dump(mode="json", exclude_none=True))
        assert rid in {item["source"].get("section_revision_id") for item in pack["items"]}
        assert all(item["source"].get("section_revision_id") != proof for item in pack["items"])
    item, = engine.links.bindings(actor, pid, aid)
    assert [r["revision_id"] for r in item["sections"]] == [rid, proof]
