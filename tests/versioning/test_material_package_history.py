"""Check package scoped history and restore through the deployed API paths."""

from vks_api.versioning.models import ProjectCommit
from vks_api.versioning.service import VersionService
from vks_api.versioning.state_tree import StateTree

from tests.interactive import test_materials as fixture
from tests.versioning.test_version_api import data

materials = fixture.materials


def test_package_history_restore_and_current_ownership(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    original = "# Guide A\n\n## Clause\n\nOld chapter."
    a = fixture.stage(service, owner, manager, pid, aid, "documents", original, name="Same name", filename="a.md")
    b = fixture.stage(service, owner, manager, pid, aid, "documents", "# Guide B\n\nOriginal B.", name="Same name", filename="b.md")
    preview = fixture.stage(service, owner, manager, pid, aid, "prototype", "<title>Standalone prototype</title>")
    fixture.activate(service, owner, manager, pid, aid, [a, b, preview])
    versions = VersionService(service)
    first = versions.context(owner, pid)
    docs = {entry["path"]: entry for entry in fixture.selected(service, owner, pid, aid)["documents"]}

    def edit(path, text, expected, key):
        doc = docs[path]
        return versions.save_document(owner, pid, doc["id"], {
            "analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": text,
            "locked_section_ids": [],
        }, "1", expected, key)["commit"]

    changed_a = edit("a.md", original.replace("Old chapter", "Edited A"), first["workspace_generation"], "edit-a")
    current = edit("b.md", "# Guide B\n\nUnpublished B edit.", changed_a["workspace_generation"], "edit-b")
    base = f"/api/v5/projects/{pid}"
    token = service.create_token(owner, pid, {"name": "Editor", "scopes": [
        "knowledge:read", "knowledge:edit", "source:read", "trace:read",
    ]})["token"]
    headers = {"Authorization": f"Bearer {token}"}
    package = a["package_id"]
    history = base + "/objects/" + package + "/history"
    latest = data(web.get(history, headers=headers, params={"domain": "document_packages", "limit": 1}))
    assert latest["package_name"] == "Same name"
    assert [entry["commit_id"] for entry in latest["items"]] == [changed_a["commit_id"]]
    assert latest["items"][0]["before_ref"] == latest["items"][0]["after_ref"]
    earlier = data(web.get(history, headers=headers, params={
        "domain": "document_packages", "before": latest["next_before"],
    }))
    assert [entry["commit_id"] for entry in earlier["items"]] == [first["commit_id"]]
    diff = data(web.post(base + "/comparisons", headers=headers, json={
        "from_commit": first["commit_id"], "to_commit": current["commit_id"], "package_id": package,
    }))
    assert docs["a.md"]["id"] in {row["stable_id"] for row in diff["items"]}
    assert docs["b.md"]["id"] not in {row["stable_id"] for row in diff["items"]}
    assert any(row["entity_type"] == "section" for row in diff["items"])
    content = data(web.get(base + "/documents", headers=headers, params={"commit_id": first["commit_id"], "package_id": package}))
    assert [doc["stable_id"] for doc in content] == [docs["a.md"]["id"]]
    assert versions.context(owner, pid)["commit_id"] == current["commit_id"]

    payload = {"commit_id": first["commit_id"], "scope_kind": "document_package", "target_id": package}
    plan = data(web.post(base + "/restore-plans", headers={
        **headers, "If-Match": str(current["workspace_generation"]),
    }, json=payload))
    assert plan["scope_kind"] == "document_package" and not plan["no_op"]
    apply = base + f"/restore-plans/{plan['plan_id']}/apply"
    apply_headers = {**headers, "Idempotency-Key": "restore-a"}
    confirmation = {"fingerprint": plan["fingerprint"]}
    result = data(web.post(apply, headers=apply_headers, json=confirmation))
    assert result["workspace_generation"] == current["workspace_generation"] + 1
    assert data(web.post(apply, headers=apply_headers, json=confirmation)) == result
    assert versions.document(owner, pid, docs["a.md"]["id"], commit_id=result["commit_id"])["markdown"] == original
    assert "Unpublished B edit." in versions.document(owner, pid, docs["b.md"]["id"], commit_id=result["commit_id"])["markdown"]
    assert "Edited A" in versions.document(owner, pid, docs["a.md"]["id"], commit_id=changed_a["commit_id"])["markdown"]
    with service.db() as s:
        tree = StateTree(service.objects, s)
        old = s.get(ProjectCommit, current["commit_id"]).root_hash
        new = s.get(ProjectCommit, result["commit_id"]).root_hash
        assert all(change.stable_id != docs["b.md"]["id"] for change in tree.compare(pid, old, new))
        assert tree.find(pid, old, "entities", preview["package_id"]) == tree.find(pid, new, "entities", preview["package_id"])
    noop = data(web.post(base + "/restore-plans", headers={
        **headers, "If-Match": str(result["workspace_generation"]),
    }, json=payload))
    assert noop["no_op"] and noop["changes"] == {}

    limited = service.create_token(owner, pid, {"name": "Reader", "scopes": ["knowledge:read"]})["token"]
    data(web.get(history, params={"domain": "document_packages"}, headers={"Authorization": f"Bearer {limited}"}), 403)
    other = base.replace(pid, projects[1][0]) + f"/objects/{package}/history"
    data(web.get(other, params={"domain": "document_packages"}, headers=headers), 404)


def test_membership_restore_is_atomic_and_rejects_stale_plans(materials, monkeypatch):
    import pytest
    from vks_api.service import DomainError
    from vks_api.versioning.restore import RestoreService

    from tests.interactive.test_document_navigation import zip_docs

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    a = fixture.stage(service, owner, manager, pid, aid, "documents", zip_docs([
        ("keep.md", "# Keep\n\nOriginal text."),
        ("removed.md", "# Removed later\n\nOriginal member."),
    ]), filename="pack.zip")
    fixture.activate(service, owner, manager, pid, aid, [a])
    versions = VersionService(service)
    old = versions.context(owner, pid)
    a2 = fixture.stage(service, owner, manager, pid, aid, "documents", zip_docs([
        ("keep.md", "# Keep\n\nRevised text."),
        ("added.md", "# Added later\n\nNew member."),
    ]), package_id=a["package_id"], filename="pack.zip")
    fixture.activate(service, owner, manager, pid, aid, [a2])
    contender = versions.context(owner, pid)
    restore = RestoreService(versions)
    expired = restore.prepare(owner, pid, old["commit_id"], "document_package", a["package_id"],
                              contender["workspace_generation"])
    b = fixture.stage(service, owner, manager, pid, aid, "documents", "# Another pack\n\nOutside state.", filename="b.md")
    fixture.activate(service, owner, manager, pid, aid, [b])
    current = versions.context(owner, pid)
    with pytest.raises(DomainError) as stale:
        restore.apply(owner, pid, expired["plan_id"], expired["fingerprint"], "stale")
    assert stale.value.code == "VKS_VERSION_CONFLICT"
    plan = restore.prepare(owner, pid, old["commit_id"], "document_package", a["package_id"],
                           current["workspace_generation"])
    assert all(plan["affected_members"][key] for key in ("added", "removed", "modified"))

    apply = restore._apply_changes
    with monkeypatch.context() as patch:
        def fail_after_rows(*args, **kwargs):
            apply(*args, **kwargs)
            raise RuntimeError("fault after selection changes")
        patch.setattr(restore, "_apply_changes", fail_after_rows)
        with pytest.raises(RuntimeError, match="fault after selection changes"):
            restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "retry")
    assert versions.context(owner, pid)["commit_id"] == current["commit_id"]
    assert {doc["path"] for doc in fixture.selected(service, owner, pid, aid)["documents"]} == {"keep.md", "added.md", "b.md"}

    restored = restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "retry")
    assert restored["workspace_generation"] == current["workspace_generation"] + 1
    assert {doc["path"] for doc in fixture.selected(service, owner, pid, aid)["documents"]} == {"keep.md", "removed.md", "b.md"}


def test_named_package_history_and_legacy_version_recycle_keep_original_ids(materials):
    from vks_api.materials import PurgeMaterials, TrashMaterial

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    staged = fixture.stage(service, owner, manager, pid, aid, "documents", "# Original\n\nFrozen.", filename="original.md")
    fixture.activate(service, owner, manager, pid, aid, [staged])
    old = manager.checkpoint(owner, pid, aid, "Old release", "old-release")
    service.catalogue_writes = True
    versions = VersionService(service)
    named_a = versions.save_named(owner, pid, {"name": "First name"}, 0, "first-name")
    named_b = versions.save_named(owner, pid, {"name": "Second name"}, 1, "second-name")
    token = service.create_token(owner, pid, {"name": "Version editor", "scopes": [
        "knowledge:read", "knowledge:edit", "source:read", "trace:read",
    ]})["token"]
    headers = {"Authorization": f"Bearer {token}"}
    base = f"/api/v5/projects/{pid}"
    history = base + "/objects/" + staged["package_id"] + "/history"
    query = {"domain": "document_packages", "named": "true"}
    all_named = data(web.get(history, params=query, headers=headers))
    assert {item["release_id"] for item in all_named["items"]} == {old["id"], named_a["release_id"], named_b["release_id"]}
    assert all(item["item_kind"] == "release" for item in all_named["items"])
    old_diff = data(web.post(base + "/comparisons", headers=headers, json={
        "from_release": old["id"], "to_release": named_b["release_id"], "package_id": staged["package_id"],
    }))
    assert old_diff["algorithm"] == "legacy-selection-v1" and old_diff["total"] == 0

    trashed = base + "/versions/trash"
    mutation = base + "/versions/" + old["id"] + "/trash"
    data(web.post(mutation, headers={**headers, "Idempotency-Key": "trash-old"}, json={"deleted": True}))
    assert [row["release_id"] for row in data(web.get(trashed, headers=headers))["items"]] == [old["id"]]
    assert {item["release_id"] for item in data(web.get(history, params=query, headers=headers))["items"]} == {
        named_a["release_id"], named_b["release_id"]
    }
    assert data(web.get(base + "/versioning/context", params={"release_id": old["id"]}, headers=headers))["release_id"] == old["id"]
    assert data(web.post(mutation, headers={**headers, "Idempotency-Key": "restore-old"},
                         json={"deleted": False}))["id"] == old["id"]
    assert not data(web.get(trashed, headers=headers))["items"]

    # Existing purged markers remain authoritative after rebuilding the
    # version lists. The API never presents them as recoverable.
    current = fixture.selected(service, owner, pid, aid)["selection_version"]
    manager.trash(owner, pid, TrashMaterial(analysis_set_id=aid, kind="version", target_id=old["id"]), str(current), "trash-again")
    manager.purge_trash(owner, pid, PurgeMaterials(
        analysis_set_id=aid, targets=[{"kind": "version", "target_id": old["id"]}],
    ), str(current), "purge-old")
    assert not data(web.get(trashed, headers=headers))["items"]
    data(web.post(mutation, headers={**headers, "Idempotency-Key": "restore-purged"}, json={"deleted": False}), 404)


def test_package_restore_blocks_cross_package_bindings(materials):
    import pytest
    from vks_api.models import Relation, uid
    from vks_api.service import DomainError
    from vks_api.versioning.restore import RestoreService
    from vks_api.versioning.service import capture_workspace

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    a = fixture.stage(service, owner, manager, pid, aid, "documents", "# A\n\nOld text.", filename="a.md")
    b = fixture.stage(service, owner, manager, pid, aid, "documents", "# B\n\nOther text.", filename="b.md")
    fixture.activate(service, owner, manager, pid, aid, [a, b])
    versions = VersionService(service)
    initial = versions.context(owner, pid)
    docs = {entry["path"]: entry for entry in fixture.selected(service, owner, pid, aid)["documents"]}
    edit = versions.save_document(owner, pid, docs["a.md"]["id"], {
        "analysis_set_id": aid, "base_revision_id": docs["a.md"]["revision_id"],
        "markdown": "# A\n\nEdited text.", "locked_section_ids": [],
    }, "1", initial["workspace_generation"], "edit-a")
    relation_id = uid()
    with service.db() as s:
        s.add(Relation(id=relation_id, project_id=pid, analysis_set_id=aid, relation_type="documents",
                       from_revision_id=docs["b.md"]["revision_id"], to_revision_id=edit["revision_id"]))
        s.flush()
        current = capture_workspace(service, s, owner.id, pid, kind="relation.add")
    restore = RestoreService(versions)
    with pytest.raises(DomainError, match="包外引用或关联") as rejected:
        restore.prepare(owner, pid, initial["commit_id"], "document_package", a["package_id"], current["workspace_generation"])
    assert rejected.value.code == "VKS_DEPENDENCY_CONFLICT"
    assert versions.context(owner, pid)["commit_id"] == current["commit_id"]

    # The historic content is still independently readable after disabling a
    # package. A local restore must not silently perform a re-add operation.
    fixture.activate(service, owner, manager, pid, aid, remove=[a["package_id"]])
    disabled = versions.context(owner, pid, package_id=a["package_id"])
    assert disabled["active_document_package"] is False
    with pytest.raises(DomainError, match="均处于启用状态"):
        restore.prepare(owner, pid, initial["commit_id"], "document_package", a["package_id"], disabled["workspace_generation"])
    assert versions.document(owner, pid, docs["a.md"]["id"], commit_id=initial["commit_id"])["markdown"].endswith("Old text.")
