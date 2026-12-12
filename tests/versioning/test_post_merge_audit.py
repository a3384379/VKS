"""Regressions reproduced through the 5.0 workspace and recovery entry points."""

from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from os import utime
from random import Random
from zipfile import ZipFile

import pytest
from sqlalchemy import func, select
from vks_api.interactive import DOMTarget, InteractiveKnowledgeService
from vks_api.knowledge_properties import PropertySchemaWrite, freeze_property_schema, save_property_schema
from vks_api.knowledge_views import ViewWrite, save_view
from vks_api.materials import PurgeMaterials, TrashMaterial
from vks_api.models import Analysis, Artifact, Entity, Evidence, Relation, Revision, Selection, uid
from vks_api.object_store import ObjectCatalog
from vks_api.project_tools import ProjectTools, WorkspaceExport
from vks_api.relationships import RelationshipFeedback, RelationshipService
from vks_api.service import DomainError
from vks_api.versioning.models import FrozenVersionView, ProjectCommit
from vks_api.versioning.restore import RestoreService
from vks_api.versioning.service import VersionService
from vks_api.versioning.state_tree import StateTree
from vks_api.versioning.storage import StorageService, protected_read

from tests.interactive import test_materials
from tests.versioning.test_version_api import data

materials = test_materials.materials


def stage_document(service, owner, manager, pid, aid, markdown):
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", markdown)
    test_materials.activate(service, owner, manager, pid, aid, [package])
    return InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]


def inventory(service, *models):
    with service.db() as session:
        return tuple(session.scalar(select(func.count()).select_from(model)) for model in models)


def test_material_named_versions_list_and_read_their_saved_catalog(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prototype, _ = test_materials.install(service, owner, manager, pid, aid)
    test_materials.bind(service, owner, pid, aid, prototype)
    links = InteractiveKnowledgeService(service)
    draft = links.catalog(owner, pid, aid)
    bindings = links.bindings(owner, pid, aid)
    package = prototype["artifact_id"]
    raw = links.content(owner, pid, package, aid)

    login = data(web.post("/api/v1/auth/login", json={"username": "owner", "password": "owner"}))
    material = f"/api/v3/projects/{pid}/materials"
    release = data(web.post(
        material + "/versions",
        json={"analysis_set_id": aid, "name": "材料固定版"},
        headers={"X-CSRF-Token": login["csrf_token"], "Idempotency-Key": "material-history"},
    ))
    rid = release["release_id"]
    assert release["storage_format"] == "state_root"
    history = data(web.get(material + "/versions", params={"analysis_set_id": aid}))
    assert [(item["id"], item["storage_format"]) for item in history["versions"]] == [(rid, "state_root")]
    token = service.create_token(owner, pid, {"name": "restricted", "scopes": ["knowledge:read"]})
    actor = service.authenticate(token["token"], "token")
    assert manager.history(actor, pid, aid)["versions"] == []

    different = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Later", name="Later")
    test_materials.activate(service, owner, manager, pid, aid, [different], entire=True)
    interactive = f"/api/v3/projects/{pid}/interactive"
    fixed = {"release_id": rid}
    catalog = data(web.get(interactive + "/catalog", params=fixed))
    assert catalog["storage_format"] == "state_root" and catalog["documents"] == draft["documents"]
    assert data(web.get(interactive + "/bindings", params=fixed)) == bindings
    target = DOMTarget.model_validate(bindings[0]["target"])
    assert links.binding(owner, pid, None, rid, package, target) == bindings[0]
    content = web.get(f"{interactive}/packages/{package}/content", params=fixed)
    assert content.status_code == 200 and content.content == raw
    assert web.get(f"{interactive}/packages/{package}/content", params={"analysis_set_id": aid}).status_code == 404
    doc = catalog["documents"][0]["revision_id"]
    original = data(web.get(f"{interactive}/documents/{doc}", params=fixed))
    assert original["row_version"] is None and "新增收费项需要填写名称" in original["content"]
    later = links.catalog(owner, pid, aid)["documents"][0]["revision_id"]
    assert web.get(f"{interactive}/documents/{later}", params=fixed).status_code == 404
    headers = {"X-CSRF-Token": login["csrf_token"]}
    references = data(web.post(f"/api/v4/projects/{pid}/document-references/query", json={
        **fixed, "document_id": original["id"], "revision_id": doc, "direction": "outgoing",
    }, headers=headers))
    assert references["scope"]["release_id"] == rid
    for include in (False, True):
        result = web.post(f"/api/v1/projects/{pid}/search", json={
            **fixed, "query": "新增收费项需要填写名称", "retrieval_mode": "keyword",
            "kinds": ["section", "document"], "limit": 8, "include_references": include,
        }, headers=headers)
        hits = data(result)
        assert result.json()["scope"]["release_id"] == rid
        assert any(hit.get("document_revision_id") == doc for hit in hits)
    presentation = f"/api/v3/projects/{pid}/document-presentation"
    settings = data(web.get(presentation, params=fixed))
    assert settings["settings"] == catalog["presentation"] and not settings["editable"]
    assert data(web.get(presentation + "/overview", params=fixed))["diagram_count"] == 0
    pages = data(web.get(interactive + "/previews/pages", params=fixed))
    assert pages["total"] == 1 and pages["items"][0]["locator"]["release_id"] == rid


def test_workspace_checkpoint_pins_private_view_and_selected_export_without_a_clone(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    doc = stage_document(service, owner, manager, pid, aid, "# Audit\n\nSELECTED_AUDIT_MARKER")
    view = save_view(
        service, owner, pid,
        ViewWrite(name="私人验收视图", visibility="private", definition={"query": "Audit"}),
        "private-view",
    )
    models = (Analysis, Selection, Relation, Evidence, ProjectCommit)
    before = inventory(service, *models)
    login = data(web.post("/api/v1/auth/login", json={"username": "owner", "password": "owner"}))
    endpoint = f"/api/v5/projects/{pid}/versions/workspace"
    headers = {"X-CSRF-Token": login["csrf_token"], "Idempotency-Key": "pin-view"}
    payload = {
        "analysis_set_id": aid,
        "name": "固定私人视图",
        "expected_documents": [{"document_id": doc["id"], "revision_id": doc["revision_id"]}],
        "saved_views": [{"view_id": view["view_id"], "row_version": view["row_version"]}],
    }
    named = data(web.post(endpoint, json=payload, headers=headers))
    assert data(web.post(endpoint, json=payload, headers=headers)) == named
    assert inventory(service, *models) == before
    from vks_api.knowledge_views import SavedViewQuery, query_views

    query = SavedViewQuery(release_id=named["release_id"], view_row_version=view["row_version"])
    rows = query_views(service, owner, pid, query, view_id=view["view_id"])
    assert [item["document_revision_id"] for item in rows["items"]] == [doc["revision_id"]]
    stranger = service.create_token(owner, pid, {"name": "readonly", "scopes": ["knowledge:read"]})
    restricted = service.authenticate(stranger["token"], "token")
    with pytest.raises(DomainError) as denial:
        query_views(service, restricted, pid, query, view_id=view["view_id"])
    assert denial.value.status == 404
    with service.db() as session:
        saved = session.get(FrozenVersionView, (named["release_id"], view["view_id"]))
        assert saved.definition["definition"]["scope"] == {"mode": "frozen", "release_id": named["release_id"]}
        assert saved.definition["owner_id"] == owner.id
        tree = StateTree(service.objects, session)
        assert tree.find(pid, named["root_hash"], "shared_views", view["view_id"]) is None
    wrong = {**payload, "expected_documents": [{"document_id": doc["id"], "revision_id": uid()}]}
    data(web.post(endpoint, json=wrong, headers={**headers, "Idempotency-Key": "stale-doc"}), 412)

    job = ProjectTools(service).export(
        owner, pid, WorkspaceExport(analysis_set_id=aid, format="markdown_bundle", document_ids=[doc["id"]]),
        "audit-selected-export",
    )
    service.process_job(job["id"])
    result = service.get_job(owner, job["id"])
    assert result["state"] == "succeeded", result
    raw, _ = service.download_export(owner, pid, job["id"])
    with ZipFile(BytesIO(raw)) as archive:
        assert any(b"SELECTED_AUDIT_MARKER" in archive.read(path) for path in archive.namelist())
    assert inventory(service, *models) == before
    from packages.analyzers.vks_ingest import parse_bundle

    bundle = ProjectTools(service).export(
        owner, pid, WorkspaceExport(analysis_set_id=aid, format="vksbundle"), "audit-reimportable-export",
    )
    service.process_job(bundle["id"])
    result = service.get_job(owner, bundle["id"])
    assert result["state"] == "succeeded", result
    portable, _ = service.download_export(owner, pid, bundle["id"])
    parsed = parse_bundle(portable, "material-0")
    assert any(b"SELECTED_AUDIT_MARKER" in item["content"] for item in parsed.artifacts)
    assert inventory(service, *models) == before
    versions = VersionService(service)
    current = versions.context(owner, pid)
    versions.save_document(owner, pid, doc["id"], {
        "analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": "# Audit\n\nLater content",
    }, "1", current["workspace_generation"], "edit-after-export")
    resumed = ProjectTools(service).export(
        owner, pid, WorkspaceExport(analysis_set_id=aid, format="markdown_bundle", document_ids=[doc["id"]]),
        "audit-selected-export",
    )
    assert resumed["id"] == job["id"]
    assert service.download_export(owner, pid, job["id"])[0] == raw


def test_body_storage_and_same_value_receipt_share_bytes(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    rng = Random(78954)
    words = ["".join(rng.choices("abcdef0123456789", k=40)) for _ in range(20 * 210)]
    sections = [" ".join(words[i : i + 210]) for i in range(0, len(words), 210)]
    original = "# Audit\n\n" + "\n\n".join(f"## Chapter {i}\n\n{line}" for i, line in enumerate(sections))
    doc = stage_document(service, owner, manager, pid, aid, original)
    versioning = VersionService(service)
    old = versioning.context(owner, pid)
    modified = original.replace(words[0], "Changed", 1)

    def catalogue():
        with service.db() as session:
            return dict(session.execute(select(ObjectCatalog.hash, ObjectCatalog.stored_size)).all())

    before = catalogue()
    result = versioning.save_document(
        owner, pid, doc["id"], {"analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": modified},
        "1", old["workspace_generation"], "change-one",
    )
    after = catalogue()
    delta = sum(after[key] for key in after.keys() - before.keys())
    assert result["commit"]["new_stored_bytes"] == delta > 0
    assert versioning.document(owner, pid, doc["id"], commit_id=old["commit_id"])["markdown"] == original
    current = versioning.document(owner, pid, doc["id"], commit_id=result["commit"]["commit_id"])
    assert current["markdown"] == modified

    with service.db() as session:
        large = list(session.scalars(
            select(Revision).join(Entity, Revision.entity_id == Entity.id)
            .where(Entity.project_id == pid, Entity.type.in_(("document", "section")), Revision.external_content_hash.is_not(None)),
        ))
        assert len(large) >= 22 and all(row.inline_content == "" for row in large)
        assert any(row.content == original for row in large)
        assert any(row.content == modified for row in large)
        prior = {row.id: row.excerpt for row in session.scalars(select(Evidence).where(
            Evidence.analysis_set_id == aid, Evidence.stable_key.startswith("document-edit."),
        ))}
    with service.db() as session:
        row_version = session.get(Revision, result["revision_id"]).metadata_json["row_version"]
    latest = modified.replace("Changed", "Rechecked", 1)
    latest_receipt = versioning.save_document(
        owner, pid, doc["id"], {"analysis_set_id": aid, "base_revision_id": result["revision_id"], "markdown": latest},
        str(row_version), result["commit"]["workspace_generation"], "change-same-chapter",
    )
    with service.db() as session:
        proofs = list(session.scalars(select(Evidence).where(
            Evidence.analysis_set_id == aid, Evidence.stable_key.startswith("document-edit."), Evidence.id.not_in(prior),
        )))
        assert proofs and all(not row.inline_excerpt and row.external_excerpt_hash for row in proofs)
        repeated_bytes = sum(len(row.excerpt.encode()) for row in proofs if row.excerpt in prior.values())
        assert repeated_bytes >= 19 * 8 * 1024
        assert all(row.external_excerpt_hash == sha256(row.excerpt.encode()).hexdigest() for row in proofs)
        tree = StateTree(service.objects, session)
        historical = dict(tree.records(pid, result["commit"]["root_hash"], "evidence"))
        assert all(historical[eid]["excerpt"] == excerpt for eid, excerpt in prior.items())
    assert versioning.document(owner, pid, doc["id"], commit_id=result["commit"]["commit_id"])["markdown"] == modified
    assert versioning.document(owner, pid, doc["id"], commit_id=latest_receipt["commit"]["commit_id"])["markdown"] == latest
    result, modified = latest_receipt, latest
    counts = inventory(service, Revision, ProjectCommit, ObjectCatalog)
    with service.db() as session:
        row_version = session.get(Revision, result["revision_id"]).metadata_json["row_version"]
    repeated = versioning.save_document(
        owner, pid, doc["id"], {"analysis_set_id": aid, "base_revision_id": result["revision_id"], "markdown": modified},
        str(row_version), result["commit"]["workspace_generation"], "same-with-new-key",
    )
    assert inventory(service, Revision, ProjectCommit, ObjectCatalog) == counts
    assert repeated["revision_id"] == result["revision_id"] and repeated["commit"]["no_op"]
    assert repeated["commit"]["new_stored_bytes"] == 0


def test_restore_preserves_feedback_private_view_and_same_properties(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    doc = stage_document(service, owner, manager, pid, aid, "# Audit\n\n## Rule\n\nText")
    versions = VersionService(service)
    shared = save_view(service, owner, pid, ViewWrite(name="公共原定义", visibility="project", definition={}), "share")
    original = versions.context(owner, pid)
    with service.db() as session:
        schema = freeze_property_schema(session, pid)
        section = session.scalar(select(Revision).join(Entity, Entity.id == Revision.entity_id).where(
            Entity.project_id == pid, Entity.type == "section",
        ).limit(1))
        proof, relation_id = uid(), uid()
        session.add(Evidence(
            id=proof, project_id=pid, analysis_set_id=aid, artifact_id=section.artifact_id,
            stable_key="audit-feedback", evidence_kind="manual", content_sha256=section.content_sha256,
            excerpt="Permanent provenance",
        ))
        session.add(Relation(
            id=relation_id, project_id=pid, analysis_set_id=aid, from_revision_id=doc["revision_id"],
            to_revision_id=section.id, relation_type="depends_on", evidence_ids=[proof],
        ))
    feedback = RelationshipService(service).correct(
        owner, relation_id, {"analysis_set_id": aid, "operation": "feedback", "reason": "永久保留的人工反馈"}, "1",
    )
    save_property_schema(service, owner, pid, PropertySchemaWrite(
        expected_schema_version=schema["schema_version"], properties=[*schema["properties"], {
            "property_id": "audit_extra", "key": "audit_extra", "label": "验收属性", "type": "text",
        }],
    ), "schema-update")
    before_private = versions.context(owner, pid)
    save_view(service, owner, pid, ViewWrite(
        view_id=shared["view_id"], row_version=shared["row_version"], name="个人新定义",
        visibility="private", definition={},
    ), "to-private")
    newer = versions.context(owner, pid)
    assert newer["workspace_generation"] == before_private["workspace_generation"] + 1
    named = versions.save_named(owner, pid, {"name": "转为个人后"}, newer["workspace_generation"], "after-private")
    with service.db() as session:
        tree = StateTree(service.objects, session)
        assert tree.find(pid, named["root_hash"], "shared_views", shared["view_id"]) is None

    restore = RestoreService(versions)

    def apply(target, key):
        plan = restore.prepare(owner, pid, target, "project", None, versions.context(owner, pid)["workspace_generation"])
        return restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], key)

    rollback = apply(original["commit_id"], "first-rollback")
    no_difference = versions.compare(
        owner, pid, original["commit_id"], rollback["commit_id"], domain="properties", statistics=True,
    )
    assert no_difference["total"] == no_difference["domain_counts"]["properties"] == 0
    actual_change = versions.compare(
        owner, pid, rollback["commit_id"], newer["commit_id"], domain="properties", statistics=True,
    )
    assert actual_change["total"] == 1
    assert actual_change["items"][0]["details"]["changed_fields"] == ["验收属性"]
    from vks_api.models import KnowledgeSavedView

    with service.db() as session:
        assert session.get(Relation, relation_id) is None
        retained = session.get(RelationshipFeedback, feedback["feedback_id"])
        assert retained.relation_id == relation_id and retained.details["relation_snapshot"]["id"] == relation_id
        restored = session.get(KnowledgeSavedView, shared["view_id"])
        assert restored.visibility == "project" and restored.name == "公共原定义"
        personal = session.scalar(select(KnowledgeSavedView).where(KnowledgeSavedView.name == "个人新定义"))
        assert personal and personal.visibility == "private" and personal.id != restored.id
    repeated = apply(original["commit_id"], "repeat-rollback")
    assert repeated["no_op"] and repeated["workspace_generation"] == rollback["workspace_generation"]
    apply(newer["commit_id"], "forward")
    with service.db() as session:
        assert session.get(Relation, relation_id).evidence_ids == [proof]
        assert session.get(RelationshipFeedback, feedback["feedback_id"]).reason == "永久保留的人工反馈"


def test_gc_sweeps_rolled_back_generations_and_keeps_the_successful_copy(materials):
    _, service, owner, _, _ = materials
    storage = StorageService(service)
    raw = Random(329843).randbytes(512 * 1024)
    old = datetime(2000, 1, 1, tzinfo=UTC).timestamp()
    paths = []
    for _ in range(3):
        with pytest.raises(RuntimeError, match="rolled back"), service.db() as session:
            result = service.objects.put(session, raw)
            row = session.get(ObjectCatalog, result.hash)
            path = service.objects.file_path(row.hash, row.codec, row.storage_generation)
            paths.append(path)
            utime(path, (old, old))
            raise RuntimeError("rolled back")
    with service.db() as session:
        result = service.objects.put(session, raw)
        assert result.hash == sha256(raw).hexdigest()
        row = session.get(ObjectCatalog, result.hash)
        path = service.objects.file_path(row.hash, row.codec, row.storage_generation)
        assert path not in paths
    with protected_read(service):
        assert storage.sweep(owner)["objects"] == 0
    plan = storage.prepare_gc(owner)
    assert plan["orphan_objects"] == 3 and plan["orphan_encoded_bytes"] == 1_572_864
    assert storage.sweep(owner)["encoded_bytes_removed"] == 1_572_864
    assert all(not item.exists() for item in paths)
    assert path.exists() and service.objects.read(result.hash) == raw


def test_legacy_trash_does_not_leak_into_baselines_or_history(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    stage_document(service, owner, manager, pid, aid, "# Audit\n\nText")
    older = manager.checkpoint(owner, pid, aid, "A", "older-version")
    newer = manager.checkpoint(owner, pid, aid, "B", "newer-version")
    versions = VersionService(service)
    with service.db() as session:
        selection_version = session.get(Analysis, aid).selection_version

    def mark(deleted, key):
        manager.trash(owner, pid, TrashMaterial(
            analysis_set_id=aid, kind="version", target_id=newer["id"], deleted=deleted,
        ), selection_version, key)

    mark(True, "trash-newer")
    for selector in ("latest_saved", "recent_baseline"):
        assert versions.context(owner, pid, selector=selector)["release_id"] == older["id"]
    listed = versions.history(owner, pid)
    assert newer["id"] not in {row.get("release_id") for row in listed["items"]}
    mark(False, "undelete-newer")
    assert versions.context(owner, pid, selector="latest_saved")["release_id"] == newer["id"]
    mark(True, "trash-again")
    manager.purge_trash(owner, pid, PurgeMaterials(
        analysis_set_id=aid, targets=[{"kind": "version", "target_id": newer["id"]}],
    ), str(selection_version), "purge")
    assert versions.context(owner, pid, selector="latest_saved")["release_id"] == older["id"]
    with pytest.raises(DomainError) as gone:
        versions.context(owner, pid, release_id=newer["id"])
    assert gone.value.status == 404


def test_twenty_static_site_updates_reuse_media_without_permanent_runtime(materials, capsys):
    from vks_api.versioning.prototype_files import MANIFEST_FIELD, RUNTIME_CACHE_BYTES, RUNTIME_FIELD
    from vks_api.versioning.reader import SnapshotReader

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    media = Random(432958).randbytes(4 * 1024 * 1024)
    media_hash = sha256(media).hexdigest()
    versions = VersionService(service)
    reader = SnapshotReader(versions)
    first = latest = None
    originals = {}
    original_encoded_bytes = 0
    for i in range(21):
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("index.html", f'<title>Audit {i:02d}</title><img src="asset.png">')
            archive.writestr("asset.png", media)
        original = output.getvalue()
        staged = test_materials.stage(
            service, owner, manager, pid, aid, "prototype", original,
            latest["package_id"] if latest else None, filename="audit-site.zip",
        )
        test_materials.activate(service, owner, manager, pid, aid, [staged])
        current = versions.context(owner, pid)
        latest = staged
        first = first or (staged, current)
        with service.db() as session:
            runtime = session.get(Artifact, staged["artifact_id"])
            assert runtime.metadata_json[RUNTIME_FIELD] is True
            assert runtime.object_key == runtime.metadata_json[MANIFEST_FIELD]
            assert session.get(ObjectCatalog, runtime.sha256) is None
            upload = session.get(Artifact, runtime.metadata_json["prototype_input_artifact_ids"][0])
            assert service.read_artifact(upload, session=session) == original
            original_encoded_bytes += session.get(ObjectCatalog, upload.sha256).stored_size
            originals[upload.sha256] = len(original)
        runtime, checksum = reader.prototype(owner, pid, current["commit_id"], None, latest["artifact_id"])
        assert checksum == sha256(runtime).hexdigest() == latest["sha256"]
    assert len(originals) == 21
    with service.db() as session:
        retained = session.get(ObjectCatalog, media_hash)
        assert retained.raw_size == len(media)
        total = session.scalar(select(func.sum(ObjectCatalog.stored_size)))
    assert service.prototype_runtime.bytes <= RUNTIME_CACHE_BYTES
    earliest, scope = first
    raw, checksum = reader.prototype(owner, pid, scope["commit_id"], None, earliest["artifact_id"])
    assert checksum == sha256(raw).hexdigest() == earliest["sha256"]
    with capsys.disabled():
        print(f"Audit A01 — ZIP originals {original_encoded_bytes} B, catalogue {total} B, "
              f"permanent runtimes 0 B, runtime cache {service.prototype_runtime.bytes} B")
