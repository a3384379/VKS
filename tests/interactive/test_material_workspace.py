"""Exercise the Studio preflight lifecycle and bounded current library over HTTP."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from os import getenv
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, insert, select
from vks_api.app import create_app
from vks_api.material_workspace import MaterialPreparation
from vks_api.materials import MaterialService, StudioWorkspace
from vks_api.models import Analysis, Artifact, Entity, Release, Revision, uid
from vks_api.versioning.models import ProjectCommit
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials
from tests.prototype.test_v3_workflow import _upload


@pytest.fixture(scope="session")
def postgres_material_store(tmp_path_factory):
    return tmp_path_factory.mktemp("materials-postgres-store")


@pytest.fixture
def materials(tmp_path, postgres_material_store):
    database = getenv("VKS_TEST_POSTGRES_URL")
    app = create_app(postgres_material_store if database else tmp_path, database, enable_worker=False)
    service = app.state.service
    try:
        with TestClient(app) as web:
            _, owner = service.login(service.bootstrap_token)
            manager = MaterialService(service)
            projects = []
            for i in range(2):
                pid = service.create_project(owner, {"key": "materials-" + uid(), "name": f"Project {i}"}, uid())["id"]
                aid = manager.open(owner, pid)["analysis_set_id"]
                projects.append((pid, aid))
            yield web, service, owner, manager, projects
    finally:
        service.engine.dispose()


def data(response, status=200):
    assert response.status_code == status, response.text
    return response.json()["data"] if status == 200 else response.json()["error"]


def token(service, actor, pid, scopes=None):
    grant = service.create_token(actor, pid, {"name": uid(), "scopes": scopes or [
        "knowledge:read", "knowledge:edit", "knowledge:export", "source:read", "source:import", "trace:read",
    ]})
    return {"Authorization": "Bearer " + grant["token"]}


def current(web, prefix, aid, headers, **params):
    return data(web.get(prefix + "/current", headers=headers, params={"analysis_set_id": aid, **params}))


def post(web, target, headers, payload, selection, key=None):
    return web.post(target, headers={
        **headers, "If-Match": str(selection), "Idempotency-Key": key or uid(),
    }, json=payload)


def stage(web, service, actor, pid, aid, headers, prefix, summary, content, name, *, target=None, key=None):
    uploader = service.authenticate(headers["Authorization"].removeprefix("Bearer "), "token")
    raw = _upload(service, uploader, pid, content.encode(), f"{name}.md")
    request = {
        "analysis_set_id": aid, "kind": "documents", "name": name, "stage": True,
        "package_id": target, "artifact_ids": [raw],
    }
    return data(post(web, prefix + "/prepare", headers, request, summary["selection_version"], key))


def run_apply(web, prefix, aid, headers, summary, *, key=None, **payload):
    return post(web, prefix + "/activate", headers, {
        "analysis_set_id": aid, "workspace_generation": summary["workspace_generation"], **payload,
    }, summary["selection_version"], key)


def test_pending_is_private_recoverable_and_has_no_implicit_commit(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid)
    before = current(web, prefix, aid, headers)
    first = stage(web, service, owner, pid, aid, headers, prefix, before, "# A\n\nIntroduction", "Guide A")
    second = stage(web, service, owner, pid, aid, headers, prefix, before, "# B\n\nIntroduction", "Guide B")
    original = stage(web, service, owner, pid, aid, headers, prefix, before, "# A\n\nIntroduction", "Guide A")
    assert first["item_id"] == original["item_id"]
    assert {item["kind"] for item in first["preview"]["items"]} == {"document", "section"}
    after = current(web, prefix, aid, headers)
    assert after["packages"] == before["packages"] == []
    assert after["commit_id"] == before["commit_id"] and after["workspace_generation"] == before["workspace_generation"]
    assert after["pending_count"] == 2 and "versions" not in after and "jobs" not in after
    assert not manager.library(owner, pid, aid, False)["packages"]

    pending = prefix + "/pending"
    page = data(web.get(pending, headers=headers, params={"analysis_set_id": aid, "limit": 1}))
    rest = data(web.get(pending, headers=headers, params={"analysis_set_id": aid, "limit": 1, "cursor": page["next_cursor"]}))
    assert {row["item_id"] for row in page["items"] + rest["items"]} == {first["item_id"], second["item_id"]}
    other_editor = token(service, owner, pid)
    assert data(web.get(pending, headers=other_editor, params={"analysis_set_id": aid}))["items"] == []
    data(run_apply(web, prefix, aid, other_editor, before, prepared_item_ids=[first["item_id"]]), 404)
    reader = token(service, owner, pid, ["knowledge:read"])
    data(web.get(pending, headers=reader, params={"analysis_set_id": aid}), 403)
    assert current(web, prefix, aid, reader)["pending_count"] == 0
    data(run_apply(web, prefix, aid, headers, before, revision_ids=[first["revision_id"]]), 404)

    receipt = data(run_apply(web, prefix, aid, headers, before, key="apply-a-b",
                             prepared_item_ids=[first["item_id"], second["item_id"]]))
    assert receipt["workspace_generation"] == before["workspace_generation"] + 1
    replay = data(run_apply(web, prefix, aid, headers, before, key="apply-a-b",
                            prepared_item_ids=[first["item_id"], second["item_id"]]))
    assert replay == receipt
    conflict = data(run_apply(web, prefix, aid, headers, before, key="apply-a-b",
                               prepared_item_ids=[second["item_id"]]), 409)
    assert conflict["code"] == "VKS_IDEMPOTENCY_CONFLICT"
    final = current(web, prefix, aid, headers)
    assert final["pending_count"] == 0 and final["commit_id"] == receipt["commit_id"]
    assert {row["active_revision_id"] for row in final["packages"]} == {first["revision_id"], second["revision_id"]}
    noop = data(run_apply(web, prefix, aid, headers, final))
    assert noop["no_change"] and noop["commit_id"] == final["commit_id"]


def test_invalid_candidate_rolls_back_batch_and_stale_item_can_be_rechecked(materials):
    web, service, actor, _manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, actor, pid)
    before = current(web, prefix, aid, headers)
    first = stage(web, service, actor, pid, aid, headers, prefix, before, "# A", "Guide A")
    expired = stage(web, service, actor, pid, aid, headers, prefix, before, "# B", "Guide B")
    second = stage(web, service, actor, pid, aid, headers, prefix, before, "# C", "Guide C")
    with service.db() as db:
        db.get(MaterialPreparation, expired["item_id"]).expires_at = "2000-01-01T00:00:00Z"
    failed = data(run_apply(web, prefix, aid, headers, before,
                            prepared_item_ids=[first["item_id"], expired["item_id"]]), 409)
    assert failed["code"] == "VKS_MATERIAL_PREPARATION_EXPIRED"
    assert not current(web, prefix, aid, headers)["packages"]
    data(run_apply(web, prefix, aid, headers, before, prepared_item_ids=[first["item_id"]]))
    after = current(web, prefix, aid, headers)
    assert after["pending_count"] == 1
    rows = data(web.get(prefix + "/pending", headers=headers, params={"analysis_set_id": aid}))
    assert rows["items"][0]["status"] == "stale"
    data(run_apply(web, prefix, aid, headers, after, prepared_item_ids=[second["item_id"]]), 412)
    path = prefix + f'/pending/{second["item_id"]}/recheck'
    rechecked = data(post(web, path, headers, {"analysis_set_id": aid}, after["selection_version"], "recheck"))
    assert rechecked["item_id"] != second["item_id"] and rechecked["package_id"] == second["package_id"]
    assert rechecked["status"] == "ready"
    assert rechecked == data(post(web, path, headers, {"analysis_set_id": aid}, after["selection_version"], "recheck"))
    discarded = prefix + f'/pending/{rechecked["item_id"]}/cancel'
    data(post(web, discarded, headers, {"analysis_set_id": aid}, after["selection_version"]))
    data(post(web, discarded, headers, {"analysis_set_id": aid}, after["selection_version"]))
    assert current(web, prefix, aid, headers)["pending_count"] == 0


def test_disabled_edit_is_restored_and_package_trash_stays_separate(materials):
    web, service, actor, _manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, actor, pid)
    before = current(web, prefix, aid, headers)
    package = stage(web, service, actor, pid, aid, headers, prefix, before, "# A\n\nOriginal", "Guide")
    receipt = data(run_apply(web, prefix, aid, headers, before, prepared_item_ids=[package["item_id"]]))
    active = current(web, prefix, aid, headers)
    document = test_materials.selected(service, actor, pid, aid)["documents"][0]
    versions = VersionService(service)
    edited = versions.save_document(actor, pid, document["id"], {
        "analysis_set_id": aid, "base_revision_id": document["revision_id"], "markdown": "# A\n\nManual edit",
        "locked_section_ids": [],
    }, "1", receipt["workspace_generation"], "manual-edit")["commit"]
    after_edit = current(web, prefix, aid, headers)
    assert edited["commit_id"] == after_edit["commit_id"] != active["commit_id"]
    pid_selected = package["package_id"]
    data(run_apply(web, prefix, aid, headers, after_edit, remove_package_ids=[pid_selected]))
    disabled = current(web, prefix, aid, headers)
    row = disabled["packages"][0]
    assert row["can_reactivate"] and row["last_effective_revision_id"] != package["revision_id"]
    candidate = stage(web, service, actor, pid, aid, headers, prefix, disabled, "# A\n\nNew upload", "Guide", target=pid_selected)
    assert current(web, prefix, aid, headers)["packages"] == disabled["packages"]

    bin_path = prefix + "/trash"
    request = {"analysis_set_id": aid, "target_id": pid_selected, "kind": "package", "deleted": True}
    data(post(web, bin_path, headers, request, disabled["selection_version"]))
    assert not current(web, prefix, aid, headers)["packages"]
    deleted = data(web.get(bin_path, headers=headers, params={"analysis_set_id": aid}))
    assert [row["id"] for row in deleted["items"]] == [pid_selected]
    data(post(web, bin_path, headers, {**request, "deleted": False}, disabled["selection_version"]))
    bin_restored = current(web, prefix, aid, headers)
    found = bin_restored["packages"][0]
    assert found["active_revision_id"] is None and found["can_reactivate"]
    data(run_apply(web, prefix, aid, headers, bin_restored, reenable_package_ids=[pid_selected]))
    restored = current(web, prefix, aid, headers)
    result = versions.document(actor, pid, document["id"], commit_id=restored["commit_id"])
    assert "Manual edit" in result["markdown"] and "New upload" not in result["markdown"]
    assert restored["pending_count"] == 1
    assert data(web.get(prefix + "/pending", headers=headers, params={"analysis_set_id": aid}))["items"][0]["item_id"] == candidate["item_id"]


def test_two_users_applying_same_generation_cannot_both_commit(materials):
    web, service, owner, _manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid)
    before = current(web, prefix, aid, headers)
    app = create_app(service.data_dir, service.engine.url.render_as_string(hide_password=False), enable_worker=False)
    second_service = app.state.service
    second_service.catalogue_writes = True
    other_headers = token(service, owner, pid)
    try:
        with TestClient(app) as other_web:
            choices = [
                (web, headers, stage(web, service, owner, pid, aid, headers, prefix, before, "# Guide One", "Guide One")),
                (other_web, other_headers, stage(
                    other_web, second_service, owner, pid, aid, other_headers, prefix, before, "# Guide Two", "Guide Two",
                )),
            ]
            fence = Barrier(2)

            def apply(choice):
                client, actor_headers, row = choice
                fence.wait(timeout=10)
                return run_apply(client, prefix, aid, actor_headers, before, prepared_item_ids=[row["item_id"]])

            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = list(pool.map(apply, choices))
    finally:
        second_service.engine.dispose()
    assert sorted(response.status_code for response in replies) == [200, 412]
    final = current(web, prefix, aid, headers)
    other_pending = current(web, prefix, aid, other_headers)["pending_count"]
    assert len(final["packages"]) == 1 and final["pending_count"] + other_pending == 1
    assert final["workspace_generation"] == before["workspace_generation"] + 1


def test_current_pagination_does_not_load_historical_revisions_or_sensitive_labels(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    a = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Public", name="Public")
    b = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Restricted", name="Private", filename="different.md")
    test_materials.activate(service, owner, manager, pid, aid, [a, b])
    normal = token(service, owner, pid)
    anonymous = token(service, owner, pid, ["knowledge:read"])
    prefix = f"/api/v3/projects/{pid}/materials"
    with service.db() as db:
        root = db.get(Revision, b["revision_id"])
        member = db.get(Revision, root.metadata_json["material_package"]["members"][0])
        db.get(Artifact, member.artifact_id).sensitivity = "confidential"
    assert [row["name"] for row in current(web, prefix, aid, anonymous, limit=1)["packages"]] == ["Public"]
    assert current(web, prefix, aid, anonymous, q="Private")["packages"] == []
    before = current(web, prefix, aid, normal, limit=1)
    sql = []

    def count(_conn, _cursor, statement, *_rest):
        sql.append(statement)

    def measure(headers=normal):
        sql.clear()
        event.listen(service.engine, "before_cursor_execute", count)
        try:
            value = current(web, prefix, aid, headers, limit=1)
        finally:
            event.remove(service.engine, "before_cursor_execute", count)
        return value, list(sql)

    with service.db() as db:
        original = db.get(Revision, a["revision_id"])
        plain = {
            "entity_id": original.entity_id, "project_id": pid, "artifact_id": original.artifact_id,
            "name": "Historical only", "inline_content": "", "locator": {}, "metadata_json": original.metadata_json,
            "semantic_content_sha256": original.semantic_content_sha256,
        }
        rows = [{**plain, "id": uid(), "content_sha256": f"{i+1:064x}"} for i in range(1000)]
        db.execute(insert(Revision), rows[:10])
    few, few_queries = measure()
    with service.db() as db:
        db.execute(insert(Revision), rows[10:])
        assert db.scalar(select(func.count()).select_from(Release).where(Release.project_id == pid)) == 0
        assert db.scalar(select(func.count()).select_from(ProjectCommit).where(ProjectCommit.project_id == pid)) == 0
    many, many_queries = measure()
    assert many == few == before
    assert many_queries == few_queries and len(many_queries) < 18
    assert not any("knowledge_release" in sql for sql in many_queries)


    with service.db() as db:
        root = db.get(Revision, b["revision_id"])
        db.get(Artifact, root.artifact_id).sensitivity = "confidential"
        hidden = {**plain, "artifact_id": root.artifact_id, "metadata_json": root.metadata_json, "name": "Hidden"}
    visible, few_queries = measure(anonymous)
    with service.db() as db:
        entities = [{"id": uid(), "project_id": pid, "type": "page", "stable_key": "material." + uid()}
                    for _ in range(1000)]
        db.execute(insert(Entity), entities)
        db.execute(insert(Revision), [
            {**hidden, "id": uid(), "entity_id": entity["id"], "content_sha256": "1" * 64}
            for entity in entities
        ])
    page, many_queries = measure(anonymous)
    assert page == visible
    assert len(many_queries) == len(few_queries)

def test_pending_input_remains_readable_during_gc(materials, monkeypatch):
    from vks_api.object_store import ObjectCatalog
    from vks_api.versioning import storage

    web, service, owner, _manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid)
    before = current(web, prefix, aid, headers)
    pending = stage(web, service, owner, pid, aid, headers, prefix, before, "# Kept", "Pending")
    with service.db() as db:
        package_artifact = db.get(Artifact, pending["artifact_id"])
        original = db.get(Artifact, package_artifact.metadata_json["prototype_input_artifact_ids"][0])
        object_key = original.object_key
        orphan = service.objects.put(db, uid().encode()).hash
    monkeypatch.setattr(storage, "AGE", timedelta())
    monkeypatch.setattr(storage, "QUARANTINE", timedelta())
    manager = storage.StorageService(service)
    plan = manager.prepare_gc(owner)
    assert plan["objects"] >= 1
    manager.quarantine(owner, plan["plan_id"], plan["fingerprint"])
    manager.sweep(owner)
    with service.db() as db:
        assert db.get(ObjectCatalog, orphan) is None
        assert service.objects.read(object_key, session=db) == b"# Kept"
    data(run_apply(web, prefix, aid, headers, before, prepared_item_ids=[pending["item_id"]]))


def test_capture_error_rolls_back_selection_and_preflight_consumption(materials, monkeypatch):
    from vks_api.service import DomainError
    from vks_api.versioning import service as version_service

    web, service, actor, _manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, actor, pid)
    before = current(web, prefix, aid, headers)
    item = stage(web, service, actor, pid, aid, headers, prefix, before, "# Transaction", "Guide")

    def interrupted(*args, **kwargs):
        raise DomainError("VKS_STORAGE_FULL", "模拟提交期间磁盘不足", 507)

    options = {"prepared_item_ids": [item["item_id"]], "key": "atomic-retry"}
    with monkeypatch.context() as patch:
        patch.setattr(version_service, "capture_workspace", interrupted)
        data(run_apply(web, prefix, aid, headers, before, **options), 507)
    unchanged = current(web, prefix, aid, headers)
    assert unchanged["commit_id"] == before["commit_id"] and unchanged["packages"] == []
    assert unchanged["pending_count"] == 1 and unchanged["selection_version"] == before["selection_version"]
    receipt = data(run_apply(web, prefix, aid, headers, before, **options))
    assert receipt["workspace_generation"] == before["workspace_generation"] + 1


def test_replace_all_requires_the_previewed_removal_ids_even_with_fresh_generation(materials):
    web, service, owner, _manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid)

    def stage_package(base, name):
        return stage(web, service, owner, pid, aid, headers, prefix, base, f"# {name}", name)

    initial = current(web, prefix, aid, headers)
    original = stage_package(initial, "Original")
    data(run_apply(web, prefix, aid, headers, initial, prepared_item_ids=[original["item_id"]]))
    preview = current(web, prefix, aid, headers)
    assert {row["id"] for row in preview["packages"]} == {original["package_id"]}
    added = stage_package(preview, "Added after preview")
    data(run_apply(web, prefix, aid, headers, preview, prepared_item_ids=[added["item_id"]]))
    advanced = current(web, prefix, aid, headers)
    replacement = stage_package(advanced, "Replacement")
    arguments = {
        "prepared_item_ids": [replacement["item_id"]], "replace_all": True,
    }

    invalid = data(run_apply(web, prefix, aid, headers, advanced,
                             remove_package_ids=[original["package_id"]], **arguments), 412)
    assert invalid["code"] == "VKS_VERSION_CONFLICT"
    unchanged = current(web, prefix, aid, headers)
    assert unchanged["commit_id"] == advanced["commit_id"] and unchanged["pending_count"] == 1
    data(run_apply(web, prefix, aid, headers, unchanged,
                   remove_package_ids=[original["package_id"], added["package_id"]], **arguments))
    final = current(web, prefix, aid, headers, status="active")
    assert [row["id"] for row in final["packages"]] == [replacement["package_id"]]


def test_mixed_project_cannot_activate_an_old_draft_via_legacy_route(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid)
    fallback = current(web, prefix, aid, headers)
    assert fallback["legacy_compatible"] and not fallback["can_view_history"]
    service.catalogue_writes = True
    initial = current(web, prefix, aid, headers)
    package = stage(web, service, owner, pid, aid, headers, prefix, initial, "# Current", "Current")
    receipt = data(run_apply(web, prefix, aid, headers, initial, prepared_item_ids=[package["item_id"]]))
    active = current(web, prefix, aid, headers)
    assert active["can_view_history"] and active["can_export"] and not active["legacy_compatible"]
    reader = token(service, owner, pid, ["knowledge:read", "knowledge:edit"])
    limited = current(web, prefix, aid, reader)
    assert not limited["can_view_history"] and not limited["can_export"] and not limited["can_import"]

    with service.db() as db:
        old = Analysis(id=uid(), project_id=pid, key="older-draft", name="Older draft", created_by=owner.id)
        db.add(old)
    old_read = current(web, prefix, old.id, headers)
    assert old_read["workspace_generation"] is None
    assert not old_read["editable"] and not old_read["legacy_compatible"]
    unversioned = test_materials.stage(service, owner, manager, pid, old.id, "documents", "# Old", filename="old.md")
    changed = post(web, prefix + "/activate", headers, {
        "analysis_set_id": old.id, "revision_ids": [unversioned["revision_id"]],
    }, old_read["selection_version"])
    assert data(changed, 409)["code"] == "VKS_INVALID_SCOPE"
    assert current(web, prefix, aid, headers)["commit_id"] == receipt["commit_id"]
    with service.db() as db:
        assert db.get(StudioWorkspace, pid).analysis_set_id == aid



def test_inactive_registered_package_can_be_updated_after_workspace_switch(materials):
    from vks_api.versioning.service import capture_workspace

    web, service, owner, _manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid)
    base = current(web, prefix, aid, headers)
    original = stage(web, service, owner, pid, aid, headers, prefix, base, "# Initial", "Guide")
    data(run_apply(web, prefix, aid, headers, base, prepared_item_ids=[original["item_id"]]))

    with service.db() as db:
        other = Analysis(id=uid(), project_id=pid, key="empty-restored-draft", name="Empty draft", created_by=owner.id)
        db.add(other)
        db.flush()
        db.get(StudioWorkspace, pid).analysis_set_id = other.id
        db.flush()
        capture_workspace(service, db, owner.id, pid, kind="restore.project")

    restored = current(web, prefix, other.id, headers)
    [inactive] = restored["packages"]
    assert not inactive["active_revision_id"] and not inactive["can_reactivate"]
    updated = stage(web, service, owner, pid, other.id, headers, prefix, restored, "# Updated", "Guide",
                    target=original["package_id"])
    assert updated["package_id"] == original["package_id"] and updated["status"] == "ready"


def test_preflight_receipts_recheck_visibility_after_reclassification(materials):
    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid, ["knowledge:read", "knowledge:edit", "source:import"])
    actor = service.authenticate(headers["Authorization"].removeprefix("Bearer "), "token")
    before = current(web, prefix, aid, headers)
    upload = _upload(service, actor, pid, b"# Guide\n\nAn audit document.", "guide.md")
    request = {"analysis_set_id": aid, "kind": "documents", "name": "Guide", "stage": True, "artifact_ids": [upload]}
    item = data(post(web, prefix + "/prepare", headers, request, before["selection_version"], "receipt"))
    with service.db() as db:
        db.get(Artifact, item["artifact_id"]).sensitivity = "confidential"
    assert current(web, prefix, aid, headers)["pending_count"] == 0
    for key in ("receipt", "retry-with-new-key"):
        data(post(web, prefix + "/prepare", headers, request, before["selection_version"], key), 404)
    data(post(web, prefix + f'/pending/{item["item_id"]}/recheck', headers,
              {"analysis_set_id": aid}, before["selection_version"]), 404)
    data(run_apply(web, prefix, aid, headers, before, prepared_item_ids=[item["item_id"]]), 404)
    assert current(web, prefix, aid, headers)["commit_id"] == before["commit_id"]


def test_duplicate_upload_is_blocked_during_preflight_and_at_publication(materials, monkeypatch):
    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid)
    before = current(web, prefix, aid, headers)
    actor = service.authenticate(headers["Authorization"].removeprefix("Bearer "), "token")
    upload = _upload(service, actor, pid, b"# One", "guide.md")
    request = {"analysis_set_id": aid, "kind": "documents", "name": "First", "stage": True, "artifact_ids": [upload]}
    first = data(post(web, prefix + "/prepare", headers, request, before["selection_version"]))
    request["name"] = "Alias"
    duplicate = data(post(web, prefix + "/prepare", headers, request, before["selection_version"]), 409)
    assert duplicate["code"] == "VKS_DUPLICATE_MATERIAL"
    # Preserve the state of preparations that can already exist from an older release.
    with monkeypatch.context() as old:
        old.setattr(MaterialService, "_repeat_preparation", lambda *args: None)
        second = data(post(web, prefix + "/prepare", headers, request, before["selection_version"]))
    failure = data(run_apply(web, prefix, aid, headers, before, prepared_item_ids=[
        first["item_id"], second["item_id"],
    ]), 409)
    assert failure["code"] == "VKS_DUPLICATE_MATERIAL"
    after = current(web, prefix, aid, headers)
    assert not after["packages"] and after["pending_count"] == 2 and after["commit_id"] == before["commit_id"]


def test_permanent_clear_survives_project_restore_and_blocks_package_resurrection(materials):
    from vks_api.materials import PurgeMaterials, RestoreMaterialVersion, TrashMaterial
    from vks_api.service import DomainError
    from vks_api.versioning.restore import RestoreService

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Discarded")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    named = manager.checkpoint(owner, pid, aid, "Legacy before clear", uid())
    retained = manager.checkpoint(owner, pid, aid, "Retained legacy version", uid())
    service.catalogue_writes = True
    versions = VersionService(service)
    before = versions.save_workspace(owner, pid, {"analysis_set_id": aid, "name": "Before clear"}, uid())
    test_materials.activate(service, owner, manager, pid, aid, remove=[package["package_id"]])
    disabled = versions.context(owner, pid)
    targets = [{"kind": "package", "target_id": package["package_id"]}, {"kind": "version", "target_id": named["id"]}]
    for target in targets:
        manager.trash(owner, pid, TrashMaterial(analysis_set_id=aid, **target),
                      str(test_materials.selected(service, owner, pid, aid)["selection_version"]), uid())
    expected = str(test_materials.selected(service, owner, pid, aid)["selection_version"])
    manager.purge_trash(owner, pid, PurgeMaterials(analysis_set_id=aid, targets=targets), expected, uid())
    cleared = versions.context(owner, pid)
    restore = RestoreService(versions)
    with pytest.raises(DomainError, match="永久清理"):
        restore.prepare(owner, pid, before["commit_id"], "project", None, cleared["workspace_generation"])
    with pytest.raises(DomainError) as denied:
        manager.restore(owner, pid, RestoreMaterialVersion(analysis_set_id=aid, release_id=named["id"]), expected, uid())
    assert denied.value.code == "VKS_NOT_FOUND"
    with pytest.raises(DomainError, match="永久清理"):
        manager.restore(owner, pid, RestoreMaterialVersion(analysis_set_id=aid, release_id=retained["id"]), expected, uid())
    assert versions.context(owner, pid)["commit_id"] == cleared["commit_id"]
    plan = restore.prepare(owner, pid, disabled["commit_id"], "project", None, cleared["workspace_generation"])
    restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], uid())
    with pytest.raises(DomainError):
        versions.context(owner, pid, release_id=named["id"])
    assert not manager.library(owner, pid, aid, False)["packages"]


def test_storage_reclaims_cancelled_preflight_and_preserves_shared_input(materials, monkeypatch):
    from vks_api.models import Upload
    from vks_api.object_store import ObjectCatalog
    from vks_api.versioning import storage

    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prefix = f"/api/v3/projects/{pid}/materials"
    headers = token(service, owner, pid)
    before = current(web, prefix, aid, headers)
    cancelled = stage(web, service, owner, pid, aid, headers, prefix, before, "# Unique cancelled", "Discard")
    live = stage(web, service, owner, pid, aid, headers, prefix, before, "# Active preparation", "Keep")
    with service.db() as db:
        preparations = [db.get(MaterialPreparation, item["item_id"]) for item in (cancelled, live)]
        uploads = [
            db.scalar(select(Upload).where(Upload.artifact_id == row.input_json["artifact_ids"][0]))
            for row in preparations
        ]
        discarded_hash, shared_hash = [row.sha256 for row in uploads]
        for upload in uploads:
            upload.expires_at = "2000-01-01T00:00:00Z"
    # A separate owner's complete upload with the same hash protects its bytes.
    other_pid = projects[1][0]
    _upload(service, owner, other_pid, b"# Active preparation", "shared.md")
    for item in (cancelled, live):
        data(post(web, prefix + f'/pending/{item["item_id"]}/cancel', headers,
                  {"analysis_set_id": aid}, before["selection_version"]))
    monkeypatch.setattr(storage, "AGE", timedelta())
    monkeypatch.setattr(storage, "QUARANTINE", timedelta())
    service_storage = storage.StorageService(service)
    plan = service_storage.prepare_gc(owner)
    assert plan["objects"] > 0
    service_storage.quarantine(owner, plan["plan_id"], plan["fingerprint"])
    assert service_storage.sweep(owner)["objects"] > 0
    with service.db() as db:
        assert db.get(ObjectCatalog, discarded_hash) is None
        assert service.objects.read(shared_hash, session=db) == b"# Active preparation"
    assert current(web, prefix, aid, headers)["commit_id"] == before["commit_id"]
