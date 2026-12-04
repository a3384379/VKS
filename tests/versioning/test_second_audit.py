"""Exercise second-audit gaps through version, storage and material APIs."""

from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from os import utime
from pathlib import Path
from random import Random
import subprocess
import sys
from zipfile import ZipFile

from PIL import Image
from sqlalchemy import func, select
from vks_api.knowledge_views import ViewWrite, archive_view, save_view
from vks_api.materials import ActivateMaterials, PrepareMaterial
from vks_api.object_store import ObjectCatalog
from vks_api.versioning.service import VersionService
from vks_api.versioning.storage import StorageService, protected_read
from vks_connect.library import Library, decode_envelope

from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.versioning.test_post_merge_audit import stage_document
from tests.versioning.test_version_api import data

materials = test_materials.materials


def test_staging_gc_honors_live_writer_and_read_lease(materials):
    _, service, owner, _, _ = materials
    storage = StorageService(service)
    raw = Random(37).randbytes(512 * 1024)
    script = """
import io, os, sys
sys.path.insert(0, sys.argv[2])
from vks_api.object_store import ObjectStore
from vks_api.service import Service
service = Service(sys.argv[1])
with ObjectStore(sys.argv[1]).prepare(io.BytesIO(b"X" * 524288)) as prepared:
    if sys.argv[3] == "install":
        with service.db() as session:
            service.objects.install(session, prepared)
            os._exit(0)
    os._exit(0)
"""
    api = Path(__file__).resolve().parents[2] / "services/api"
    for phase in ("prepare", "install"):
        subprocess.run([sys.executable, "-c", script, str(service.data_dir), str(api), phase], check=True, timeout=15)
    staging = service.objects.directory / ".staging"
    abandoned = list(staging.iterdir())
    assert len(abandoned) == 2
    old = datetime(2000, 1, 1, tzinfo=UTC).timestamp()

    def age(directory):
        for path in [directory, *directory.iterdir()]:
            utime(path, (old, old))

    for directory in abandoned:
        age(directory)
    digest = sha256(b"X" * 524288).hexdigest()
    [failed_install] = (service.objects.directory / "sha256" / digest[:2]).glob(digest[2:] + ".*")
    utime(failed_install, (old, old))
    with service.objects.prepare(BytesIO(raw)) as prepared:
        active = prepared.path.parent
        age(active)
        plan = storage.prepare_gc(owner)
        assert plan["staging_directories"] == 2 and plan["staging_bytes"] >= 1024 * 1024
        assert plan["orphan_objects"] == 1
        with protected_read(service, kind="backup"):
            assert storage.prepare_gc(owner)["staging_directories"] == 0
            assert storage.sweep(owner)["objects"] == 0
        assert storage.sweep(owner)["encoded_bytes_removed"] == plan["staging_bytes"] + plan["orphan_encoded_bytes"]
        assert not any(path.exists() for path in [*abandoned, failed_install]) and prepared.path.is_file()
        with service.db() as session:
            receipt = service.objects.install(session, prepared)
        assert service.objects.read(receipt.hash) == raw
    assert not list(staging.iterdir())


def test_material_update_accounts_for_three_distinct_transactions(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    original = BytesIO()
    with ZipFile(original, "w") as archive:
        archive.writestr("index.html", "<title>原型版本</title><img src='independent.png'>")
        archive.writestr("independent.png", Random(58).randbytes(128 * 1024))
    body = original.getvalue()

    def total_bytes():
        with service.db() as session:
            return session.scalar(select(func.coalesce(func.sum(ObjectCatalog.stored_size), 0)))

    upload_args = {
        "filename": "prototype.zip", "size_bytes": len(body), "sha256": sha256(body).hexdigest(),
        "media_type": "application/zip",
    }
    initial = total_bytes()
    upload = service.create_upload(owner, pid, upload_args)
    result = service.put_upload(owner, pid, upload["upload_session_id"], body)
    assert result["new_stored_bytes"] == total_bytes() - initial > 0
    assert service.put_upload(owner, pid, upload["upload_session_id"], body) == result
    repeat = service.create_upload(owner, pid, upload_args)
    assert service.put_upload(owner, pid, repeat["upload_session_id"], body)["new_stored_bytes"] == 0
    expected = test_materials.selected(service, owner, pid, aid)["selection_version"]
    form = PrepareMaterial(analysis_set_id=aid, kind="prototype", name="原型", artifact_ids=[upload["artifact_id"]])
    before = total_bytes()
    preparation = manager.prepare(owner, pid, form, expected, "audit-prepare")
    prepared = preparation["storage_write"]
    assert prepared["upload_bytes"] == result["new_stored_bytes"]
    assert prepared["prepare_bytes"] == total_bytes() - before
    before = total_bytes()
    activation = ActivateMaterials(
        analysis_set_id=aid, revision_ids=[preparation["revision_id"]], prepared=True, preparation_keys=["audit-prepare"],
    )
    outcome = manager.activate(owner, pid, activation, str(expected), "audit-activate")
    written = outcome["storage_write"]
    assert written["activation_bytes"] == total_bytes() - before
    assert written["upload_bytes"] + written["prepare_bytes"] + written["activation_bytes"] == total_bytes() - initial
    assert manager.activate(owner, pid, activation, str(expected), "audit-activate") == outcome
    [record] = manager.history(owner, pid, aid)["updates"]
    assert all(record[key] == amount for key, amount in written.items())
    token = service.create_token(owner, pid, {"name": "reading only", "scopes": ["knowledge:read"]})["token"]
    assert not manager.history(service.authenticate(token, "token"), pid, aid)["updates"]
    expected = test_materials.selected(service, owner, pid, aid)["selection_version"]
    retained_package = activation.model_copy(update={"prepared": False})
    repeated_activation = manager.activate(owner, pid, retained_package, str(expected), "different-activation")
    assert repeated_activation["storage_write"]["upload_bytes"] == repeated_activation["storage_write"]["prepare_bytes"] == 0


def test_named_state_export_preserves_archived_shared_view(materials, tmp_path):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    doc = stage_document(service, owner, manager, pid, aid, "# 原版标题\n\n旧原文\n\n## 唯一节标题\n\n第二节原文")
    view = save_view(service, owner, pid, ViewWrite(name="共享固定视图", visibility="project", definition={
        "query": "原版标题",
    }), "fixed-shared")
    refs = [{"view_id": view["view_id"], "row_version": view["row_version"]}]
    legacy = manager.checkpoint(owner, pid, aid, "旧固定视图", "legacy-view", saved_views=refs)
    service.catalogue_writes = True
    versions = VersionService(service)
    current = versions.save_workspace(owner, pid, {"name": "5.0 固定视图", "analysis_set_id": aid, "saved_views": refs}, "new-view")
    changed = save_view(service, owner, pid, ViewWrite(
        view_id=view["view_id"], row_version=view["row_version"], name="已修改视图", visibility="project",
        definition={"query": "找不到的词"},
    ), "modify-shared")
    archive_view(service, owner, pid, view["view_id"], changed["row_version"], "archive-shared")
    token = service.create_token(owner, pid, {"name": "export", "scopes": [
        "knowledge:read", "knowledge:export", "source:read", "trace:read",
    ]})["token"]
    headers = {"Authorization": f"Bearer {token}"}
    path = tmp_path / "isolated.html"
    endpoint = f"/api/v5/projects/{pid}/exports/readonly"
    for rid in (legacy["id"], current["release_id"]):
        response = web.get(endpoint, params={"release_id": rid}, headers=headers)
        assert response.status_code == 200, response.text
        _, payload = decode_envelope(response.content)
        library = Library(path, "f" * 64, payload)
        [fixed] = library.workbench.view_list()["items"]
        assert fixed["view_id"] == view["view_id"] and fixed["name"] == "共享固定视图"
        assert fixed["definition"]["scope"] == {"mode": "frozen", "release_id": rid}
        selected = library.workbench.selection(view_id=view["view_id"], view_row_version=view["row_version"])
        assert len(selected[0]) == 1 and payload["documents"][0]["id"] == doc["revision_id"]
        assert "第二节原文" in payload["documents"][0]["markdown"]
    response = web.get(endpoint, params={"commit_id": current["commit_id"]}, headers=headers)
    assert response.status_code == 200, response.text
    _, payload = decode_envelope(response.content)
    assert not Library(path, "f" * 64, payload).workbench.view_list()["items"]


def test_fixed_chapter_and_relative_image_keep_exact_revision_past_million_chars(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    versioning = VersionService(service)
    heading = "唯二章验收定位"
    first = "# 长手册\n\n" + ("0123456789" * 101_480)
    chapter = f"## {heading}\n\nA 版规则 ![原图](img.png)\n"
    original = first + "\n\n" + chapter

    def png(color):
        output = BytesIO()
        Image.new("RGB", (1, 1), color).save(output, format="PNG")
        return output.getvalue()

    red, blue = png("red"), png("blue")

    def install(markdown, image, package=None):
        bundle = zip_docs([("guide.md", markdown), ("img.png", image)])
        staged = test_materials.stage(
            service, owner, manager, pid, aid, "documents", bundle, package, filename="long-guide.zip",
        )
        test_materials.activate(service, owner, manager, pid, aid, [staged])
        return staged["package_id"]

    package = install(original, red)
    old = versioning.save_workspace(owner, pid, {"analysis_set_id": aid, "name": "长手册 A"}, "long-a")
    install(original.replace("A 版规则", "B 版规则"), blue, package)
    new = versioning.save_workspace(owner, pid, {"analysis_set_id": aid, "name": "长手册 B"}, "long-b")
    token = service.create_token(owner, pid, {"name": "fixed reader", "scopes": ["knowledge:read", "source:read", "trace:read"]})["token"]
    headers = {"Authorization": f"Bearer {token}"}
    endpoint = f"/api/v5/projects/{pid}"
    scope = {"release_id": old["release_id"]}
    hits = data(web.get(endpoint + "/search", params={**scope, "query": heading}, headers=headers))["items"]
    hit = next(row for row in hits if row["kind"] == "section")
    document = f"{endpoint}/documents/{hit['document_id']}"
    exact = data(web.get(document + "/excerpt", params={**scope, "section_revision_id": hit["revision_id"]}, headers=headers))
    assert exact["section_revision_id"] == hit["revision_id"] and exact["document_revision_id"] == hit["document_revision_id"]
    assert exact["markdown"].strip() == chapter.strip()
    assert web.get(document + "/excerpt", params={
        "release_id": new["release_id"], "section_revision_id": hit["revision_id"],
    }, headers=headers).status_code == 404
    offset, pieces = 0, []
    while offset is not None:
        page = data(web.get(document + "/excerpt", params={**scope, "offset": offset, "max_chars": 24000}, headers=headers))
        assert page["offset"] == offset and page["total_chars"] == len(original)
        assert page["document_revision_id"] == exact["document_revision_id"]
        pieces.append(page["markdown"])
        offset = page["next_offset"]
    assert sha256("".join(pieces).encode()).digest() == sha256(original.encode()).digest()
    old_image = web.get(document + "/attachments", params={
        **scope, "path": "img.png", "document_revision_id": hit["document_revision_id"],
    }, headers=headers)
    assert old_image.status_code == 200 and old_image.content == red
    new_image = web.get(document + "/attachments", params={"release_id": new["release_id"], "path": "img.png"}, headers=headers)
    assert new_image.status_code == 200 and new_image.content == blue
