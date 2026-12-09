"""Exercise exact background export through the Studio HTTP and worker entry points."""

from datetime import UTC, datetime
from io import BytesIO

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select
from vks_api import readonly_export
from vks_api.document_presentation import PresentationInput, PresentationService
from vks_api.knowledge_views import ViewWrite, archive_view, save_view
from vks_api.materials import MaterialService
from vks_api.models import Analysis, Artifact, Credential, Job, Release, Revision
from vks_api.object_store import ObjectCatalog
from vks_api.versioning.models import ProjectCommit
from vks_api.versioning.service import VersionService
from vks_api.versioning.storage import StorageService
from vks_connect.library import decode_envelope, read_library
from vks_connect.local_embeddings import DIMENSIONS

from tests.interactive import test_business_graph_authoring, test_business_graphs, test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.versioning.test_version_api import data

materials = test_materials.materials
pilot = test_business_graphs.pilot


def accepted(response):
    assert response.status_code == 202, response.text
    return response.json()["data"]


def login(web):
    return data(web.post("/api/v1/auth/login", json={"username": "owner", "password": "owner"}))["csrf_token"]


def queue(web, endpoint, selector, key, csrf, **options):
    return web.post(
        endpoint,
        json={**selector, "local_vectors": False, **options},
        headers={"Idempotency-Key": key, "X-CSRF-Token": csrf},
    )


def business_count(service):
    with service.Session() as s:
        return tuple(s.scalar(select(func.count()).select_from(model)) for model in (Analysis, Release, ProjectCommit, Revision))


def job_output(web, service, pid, job):
    service.process_job(job["id"])
    status = data(web.get(f"/api/v1/jobs/{job['id']}?project_id={pid}"))
    assert status["state"] == "succeeded", status
    download = web.get(status["result"]["download_url"])
    assert download.status_code == 200, download.text
    assert int(download.headers["x-vks-file-size"]) == len(download.content)
    payload = decode_envelope(download.content)[1]
    return payload, status["result"]


@pytest.mark.parametrize(("choice", "reader"), [
    ("project", "handbook"), ("standard", "standard"), ("handbook", "handbook"), ("original", "original"),
])
def test_export_document_presentation_previews_the_same_scope_as_the_worker(materials, choice, reader):
    web, service, owner, manager, projects = materials
    service.catalogue_writes = True
    pid, aid = projects[0]
    plain = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Plain rule\n\nMarkdown rule.")
    native = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        '<h1 id="top">HTML rule</h1><p>Original body.</p>', filename="rule.html",
    )
    test_materials.activate(service, owner, manager, pid, aid, [plain, native])
    settings = PresentationService(service)
    current = settings.get(owner, pid, aid)
    settings.update(owner, pid, PresentationInput(analysis_set_id=aid, mode="handbook"),
                    str(current["selection_version"]), "handbook-for-export")
    csrf = login(web)
    base = f"/api/v5/projects/{pid}/exports"
    context = data(web.get(base + "/context"))
    assert context["document_mode"] == "handbook"
    selector = {"commit_id": context["commit_id"]}
    options = {"document_mode": choice, "modules": ["documents"]}
    estimated = data(web.post(base + "/preview", json={**selector, **options}, headers={"X-CSRF-Token": csrf}))
    assert estimated["documents"] == {
        "mode": reader,
        "original_documents": int(reader == "original"),
        "fallback_documents": int(reader == "original"),
        "fallback_titles": ["Plain rule"] if reader == "original" else [],
    }
    job = accepted(queue(web, base, selector, "export-document-mode", csrf, **options))
    payload, _ = job_output(web, service, pid, job)
    assert payload["reader_mode"] == reader
    assert len(payload["documents"]) == 2
    assert sum(bool(doc.get("native")) for doc in payload["documents"]) == estimated["documents"]["original_documents"]


def test_fixed_current_export_survives_head_advance_and_reclaims_only_expired_output(materials):
    web, service, owner, manager, projects = materials
    service.catalogue_writes = True
    pid, aid = projects[0]
    other, _ = projects[1]
    p, d = test_materials.install(service, owner, manager, pid, aid)
    test_materials.bind(service, owner, pid, aid, p)
    csrf = login(web)
    base = f"/api/v5/projects/{pid}/exports"
    original = business_count(service)
    choice = data(web.get(base + "/context"))
    assert choice["current"] and choice["root_hash"] and choice["can_include_source"]
    selector = {"commit_id": choice["commit_id"]}
    job = accepted(queue(web, base, selector, "fixed-head", csrf, include_source=True))
    assert accepted(queue(web, base, selector, "fixed-head", csrf, include_source=True)) == job
    assert queue(web, base, selector, "fixed-head", csrf).status_code == 409
    assert queue(web, base, {**selector, "release_id": "bad"}, "broken-scope", csrf).status_code == 422
    assert queue(web, f"/api/v5/projects/{other}/exports", selector, "other-project", csrf).status_code == 404
    assert business_count(service) == original

    pending = test_materials.stage(service, owner, manager, pid, aid, "documents", "# NEW VERSION", package_id=d["package_id"])
    test_materials.activate(service, owner, manager, pid, aid, [pending])
    assert data(web.get(base + "/context"))["commit_id"] != choice["commit_id"]
    storage = StorageService(service)
    assert storage.prepare_retention(owner, pid, [choice["commit_id"]])["protected_count"] == 1

    baseline = business_count(service)
    payload, result = job_output(web, service, pid, job)
    assert business_count(service) == baseline
    assert payload["snapshot"]["commit_id"] == choice["commit_id"]
    assert payload["snapshot"]["root_hash"] == choice["root_hash"]
    assert "删除前检查引用" in payload["documents"][0]["markdown"]
    assert "NEW VERSION" not in payload["documents"][0]["markdown"]
    assert "新增收费项" in payload["prototypes"][0]["html"] and payload["bindings"]
    assert payload["provenance"]["options"] == {
        "include_source": True, "document_mode": "project", "local_vectors": False,
    }
    assert result["source"]["commit_id"] == choice["commit_id"]
    assert result["composition"] == {"prototype": 1, "documents": 1, "graphs": 0}
    assert data(web.get(base))["items"][0]["modules"] is None
    assert storage.prepare_retention(owner, pid, [choice["commit_id"]])["protected_count"] == 1
    past = datetime(2000, 1, 1, tzinfo=UTC).isoformat()
    with service.db() as s:
        s.get(ObjectCatalog, result["object_key"]).created_at = past
    assert storage.prepare_gc(owner)["objects"] == 0
    with service.db() as s:
        row = s.get(Job, job["id"])
        row.result_json = {**row.result_json, "download_until": past}
    assert web.get(result["download_url"]).status_code == 410
    queued = accepted(queue(web, base, selector, "cancel-fixed-head", csrf))
    assert storage.prepare_retention(owner, pid, [choice["commit_id"]])["protected_count"] == 1
    assert service.cancel_job(owner, queued["id"])["state"] == "cancelled"
    assert choice["commit_id"] in storage.prepare_retention(owner, pid, [choice["commit_id"]])["commit_ids"]
    plan = storage.prepare_gc(owner)
    assert plan["objects"] == 1
    storage.quarantine(owner, plan["plan_id"], plan["fingerprint"])
    with service.db() as s:
        s.get(ObjectCatalog, result["object_key"]).quarantined_at = past
    assert storage.sweep(owner)["objects"] == 1
    assert business_count(service) == baseline


def test_fixed_named_and_legacy_use_exact_views_and_local_vectors(materials, monkeypatch, tmp_path):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    test_materials.install(service, owner, manager, pid, aid)
    view = save_view(service, owner, pid, ViewWrite(
        name="收费条目视图", visibility="project", definition={"query": "收费项"},
    ), "view-export")
    refs = [{"view_id": view["view_id"], "row_version": view["row_version"]}]
    legacy = manager.checkpoint(owner, pid, aid, "旧固定成品", "legacy-export", saved_views=refs)
    csrf = login(web)
    base = f"/api/v5/projects/{pid}/exports"
    compat = data(web.get(base + "/context"))
    assert not compat["current"] and compat["release_id"] == legacy["id"] and compat["warnings"]
    service.catalogue_writes = True
    versions = VersionService(service)
    named = versions.save_workspace(owner, pid, {"name": "固定成品", "analysis_set_id": aid, "saved_views": refs}, "saved")
    archive_view(service, owner, pid, view["view_id"], view["row_version"], "archive-export")
    progress = []

    class Encoder:
        @staticmethod
        def passage_chunks(title, content):
            progress.append((title, content))
            return [[1]]

        @staticmethod
        def run(rows):
            values = np.zeros((len(rows), DIMENSIONS), dtype=np.float32)
            values[:, 0] = 1
            return values

    monkeypatch.setattr(readonly_export, "encoder", lambda _: Encoder())
    before = business_count(service)
    for i, rid in enumerate((legacy["id"], named["release_id"])):
        job = accepted(queue(web, base, {"release_id": rid}, f"named-{i}", csrf, local_vectors=True))
        payload, result = job_output(web, service, pid, job)
        assert result["source"]["release_id"] == rid
        assert payload["local_rag"]["chunks"]
        assert payload["knowledge_views"]["items"][0]["name"] == "收费条目视图"
        assert payload["snapshot"]["id"] == rid
        path = tmp_path / f"fixed-{i}.html"
        path.write_bytes(web.get(result["download_url"]).content)
        assert read_library(path)[0].snapshot_id == rid
    assert progress and business_count(service) == before


def test_revoked_export_credential_cannot_publish_or_download(materials):
    web, service, owner, manager, projects = materials
    service.catalogue_writes = True
    pid, aid = projects[0]
    test_materials.install(service, owner, manager, pid, aid)
    base = f"/api/v5/projects/{pid}/exports"
    login(web)
    choice = data(web.get(base + "/context"))
    token = service.create_token(owner, pid, {"name": "fixed-export", "scopes": [
        "knowledge:read", "knowledge:export", "source:read", "trace:read",
    ]})
    headers = {"Authorization": "Bearer " + token["token"]}

    def start(client, key):
        return accepted(client.post(
            base, json={"commit_id": choice["commit_id"], "include_source": True, "local_vectors": False},
            headers={**headers, "Idempotency-Key": key},
        ))

    # Do not let the owner cookie authorize the bearer-token client's calls.
    with TestClient(web.app) as client:
        finished = start(client, "before-revoke")
        service.process_job(finished["id"])
        outcome = data(client.get(f"/api/v1/jobs/{finished['id']}", headers=headers))
        assert client.get(outcome["result"]["download_url"], headers=headers).status_code == 200
        pending = start(client, "after-revoke")
        actor = service.authenticate(token["token"], "token")
        with service.db() as s:
            s.scalar(select(Credential).where(Credential.actor_id == actor.id, Credential.kind == "token")).revoked = True
        assert client.get(outcome["result"]["download_url"], headers=headers).status_code == 401
    service.process_job(pending["id"])
    with service.Session() as s:
        row = s.get(Job, pending["id"])
        assert row.state == "failed"
        assert "download_url" not in row.result_json


def test_running_export_rechecks_artifact_policy_before_installing_result(materials, monkeypatch):
    from vks_api.models import Artifact

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    _, documents = test_materials.install(service, owner, manager, pid, aid)
    fixed = manager.checkpoint(owner, pid, aid, "Policy audit", "export-policy-audit")
    service.catalogue_writes = True
    token = service.create_token(owner, pid, {"name": "ordinary export", "scopes": ["knowledge:read", "knowledge:export"]})
    header = {"Authorization": "Bearer " + token["token"], "Idempotency-Key": "policy-during-run"}
    write = readonly_export._write_library

    def revise_policy(target, payload, *, verify=None):
        write(target, payload, verify=verify)
        with service.db() as s:
            s.get(Artifact, documents["artifact_id"]).sensitivity = "confidential"

    monkeypatch.setattr(readonly_export, "_write_library", revise_policy)
    with TestClient(web.app) as client:
        job = accepted(client.post(
            f"/api/v5/projects/{pid}/exports", json={"release_id": fixed["id"], "local_vectors": False}, headers=header,
        ))
        service.process_job(job["id"])
        failed = data(client.get(f"/api/v1/jobs/{job['id']}", headers=header))
    assert failed["state"] == "failed"
    assert failed["error"]["code"] == "VKS_FORBIDDEN"
    assert not failed.get("result")
    assert not list((service.objects.directory / ".staging").glob("object-*"))


@pytest.mark.parametrize("modules", [None, ["graphs"], ["documents"], ["prototype"]])
def test_fixed_export_uses_archived_graph_instead_of_mutable_side_file(pilot, modules):
    raw = pilot["raw"]
    pid, aid = raw["project_id"], pilot["aid"]
    service, owner, web = pilot["service"], pilot["owner"], pilot["web"]
    service.catalogue_writes = True
    named = VersionService(service).save_workspace(
        owner, pid, {"name": "Pinned graph and evidence", "analysis_set_id": aid}, "pinned-graph-export",
    )
    csrf = login(web)
    base = f"/api/v5/projects/{pid}/exports"
    job = accepted(queue(web, base, {"release_id": named["release_id"]}, "graph-exact", csrf,
                         **({"modules": modules} if modules else {})))
    test_business_graphs.private_json(pilot["path"], {**raw, "title": "A newer side file"})
    payload, _ = job_output(web, service, pid, job)
    if modules:
        assert payload["provenance"]["options"]["modules"] == modules
        assert bool(payload["prototypes"]) == ("prototype" in modules)
        assert bool(payload["documents"]) == ("documents" in modules)
        assert not payload["bindings"]
        assert not payload.get("local_rag")
        if "documents" not in modules:
            assert not payload["native_documents"]
            assert not payload.get("document_embeds")
            assert not payload.get("document_references")
            assert not payload.get("knowledge_views")
        if "graphs" not in modules:
            assert not payload.get("business_graphs")
            return
    [graph] = payload["business_graphs"]
    assert graph["title"] == raw["title"]
    if modules:
        assert set(graph["menu"]) == {"label"}
        assert all(not scene["evidence"] for scene in graph["scenarios"])
        assert all(not module["prototype_refs"] for scene in graph["scenarios"] for module in scene["modules"])
    else:
        assert graph["menu"]["route"] == "/"
        assert len(graph["scenarios"][0]["evidence"]) > 0


def graph_source_documents():
    png = BytesIO()
    Image.new("RGB", (2, 2), color="red").save(png, "PNG")
    return zip_docs([
        ("public.md", "# Public sample\n\nThe example. ![Historical image][picture] [^note]\n\n"
         "## Definitions\n\n[picture]: assets/picture.png\n\n[^note]: Historical footnote.\n\n"
         "[unused]: assets/unused.png\n\nAn unrelated sentence must stay out."),
        ("assets/picture.png", png.getvalue()),
        ("assets/unused.png", png.getvalue()),
    ]), "documents.zip"


@pytest.mark.parametrize("replace_document", [False, True])
@pytest.mark.parametrize("pilot", [graph_source_documents()], indirect=True, ids=["reference-definitions"])
def test_export_reads_a_graph_authored_on_another_named_version(pilot, replace_document):
    raw = pilot["raw"]
    pid, aid = raw["project_id"], pilot["aid"]
    service, owner, web = pilot["service"], pilot["owner"], pilot["web"]
    service.catalogue_writes = True
    pilot["path"].unlink()
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": raw["menu"], "source_release_id": raw["release_id"]}],
    })
    versions = VersionService(service)
    source = versions.save_workspace(owner, pid, {"name": "Graph source", "analysis_set_id": aid}, "graph-source")
    headers = test_business_graph_authoring.writer(pilot)
    authoring = test_business_graph_authoring.authoring(pilot, headers, source["release_id"])
    authored = {
        **raw, "release_id": source["release_id"], "menu": authoring["menu"],
        "manifest_sha256": authoring["manifest_sha256"], "title": "Graph authored on a named version",
    }
    saved = test_business_graph_authoring.save(pilot, headers, authoring, authored)
    assert saved.is_success, saved.text
    public = next(ref for ref in raw["evidence"] if ref["key"] == "public")
    legacy_document, legacy_section = public["document_revision_id"], public["section_revision_id"]
    if replace_document:
        with service.Session() as s:
            package_id = s.get(Revision, legacy_document).metadata_json["material_package_id"]
            original_content = s.get(Revision, legacy_section).content
        manager = MaterialService(service)
        replacement = test_materials.stage(
            service, owner, manager, pid, aid, "documents", "# Public sample\n\nA newer example.",
            package_id=package_id, filename="public.md",
        )
        test_materials.activate(service, owner, manager, pid, aid, [replacement])
    target = versions.save_workspace(owner, pid, {"name": "Export target", "analysis_set_id": aid}, "export-target")
    csrf = login(web)
    base = f"/api/v5/projects/{pid}/exports"
    selector = {"release_id": target["release_id"]}
    preview = data(web.post(base + "/preview", json=selector, headers={"X-CSRF-Token": csrf}))
    assert preview["graphs"] == 1
    assert preview["historical_sections"] == int(replace_document)
    assert not preview["warnings"]
    job = accepted(queue(web, base, selector, "export-named-graph", csrf))
    payload, result = job_output(web, service, pid, job)
    [graph] = payload["business_graphs"]
    assert graph["title"] == authored["title"]
    assert payload["snapshot"]["id"] == target["release_id"]
    direct = web.get(base + "/readonly", params={"release_id": target["release_id"]})
    assert direct.is_success, direct.text
    assert decode_envelope(direct.content)[1]["business_graphs"] == payload["business_graphs"]
    if replace_document:
        [archived] = payload["graph_evidence_sections"]
        assert (archived["document_revision_id"], archived["section_revision_id"]) == (legacy_document, legacy_section)
        assert archived["content"] == original_content
        assert archived["reference_source"] == "[picture]: assets/picture.png\n\n[^note]: Historical footnote."
        assert set(archived["images"]) == {"assets/picture.png"}
        assert archived["images"]["assets/picture.png"].startswith("data:image/png;base64,")
        assert all(section["id"] != legacy_section for doc in payload["documents"] for section in doc["sections"])
        assert any("A newer example." in doc["markdown"] for doc in payload["documents"])
        assert legacy_section not in payload["chatgpt_plan"]["section_ids"]
        assert result["composition"]["graphs"] == preview["graphs"]

        graph_only = data(web.post(base + "/preview", json={**selector, "modules": ["graphs"]},
                                   headers={"X-CSRF-Token": csrf}))
        assert graph_only["graphs"] == 1
        assert graph_only["historical_sections"] == 0
        graphs_job = accepted(queue(web, base, selector, "graph-only-with-history", csrf, modules=["graphs"]))
        graphs_payload, _ = job_output(web, service, pid, graphs_job)
        assert not graphs_payload.get("graph_evidence_sections")
        assert all(not scene["evidence"] for scene in graphs_payload["business_graphs"][0]["scenarios"])

        # A source permission change applies even after the old revision is no longer in the main catalog.
        with service.db() as s:
            artifact_id = s.get(Revision, legacy_section).artifact_id
            s.get(Artifact, artifact_id).kind = "source"
        restricted = data(web.post(base + "/preview", json=selector, headers={"X-CSRF-Token": csrf}))
        assert restricted["graphs"] == restricted["historical_sections"] == 0
        assert web.get(result["download_url"]).status_code == 403


def test_export_history_paginates_and_removes_only_its_own_retention_reference(materials):
    web, service, owner, manager, projects = materials
    service.catalogue_writes = True
    pid, aid = projects[0]
    test_materials.install(service, owner, manager, pid, aid)
    csrf = login(web)
    base = f"/api/v5/projects/{pid}/exports"
    selector = {"commit_id": data(web.get(base + "/context"))["commit_id"]}
    assert queue(web, base, selector, "no-modules", csrf, modules=[]).status_code == 422
    assert queue(web, base, selector, "dupes", csrf, modules=["documents", "documents"]).status_code == 422

    outputs = []
    for key in ("history-one", "history-two"):
        receipt = accepted(queue(web, base, selector, key, csrf, modules=["documents"]))
        outputs.append((receipt, job_output(web, service, pid, receipt)[1]))
    (first, a), (second, b) = outputs
    assert a["object_key"] == b["object_key"]
    past = datetime(2000, 1, 1, tzinfo=UTC).isoformat()
    with service.db() as s:
        item = s.get(Job, first["id"])
        # Simulate an existing successful readonly_html job from the older endpoint.
        item.input_json = {key: value for key, value in item.input_json.items()
                           if key not in {"_fixed_library", "modules"}}
        item.result_json = {key: value for key, value in item.result_json.items() if key != "download_until"}
        s.get(ObjectCatalog, a["object_key"]).created_at = past
    history = data(web.get(base + "?limit=1"))
    assert history["next_before"] == second["id"]
    assert history["items"][0]["modules"] == ["documents"]
    assert history["items"][0]["download_until"]
    remove = web.delete(base + "/" + second["id"], headers={"X-CSRF-Token": csrf})
    assert data(remove)["id"] == second["id"]
    assert data(web.delete(base + "/" + second["id"], headers={"X-CSRF-Token": csrf})) == data(remove)
    assert web.get(b["download_url"]).status_code == 410
    assert web.get(a["download_url"]).status_code == 200
    assert StorageService(service).prepare_gc(owner)["objects"] == 0
    paged = data(web.get(base + "?before=" + second["id"]))
    assert [(item["id"], item["modules"]) for item in paged["items"]] == [(first["id"], None)]
    assert data(web.delete(base + "/" + first["id"], headers={"X-CSRF-Token": csrf}))["id"] == first["id"]
    assert web.get(a["download_url"]).status_code == 410
    assert data(web.get(base))["items"] == []
    assert StorageService(service).prepare_gc(owner)["objects"] >= 1


def test_download_does_not_hold_writer_lock_and_survives_expiry(materials, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from vks_api.service import Service

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    test_materials.install(service, owner, manager, pid, aid)
    csrf = login(web)
    base = f"/api/v5/projects/{pid}/exports"
    context = data(web.get(base + "/context"))
    job = accepted(queue(web, base, {"commit_id": context["commit_id"]}, "slow-file", csrf))
    service.process_job(job["id"])
    result = data(web.get(f"/api/v1/jobs/{job['id']}?project_id={pid}"))["result"]
    started, proceed = Event(), Event()
    read = service.objects.iter_bytes

    def slow_read(key, **kwargs):
        if key == result["object_key"] and not proceed.is_set():
            started.set()
            assert proceed.wait(10), "Download held the writer lock"
        yield from read(key, **kwargs)

    monkeypatch.setattr(service.objects, "iter_bytes", slow_read)
    peer = Service(service.data_dir, service.engine.url.render_as_string(hide_password=False))

    def modify_while_reading():
        peer.create_project(owner, {"key": "concurrent-download", "name": "Concurrent"}, "concurrent-download")
        with peer.db() as db:
            row = db.get(Job, job["id"])
            row.result_json = {**row.result_json, "download_until": "2000-01-01T00:00:00Z"}
        assert StorageService(peer).prepare_gc(owner)["active_lease"]

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(web.get, result["download_url"])
            try:
                assert started.wait(10)
                pool.submit(modify_while_reading).result(timeout=5)
            finally:
                proceed.set()
            response = pending.result(timeout=10)
        assert response.status_code == 200
        assert int(response.headers["Content-Length"]) == len(response.content)
        assert decode_envelope(response.content)[1]["snapshot"]["commit_id"] == context["commit_id"]
        assert web.get(result["download_url"]).status_code == 410
        assert not StorageService(peer).prepare_gc(owner)["active_lease"]
    finally:
        peer.engine.dispose()
