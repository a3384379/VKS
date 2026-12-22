"""Exercise graph adoption, immutable named reads, and isolated object restoration."""

from types import SimpleNamespace

from vks_api import business_graph_generation
from vks_api.reading import ReadingService
from vks_api.service import DomainError
from vks_api.versioning.backup import Restic
from vks_api.versioning.models import BackupRecord
from vks_api.versioning.restore import RestoreService
from vks_api.versioning.service import VersionService
from vks_api.versioning.state_tree import StateTree

from tests.interactive import test_business_graph_authoring as authoring
from tests.interactive import test_business_graphs
from tests.versioning.test_fixed_library_export import accepted, data, job_output, login, queue

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot


def test_graph_snapshot_reuses_selections_and_loads_relations_on_demand(pilot, monkeypatch):
    service, owner = pilot["service"], pilot["owner"]
    pid, aid = pilot["raw"]["project_id"], pilot["aid"]
    saved = VersionService(service).save_workspace(owner, pid, {"name": "Saved graph scope", "analysis_set_id": aid}, "scope")
    reading = ReadingService(service)
    reads = []
    original = StateTree.records

    def counted(tree, project, root, collection):
        reads.append(collection)
        yield from original(tree, project, root, collection)

    monkeypatch.setattr(StateTree, "records", counted)
    for _ in range(2):
        with reading.db() as session:
            analysis, release = reading.baseline(session, owner, pid, release_id=saved["release_id"], graph=True)
            selected, _ = reading.selections(session, analysis, release)
            assert selected
            assert reads == ["entities"]

    with reading.db() as session:
        _, release = reading.baseline(session, owner, pid, release_id=saved["release_id"], graph=True)
        assert reading.index(session, release).selections == selected
    assert reads == ["entities", "relations"]


def test_graph_adoption_keeps_old_roots_and_restores_one_revision(pilot, monkeypatch):
    raw = pilot["raw"]
    pid, aid = raw["project_id"], pilot["aid"]
    service, owner, web = pilot["service"], pilot["owner"], pilot["web"]
    service.catalogue_writes = True
    versions = VersionService(service)
    base = f"/api/v5/projects/{pid}"
    source = raw["release_id"]
    pilot["path"].unlink()
    before = versions.save_workspace(owner, pid, {"name": "Before adoption", "analysis_set_id": aid}, "before")
    test_business_graphs.private_json(pilot["path"], raw)
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1,
        "project_id": pid,
        "menus": [{"graph_key": "example", "menu": raw["menu"], "source_release_id": source}],
    })

    csrf = login(web)
    preview = data(web.get(base + "/graphs/adoption"))
    assert preview["eligible"] == 1 and not preview["skipped"]
    assert preview["eligible_graph_keys"] == ["example"]
    request = {"fingerprint": preview["fingerprint"]}
    headers = {"X-CSRF-Token": csrf, "Idempotency-Key": "adopt-graph"}
    adopted = data(web.post(base + "/graphs/adoption", json=request, headers=headers))
    assert adopted["adopted"] == 1
    assert data(web.post(base + "/graphs/adoption", json=request, headers=headers)) == adopted
    assert not data(web.get(base + "/graphs", params={"release_id": before["release_id"]}))["items"]
    prefix = pilot["prefix"]
    archives = []
    read_archive = business_graph_generation.read_graph_object

    def observe_archive(objects, session, release, graph_key, revision_id, payload_hash, *, catalog_row=None):
        archives.append((graph_key, catalog_row is not None and catalog_row.hash == payload_hash))
        return read_archive(objects, session, release, graph_key, revision_id, payload_hash, catalog_row=catalog_row)

    with monkeypatch.context() as patch:
        patch.setattr(business_graph_generation, "read_graph_object", observe_archive)
        [draft_module] = data(web.get(prefix + "/gaps/overview", params={"analysis_set_id": aid}))["modules"]
    assert archives == [("example", True)]
    assert "release_id" not in draft_module and "release_no" not in draft_module
    assert draft_module["source_release_id"] == source

    saved = versions.save_workspace(owner, pid, {"name": "With graph", "analysis_set_id": aid}, "with-graph")
    assert saved["commit_id"] == adopted["commit_id"]
    graph_scope = {"release_id": saved["release_id"]}
    [frozen] = data(web.get(base + "/graphs", params=graph_scope))["items"]
    [module] = data(web.get(prefix + "/gaps/overview", params=graph_scope))["modules"]
    assert module["has_graph"] and module["release_id"] == saved["release_id"]
    assert module["source_release_id"] == source
    assert frozen["title"] == raw["title"]
    assert data(web.get(prefix + "/example", params=graph_scope))["title"] == raw["title"]
    assert data(web.get(prefix + "/example/scenarios/normal", params=graph_scope))["steps"]

    writer = authoring.writer(pilot)
    pinned = authoring.authoring(pilot, writer, saved["release_id"])
    assert pinned["graph"]["release_id"] == saved["release_id"]
    assert pinned["graph"]["manifest_sha256"] == pinned["manifest_sha256"]
    assert pinned["graph"]["title"] == raw["title"]
    editable = authoring.authoring(pilot, writer, source)
    changed = {**editable["graph"], "title": "Newly applied graph"}
    assert authoring.save(pilot, writer, editable, changed).is_success
    old = authoring.authoring(pilot, writer, saved["release_id"])
    assert old.pop("save_blockers") == [old["write_conflict"]]
    assert "新快照" in old.pop("write_conflict")
    assert old == pinned
    assert authoring.save(pilot, writer, pinned, {**pinned["graph"], "title": "Stale"}).status_code == 412
    current = versions.context(owner, pid)
    head = current["commit_id"]
    assert head != adopted["commit_id"]
    assert data(web.get(prefix + "/example", params={"analysis_set_id": aid}))["title"] == changed["title"]
    assert data(web.get(prefix + "/example", params=graph_scope))["title"] == raw["title"]
    diff = versions.compare(owner, pid, adopted["commit_id"], head, domain="graphs")
    assert [(item["stable_id"], item["change_kind"]) for item in diff["items"]] == [("example", "modified")]
    history = data(web.get(base + "/objects/example/history", params={"domain": "graphs"}))
    assert history["items"][0]["commit_id"] == head

    restore = RestoreService(versions)
    plan = restore.prepare(owner, pid, adopted["commit_id"], "graph", "example", current["workspace_generation"])
    assert plan["changes"] == {"graphs": 1}
    receipt = restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "restore-one-graph")
    assert receipt["restore_source_id"] == adopted["commit_id"]
    assert data(web.get(prefix + "/example", params={"analysis_set_id": aid}))["title"] == raw["title"]
    [modified] = data(web.get(base + "/graphs", params={"commit_id": head}))["items"]
    assert modified["title"] == changed["title"]

    original_items = StateTree.items

    def without_graph_scan(tree, project, root, collection):
        assert collection != "graphs"
        yield from original_items(tree, project, root, collection)

    with monkeypatch.context() as scoped:
        scoped.setattr(StateTree, "items", without_graph_scan)
        assert data(web.get(base + "/graphs", params={"commit_id": head, "graph_id": "example"}))["items"] == [modified]
        assert data(web.get(base + "/graphs", params={**graph_scope, "graph_id": "example"}))["items"] == [frozen]
        assert data(web.get(base + "/graphs", params={**graph_scope, "graph_id": "absent"}))["items"] == []

    job = accepted(queue(web, base + "/exports", graph_scope, "adopted-graph-export", csrf, modules=["graphs"]))
    payload, _ = job_output(web, service, pid, job)
    assert [graph["title"] for graph in payload["business_graphs"]] == [raw["title"]]


def test_graph_adoption_checks_the_latest_backup_manifest_for_owner_only(pilot, monkeypatch):
    service, owner, web = pilot["service"], pilot["owner"], pilot["web"]
    pid, aid = pilot["raw"]["project_id"], pilot["aid"]
    pilot["path"].unlink()
    VersionService(service).save_workspace(owner, pid, {"name": "Preflight", "analysis_set_id": aid}, "preflight")
    csrf = login(web)
    path = f"/api/v5/projects/{pid}/graphs/adoption"
    query = {"verify_backup": "true"}
    assert data(web.get(path, params=query))["backup_verification"] == {"status": "no_backup"}

    job = accepted(web.post("/api/v5/backups", json={"project_id": pid}, headers={
        "X-CSRF-Token": csrf, "Idempotency-Key": "adoption-backup",
    }))
    snapshot_id, expected_sha256 = "a" * 64, "b" * 64
    with service.db() as s:
        record = BackupRecord(job_id=job["id"], instance_id=service.owner_id, snapshot_id=snapshot_id,
                              manifest_sha256=expected_sha256, database_kind="sqlite", raw_bytes=1,
                              added_bytes=1, object_count=1)
        s.add(record)
        s.flush()
        stamp = record.created_at

    checked = []

    def verify(snapshot, digest):
        checked.append((snapshot, digest))
        if digest != expected_sha256:
            raise DomainError("VKS_BACKUP_FAILED", "备份清单摘要不匹配", 409)

    monkeypatch.setattr(Restic, "from_service", lambda _: SimpleNamespace(verify_manifest=verify))
    assert "backup_verification" not in data(web.get(path))
    editor = authoring.writer(pilot)
    assert data(web.get(path, params=query, headers=editor))["backup_verification"] == {"status": "owner_only"}
    assert not checked
    valid = web.get(path, params=query)
    assert valid.headers["Cache-Control"] == "no-store"
    assert data(valid)["backup_verification"] == {"status": "verified", "created_at": stamp}
    assert checked == [(snapshot_id, expected_sha256)]
    with service.db() as s:
        s.get(BackupRecord, record.id).manifest_sha256 = "c" * 64
    assert data(web.get(path, params=query))["backup_verification"] == {"status": "failed", "created_at": stamp}


def test_graph_directory_adopts_and_keeps_working_scope(pilot, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    raw = pilot["raw"]
    pid, aid = raw["project_id"], pilot["aid"]
    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    service.catalogue_writes = True
    pilot["path"].unlink()
    VersionService(service).save_workspace(owner, pid, {"name": "Before adoption", "analysis_set_id": aid}, "before")
    test_business_graphs.private_json(pilot["path"], raw)
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1,
        "project_id": pid,
        "menus": [{"graph_key": "example", "menu": raw["menu"], "source_release_id": raw["release_id"]}],
    })
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium_path(pw), headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps&graph_diagnostic=1")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            region = page.get_by_role("region", name="图谱管理", exact=True)
            adoption = region.get_by_role("region", name="接入版本管理", exact=True)
            adoption.get_by_role("button", name="预检并接入版本管理", exact=True).click()
            expect(adoption.get_by_text("可接入 1 张，待核对 0 张。", exact=True)).to_be_visible()
            expect(adoption.get_by_text("尚无已登记的实例备份。", exact=True)).to_be_visible()
            adoption.get_by_text("查看接入范围", exact=True).click()
            expect(adoption.get_by_role("listitem").filter(has_text=raw["menu"]["label"])).to_be_visible()
            gaps = region.get_by_role("region", name="资料缺口", exact=True)
            open_preview = gaps.get_by_role("button", name=f"查看{raw['menu']['label']}图谱", exact=True)
            expect(open_preview).to_be_visible()
            pending = []
            overview_pattern = "**/business-graphs/gaps/overview?*"

            def delay_gap_overview(route):
                if "construction=true" not in route.request.url:
                    route.continue_()
                else:
                    pending.append(route)

            page.route(overview_pattern, delay_gap_overview)
            try:
                with page.expect_request(
                    lambda request: "/gaps/overview?" in request.url and "summary=true" in request.url and "construction=true" in request.url
                ):
                    adoption.get_by_role("button", name="接入并保存记录", exact=True).click()
                expect(adoption).to_have_count(0)
                expect(gaps.get_by_text("正在读取模块图谱…", exact=True)).to_be_visible()
                expect(open_preview).to_have_count(0)
                assert len(pending) == 1
            finally:
                for refresh in pending:
                    refresh.continue_()
                page.unroute(overview_pattern)
            expect(gaps.get_by_role("list", name="资料缺口业务分组")).not_to_contain_text(raw["release_id"])
            expect(region.get_by_role("combobox", name="图谱版本", exact=True)).to_have_count(0)
            open_preview.click()
            preview = page.get_by_role("dialog", name=f"{raw['title']} · 图谱预览", exact=True)
            expect(preview.locator(".business-graph-canvas-pane")).to_be_visible()
            assert "view=links" in page.url
            preview.get_by_role("button", name="打开完整图谱", exact=True).click()
            expect(page.get_by_role("heading", name=raw["title"], exact=True)).to_be_visible()
            assert f"analysis={aid}" in page.url and "release=" not in page.url
            expect(page.locator(".business-graph-title")).to_contain_text("当前工作区")
            expect(page.locator("header.topbar")).not_to_contain_text("知识快照（只读）")
            for size in (390, 1440):
                page.set_viewport_size({"width": size, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        finally:
            browser.close()
