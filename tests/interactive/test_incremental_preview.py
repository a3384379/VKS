"""Confirm only the current pinned appendix, including after a no-op retry."""

import pytest
from vks_api import ai_gateway
from vks_api.association_inference import response_for
from vks_api.interactive_ai import ReassociationInput
from vks_api.jobs import execute_job
from vks_api.models import uid
from vks_api.prototype_edit import PointText
from vks_api.reassociation_batches import (
    BatchConfirmInput,
    BatchPreviewInput,
    BatchResultQuery,
    ReassociationBatchService,
)
from vks_api.service import DomainError

from tests.interactive import test_knowledge_enrichment as fixture

materials = fixture.materials
workspace = fixture.workspace


def test_batch_append_retry_revokes_old_candidate_and_keeps_original(workspace, monkeypatch):
    engine, actor, pid, aid, create, *_ = workspace
    initial = create(lecture=True)
    decisions = iter([1, 0, 1])

    def model(config, payload):
        return response_for({"choice": next(decisions), "confidence": .88}, config["protocol"], (30, 5), [])

    monkeypatch.setattr(ai_gateway, "request_model", model)
    service = engine.service
    api = ReassociationBatchService(service)
    form = ReassociationInput(analysis_set_id=aid, package_id=initial["package_id"], target=initial["target"],
                              mode="documents", enrich=True, binding_id=initial["id"])
    job = api.enqueue(actor, pid, BatchPreviewInput(analysis_set_id=aid, items=[form]), key=uid())
    jid = job["job_id"]
    execute_job(service, jid)
    row, = api.listing(actor, pid, jid)["items"]
    assert row["status"] == "generated", row
    original = BatchConfirmInput(job_id=jid, preview_ids=[row["preview_id"]])
    retry = ReassociationInput.model_validate({**row["request"], "instruction": "只补充新内容"})
    with pytest.raises(DomainError):
        engine.reassociate(actor, pid, retry.model_copy(update={"enrich": False}), preview=True)
    result = engine.reassociate(actor, pid, retry, preview=True)
    assert result["enrichment"] == "unchanged" and not result["can_confirm"]
    for query in (BatchResultQuery(), BatchResultQuery(unchanged_item_ids=[row["item_id"]])):
        listing = api.listing(actor, pid, jid, filters=query)
        assert listing["counts"]["unchanged"] == 1 and listing["unresolved_total"] == 0
        assert not listing["items"][0]["preview_id"]
    with pytest.raises(DomainError):
        api.confirm(actor, pid, original)
    assert engine.links.bindings(actor, pid, aid) == [initial]
    result = engine.reassociate(actor, pid, retry.model_copy(update={"instruction": ""}), preview=True)
    assert result["confidence"] == .88
    preview = result["preview_id"]
    with pytest.raises(DomainError):
        engine.confirm_reassociations(actor, pid, [preview], batch_id=jid,
                                      edits={preview: PointText(title="修改", summary="覆盖原稿")})
    command = BatchConfirmInput(job_id=jid, preview_ids=[preview])
    receipt = api.confirm(actor, pid, command)
    assert receipt["count"] == 1 and api.confirm(actor, pid, command) == receipt
    final, = engine.links.bindings(actor, pid, aid)
    assert final["summary"].startswith(initial["summary"] + "\n\n")
    assert final["sections"][:1] == initial["sections"] and fixture.NOTICE + " [2]" in final["summary"]


@pytest.mark.parametrize("choice", [0, 1])
def test_pipeline_enrichment_save_and_keep(workspace, monkeypatch, choice):
    from vks_api.inference_pipeline import InferencePipeline

    engine, actor, pid, aid, create, *_ = workspace
    initial = create(lecture=True)
    form = ReassociationInput(
        analysis_set_id=aid, package_id=initial["package_id"], target=initial["target"], mode="documents",
        enrich=True, binding_id=initial["id"], binding_version=initial["binding_version"],
        point_revision_id=initial["point_revision_id"],
    )
    form._enrich = True

    def model(config, payload):
        return response_for({"choice": choice, "confidence": .90}, config["protocol"], (30, 5), [])

    monkeypatch.setattr(ai_gateway, "request_model", model)
    engine.service.catalogue_writes = True
    with InferencePipeline(2, service=engine.service, scope=(pid, aid, uid())):
        result = engine.run(actor, pid, form)
    assert result["saved"] == bool(choice)
    row, = engine.links.bindings(actor, pid, aid)
    assert (fixture.NOTICE in row["summary"]) == bool(choice)


def test_implicit_inventory_enriches_only_existing_model_modules(workspace, monkeypatch):
    engine, actor, pid, aid, create, *_ = workspace
    initial = create(lecture=True)
    api = ReassociationBatchService(engine.service)
    job = api.enqueue(actor, pid, BatchPreviewInput(analysis_set_id=aid, module_only=True, mode="all"), key=uid())
    row, = api.listing(actor, pid, job["job_id"])["items"]
    assert row["request"]["binding_id"] == initial["id"]
    assert row["request"]["enrich"]

    def decline(config, payload):
        return response_for({"choice": 0, "confidence": .97}, config["protocol"], (30, 5), [])

    monkeypatch.setattr(ai_gateway, "request_model", decline)
    execute_job(engine.service, job["job_id"])
    row, = api.listing(actor, pid, job["job_id"])["items"]
    assert row["status"] == "unchanged" and not row["preview_id"]
    assert engine.links.bindings(actor, pid, aid) == [initial]


@pytest.mark.parametrize("workspace", [fixture.DOC + "\n\n## 适用商品\n\n商品按照采购清单分类。"], indirect=True)
@pytest.mark.parametrize("copy_only", [False, True])
def test_grouped_model_article_keeps_old_ordinals_through_automatic_save(workspace, monkeypatch, copy_only):
    from vks_api.documents import DocumentService

    engine, actor, pid, aid, create, run, *_ = workspace
    original = create()
    request = fixture.AssistanceInput(
        analysis_set_id=aid, package_id=original["package_id"], target=original["target"], refresh=True,
    )
    _, chapters, _, key, version, _ = engine.prepare(actor, pid, request)
    first = original["sections"][0]["revision_id"]
    second = next(row["revision_id"] for row in chapters if row["name"] == "适用商品")
    ids = [first, second]
    # Simulate an imported model article whose first citation covers two sections.
    form = fixture.InteractiveBinding(
        analysis_set_id=aid, package_id=original["package_id"], target=original["target"],
        binding_id=original["id"], binding_version=original["binding_version"],
        point_revision_id=original["point_revision_id"], section_revision_ids=ids,
        point={"title": original["title"], "summary": original["summary"]},
    )
    revision = DocumentService._revision

    def seed_group(self, s, entity, artifact, name, content, locator, metadata):
        if metadata.get("citation_revision_ids") == ids:
            metadata = {**metadata, "citation_groups": [ids]}
        return revision(self, s, entity, artifact, name, content, locator, metadata)

    monkeypatch.setattr(DocumentService, "_revision", seed_group)
    engine.links.save(actor, pid, form, str(version), uid(), generation={
        "origin": "model", "model_id": "synthetic", "confidence": .95, "input_revision_ids": ids,
        "request_key": key, "context_digest": fixture.context_digest(request),
        **({"citation_recovery": True, "citation_groups": [ids]} if copy_only else {}),
    })
    monkeypatch.setattr(DocumentService, "_revision", revision)
    old, = engine.links.bindings(actor, pid, aid)
    assert old["citation_groups"] == [ids]

    def select_notice(config, payload):
        return response_for({"choice": 1, "confidence": .93}, config["protocol"], (30, 5), [])

    if not copy_only:
        monkeypatch.setattr(ai_gateway, "request_model", select_notice)
    states = run(module_only=True)
    after, = engine.links.bindings(actor, pid, aid)
    if copy_only:
        assert after == old and states[-1]["totals"]["enrichment_rejected"] == 1
        return
    assert states[-1]["totals"]["enrich_binding"] == 1
    assert after["summary"].startswith(old["summary"] + "\n\n"), states
    assert after["summary"].endswith(fixture.NOTICE + " [2]")
    assert after["citation_groups"][0] == ids
    assert [s["revision_id"] for s in after["sections"]] == [first, after["citation_groups"][1][0], second]


@pytest.mark.parametrize("broken", [False, True])
def test_append_keeps_pending_lecture_unpublished_and_rejects_invalid_receipt(workspace, monkeypatch, broken):
    from vks_api import explanation_batches as lectures
    from vks_api.models import Artifact
    from vks_api.service import canonical

    engine, actor, pid, aid, create, *_ = workspace
    service = engine.service
    original = create(lecture=True)

    def assess(s, row):
        return lectures.assess_explanations(
            service, s, pid, [lectures.binding_reference(row)], lectures.readable_capabilities(service, s, actor, pid)
        )[row["id"]]

    with service.db() as s:
        first = assess(s, original)
        art = s.get(Artifact, first.artifact_id)
        data = {**first.original, "explanation": fixture.RULE}
        meta = dict(art.metadata_json)
        if broken:
            meta["input_revision_provenance"] = []
        historical = lectures._artifact(s, service, pid, art.snapshot_id, "prototype-explanations",
                                        canonical(data).encode(), "generated", "application/json", meta)
        old_id = historical.id
    form = ReassociationInput(analysis_set_id=aid, package_id=original["package_id"], target=original["target"],
                              mode="documents", enrich=True, binding_id=original["id"],
                              binding_version=original["binding_version"], point_revision_id=original["point_revision_id"])
    if broken:
        monkeypatch.setattr(ai_gateway, "request_model", lambda *_: pytest.fail("invalid receipt"))
        with pytest.raises(DomainError) as error:
            engine.reassociate(actor, pid, form, preview=True)
        assert error.value.details["reason_code"] == "lecture_pending"
        assert engine.links.bindings(actor, pid, aid) == [original]
        return

    def approve(config, payload):
        return response_for({"choice": 1, "confidence": .91}, config["protocol"], (30, 5), [])

    monkeypatch.setattr(ai_gateway, "request_model", approve)
    preview = engine.reassociate(actor, pid, form, preview=True)
    assert preview["can_confirm"]
    engine.confirm_reassociations(actor, pid, [preview["preview_id"]])
    after, = engine.links.bindings(actor, pid, aid)
    assert after["summary"].startswith(original["summary"] + "\n\n")
    with service.db() as s:
        current = assess(s, after)
        assert current.status == "pending" and current.original == data
        assert s.get(Artifact, current.artifact_id).metadata_json["original_artifact_id"] == old_id
        assert not lectures.saved_explanations(service, s, pid, [lectures.binding_reference(after)],
                                              lectures.readable_capabilities(service, s, actor, pid))


@pytest.mark.parametrize("workspace", ["""# 业务指南

## 退货申请

退货申请提交之前必须填写商品编号。

| 字段 | 业务含义 | 使用方法 |
|---|---|---|
| 物流公司 | 显示运单所属的承运企业。 | 录入快递单号时核对承运方。 |
| 接收仓库 | 对应本次包裹的签收地点。 | 寄回前确认地址是否正确。 |
"""], indirect=True)
@pytest.mark.parametrize(("verdict", "confidence", "expected"), [
    ("covered", .92, 1), ("uncertain", .92, 2), ("covered", .58, 2),
])
def test_repeated_full_review_reuses_only_confident_complete_coverage(workspace, monkeypatch, verdict, confidence, expected):
    import json

    engine, actor, pid, aid, create, *_ = workspace
    item = create()
    calls = []

    def model(config, payload):
        calls.append(payload)
        options = json.loads(payload["input"][1]["content"])["candidates"]
        answer = {"reviews": {f"choice_{i + 1}": verdict for i in range(len(options))},
                  "choice": 0, "confidence": confidence}
        return response_for(answer, config["protocol"], (24, 5), [])

    monkeypatch.setattr(ai_gateway, "request_model", model)
    for direction in ("", "", "检查场景"):
        form = ReassociationInput(analysis_set_id=aid, package_id=item["package_id"], target=item["target"],
                                  mode="documents", enrich=True, binding_id=item["id"], instruction=direction,
                                  binding_version=item["binding_version"], point_revision_id=item["point_revision_id"])
        form._enrich = True
        assert engine.run(actor, pid, form)["enrichment"] == "unchanged"
    assert len(calls) == expected + 1
    assert engine.links.bindings(actor, pid, aid) == [item]


@pytest.mark.parametrize("tamper", ["", "changed", "hidden", "gone", "cycle", "revoked", "wrong_target"])
def test_recovery_requires_an_independent_matching_generator(monkeypatch, tamper):
    from types import SimpleNamespace

    from vks_api import association_origin as trace
    from vks_api.service import sha

    form = ReassociationInput(analysis_set_id="draft", package_id="pack", mode="documents",
                              target={"route": "/", "frame_path": [], "selector": "body", "label": "申请"},
                              binding_id="binding", binding_version=2, point_revision_id="copy")
    objects = {}
    previews = {}
    for name in ("copy", "origin"):
        recovery = name == "copy"
        ids = ["current"] if recovery else ["historical"]
        groups = [ids] if recovery else None
        generation = {"origin": "model", "model_id": "test", "confidence": .9, "request_key": name,
                      "input_revision_ids": ids}
        if recovery:
            generation.update(local_rebind=True, citation_recovery="proof", citation_groups=groups)
        objects[name] = SimpleNamespace(
            id=name, entity_id="entity", project_id="p", name="申请", content="原稿 [1]",
            metadata_json={"citation_revision_ids": ids, "citation_groups": groups}, artifact_id=name + "-body",
        )
        objects[name + "-body"] = SimpleNamespace(
            id=name + "-body", sha256=sha(b"same"),
            metadata_json={"interactive_generation": {**generation, "preview_id": name + "-preview"}},
        )
        objects[name + "-preview"] = SimpleNamespace(id=name + "-preview", metadata_json={"original_artifact_id": "pack"})
        previews[name + "-preview"] = {
            "generation": generation, "request_key": name,
            "form": {**form.model_dump(), "point_revision_id": "origin" if recovery else None},
            "result": {"title": "申请", "explanation": "原稿 [1]", "recovery": recovery, "citation_groups": groups},
        }
    if tamper == "changed":
        objects["origin"].content = "改过"
    if tamper == "cycle":
        previews["copy-preview"]["form"]["point_revision_id"] = "copy"
    if tamper == "wrong_target":
        previews["origin-preview"]["form"]["target"] = {}
    monkeypatch.setattr(trace, "permits_project_model", lambda *a, **kw: True)
    monkeypatch.setattr(trace, "draft_allowed", lambda *a: tamper != "revoked")
    monkeypatch.setattr(trace, "_origin_citations", lambda *a: True)
    monkeypatch.setattr(trace, "_matching_inputs", lambda *a: True)
    service = SimpleNamespace(_can=lambda *a: True, _visible_revision=lambda *a: tamper != "hidden",
                              read_artifact=lambda a: b"same")
    engine = SimpleNamespace(service=service, _read_reassociation_preview=lambda *a: previews[a[-1]],
                             _equivalent_inputs=lambda *a: {} if tamper == "gone" or a[-3] == {"current"}
                             else {"historical": "current"})
    args = (engine, SimpleNamespace(get=lambda cls, key: objects[key]), None, "p", form, {"allow_source": True},
            objects["copy"], {}, {"current": {}})
    if tamper:
        with pytest.raises(DomainError):
            trace.original_draft(*args)
    else:
        assert trace.original_draft(*args) == ("origin-body", {"historical": "current"}, ["current"])
