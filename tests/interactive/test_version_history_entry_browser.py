"""Exercise the project and object history entrances in the real Studio."""

from os import utime
from random import Random
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from playwright.sync_api import expect, sync_playwright
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.knowledge import KnowledgeService
from vks_api.materials import StudioWorkspace
from vks_api.object_store import ObjectCatalog
from vks_api.versioning.service import VersionService

from tests.interactive import test_business_graphs, test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_native_documents_browser import native_studio, studio_menu_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory


def test_project_and_object_history_return_to_the_original_studio_view(pilot, tmp_path, monkeypatch):
    service, owner = pilot["service"], pilot["owner"]
    pid, aid = pilot["raw"]["project_id"], pilot["aid"]
    saved_release = pilot["scope"]["release_id"]
    service.catalogue_writes = True
    named = VersionService(service).save_named(owner, pid, {"name": "历史入口验收"}, 0, "browser-history")
    catalog = InteractiveKnowledgeService(service).catalog(owner, pid, aid)
    document = next(item for item in catalog["documents"] if item["name"] == "Public sample")
    prototype_id = pilot["page"]["package_key"]

    def route(url, **fields):
        return url + "/#" + urlencode({"project": pid, **fields})

    def assert_origin(page, button, domain, object_id, origin, focus=None):
        history_path = f"/api/v5/projects/{pid}/objects/{object_id}/history"
        with page.expect_response(lambda response: urlsplit(response.url).path == history_path) as history:
            button.click()
        response = history.value
        assert response.status == 200
        assert parse_qs(urlsplit(response.url).query).get("domain") == (["graphs"] if domain == "graphs" else None)
        assert any(item["commit_id"] == named["commit_id"] for item in response.json()["data"]["items"])
        expect(page.get_by_role("heading", name="版本管理", exact=True)).to_be_visible()
        timeline = page.locator(".version-timeline")
        expect(timeline.get_by_role("button", name="工作区基线", exact=False)).to_be_visible()
        current = parse_qs(urlsplit(page.url).fragment)
        assert current["history_domain"] == [domain]
        assert current["history_object"] == [object_id]
        if domain == "documents":
            page.reload()
            expect(timeline.get_by_role("button", name="工作区基线", exact=False)).to_be_visible()
        page.get_by_role("button", name="返回原页面", exact=True).click()
        assert parse_qs(urlsplit(page.url).fragment) == parse_qs(urlsplit(origin).fragment)
        expect(focus if focus is not None else button).to_be_focused()

    with (
        native_studio(pilot["web"].app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 900})
        doc_url = route(url, analysis=aid, view="documents", doc=document["revision_id"], reader="standard")
        page.goto(doc_url)
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        project_nav = page.get_by_role("navigation", name="项目工作区", exact=True)
        management = project_nav.get_by_label("项目管理", exact=True)
        for width in (390, 320):
            page.set_viewport_size({"width": width, "height": 900})
            expect(management).to_be_visible()
            rect = management.bounding_box()
            assert 0 <= rect["x"] < rect["x"] + rect["width"] <= width
        studio_menu_action(page, "版本管理").click()
        expect(page.get_by_role("heading", name="版本管理", exact=True)).to_be_visible()
        page.get_by_role("button", name="返回原页面", exact=True).click()
        expect(management).to_be_focused()
        assert_origin(page, page.get_by_role("button", name="文档历史", exact=True), "documents", document["id"], doc_url)

        page.set_viewport_size({"width": 1280, "height": 900})
        proto_url = route(url, analysis=aid, view="prototype", package=prototype_id)
        page.goto(proto_url)
        iframe = page.locator('iframe[title="原 HTML 原型"]')
        expect(iframe).to_be_visible()
        instance = iframe.element_handle()
        more = page.locator(".prototype-more summary")
        history = page.get_by_role("button", name="原型历史", exact=True)
        expect(history).not_to_be_visible()
        more.click()
        expect(history).to_be_visible()
        assert_origin(page, history, "prototypes", prototype_id, proto_url, focus=more)
        assert iframe.evaluate("(node, original) => node === original", instance)

        graph_url = route(url, release=saved_release, view="business-graph", graph="example", scenario="normal")
        page.goto(graph_url)
        assert_origin(page, page.get_by_role("button", name="图谱历史", exact=True), "graphs", "example", graph_url)

        page.set_viewport_size({"width": 390, "height": 900})
        page.goto(route(url, analysis=aid, view="materials"))
        page.get_by_role("button", name="查看项目版本", exact=True).click()
        expect(page.get_by_role("heading", name="版本管理", exact=True)).to_be_visible()
        page.get_by_role("tab", name="存储与备份").click()
        assert parse_qs(urlsplit(page.url).fragment) == {"project": [pid], "analysis": [aid], "view": ["versions"], "version_tab": ["storage"]}
        expect(page.get_by_role("heading", name="存储与备份", exact=True)).to_be_visible()


def test_storage_tab_keeps_old_links_and_controls_at_all_widths(materials, tmp_path, monkeypatch):
    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    other, _ = projects[1]
    versions = VersionService(service)
    saved = versions.save_named(owner, pid, {"name": "默认阅读版"}, 0, "storage-default")
    versions.set_default(owner, pid, saved["release_id"], "storage-set-default")
    with pytest.raises(RuntimeError, match="lost publish"), service.db() as session:
        receipt = service.objects.put(session, Random(992).randbytes(16 * 1024))
        row = session.get(ObjectCatalog, receipt.hash)
        leftover = service.objects.file_path(row.hash, row.codec, row.storage_generation)
        utime(leftover, (946684800, 946684800))
        raise RuntimeError("lost publish")

    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        workspace_opens = []

        def read_only_workspace(request):
            workspace_opens.append(request.request.url)
            request.fulfill(json={"data": {"analysis_set_id": aid, "selection_version": 1, "editable": False}})

        page.route("**/materials/open", read_only_workspace)
        page.route("**/api/v5/backups", lambda request: request.fulfill(json={"data": {"items": [{
            "id": "fixture-backup", "created_at": "2026-12-01T12:00:00Z", "raw_bytes": 1024, "added_bytes": 256,
        }]}}))
        restore_path = "/api/v5/backups/fixture-backup/restore-plans"
        page.route("**" + restore_path, lambda request: request.fulfill(json={"data": {
            "snapshot_id": "test-snapshot", "manifest_sha256": "a" * 64, "minimum_logical_bytes": 1024,
        }}))
        page.goto(url + f"/#project={pid}&view=storage")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()

        storage = page.get_by_role("region", name="存储与备份", exact=True)
        expect(storage.get_by_role("heading", name="本地空间", exact=True)).to_be_visible()
        sweep = storage.get_by_role("button", name="回收到期对象", exact=True)
        expect(sweep).to_be_disabled()
        storage.get_by_role("button", name="扫描可回收对象", exact=True).click()
        expect(sweep).to_be_enabled()
        with page.expect_response("**/api/v5/storage/gc/sweep") as collected:
            sweep.click()
        assert collected.value.ok and collected.value.json()["data"]["objects"] == 1
        assert not leftover.exists()
        expect(sweep).to_be_disabled()
        tabs = page.get_by_role("tablist", name="版本管理分类")
        expect(tabs.get_by_role("tab")).to_have_text(["历史版本", "最近变更", "版本对比", "存储与备份"])
        expect(tabs.get_by_role("tab", name="存储与备份")).to_have_attribute("aria-selected", "true")
        assert parse_qs(urlsplit(page.url).fragment) == {"project": [pid], "view": ["versions"], "version_tab": ["storage"]}

        navigation = page.get_by_role("navigation", name="项目工作区", exact=True)
        direct_names = ["交互原型", "知识文档", "业务图谱", "工作台"]
        expect(navigation.get_by_role("button")).to_have_text(direct_names)
        for width in (1440, 1024, 736, 390, 320):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), width
            expect(navigation.get_by_role("button", name="业务图谱", exact=True)).to_be_visible()
            workbench = navigation.get_by_role("button", name="知识工作台", exact=True)
            expect(workbench).to_have_count(0)
            expect(navigation.get_by_role("button", name="版本管理", exact=True)).to_have_count(0)
            management = navigation.get_by_label("项目管理", exact=True)
            management.press("Enter")
            expect(navigation.get_by_role("button", name="资料管理", exact=True)).to_be_visible()
            expect(workbench).to_have_count(0)
            expect(navigation.get_by_role("button", name="版本管理", exact=True)).to_be_visible()
            expect(navigation.get_by_role("button", name="知识管理", exact=True)).to_be_visible()
            expect(navigation.get_by_role("button", name="图谱管理", exact=True)).to_have_count(0)
            expect(navigation.get_by_role("button", name="AI 设置", exact=True)).to_be_visible()
            expect(navigation.get_by_role("button", name="存储与备份", exact=True)).to_have_count(0)
            expect(navigation.get_by_role("button", name="版本管理", exact=True)).to_have_attribute("aria-current", "page")
            assert tabs.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            management.press("Escape")
            expect(management).to_be_focused()
            expect(navigation.get_by_role("button", name="存储与备份", exact=True)).to_have_count(0)

        storage.get_by_role("button", name="刷新统计", exact=True).click()
        with page.expect_response(lambda response: urlsplit(response.url).path == restore_path) as planned:
            storage.get_by_role("button", name="查看恢复计划", exact=True).click()
        assert planned.value.ok
        expect(storage.get_by_role("heading", name="恢复到新实例目录", exact=True)).to_be_visible()
        storage.get_by_role("button", name="关闭", exact=True).click()

        with page.expect_response(lambda response: urlsplit(response.url).path == f"/api/v5/projects/{other}/storage/summary"):
            page.get_by_label("当前项目", exact=True).select_option(other)
        assert parse_qs(urlsplit(page.url).fragment) == {"project": [other], "view": ["versions"], "version_tab": ["storage"]}
        page.reload()
        expect(storage.get_by_role("heading", name="本地空间", exact=True)).to_be_visible()
        assert not workspace_opens

        page.unroute("**/materials/open", read_only_workspace)
        tabs.get_by_role("tab", name="存储与备份").press("Home")
        expect(tabs.get_by_role("tab", name="历史版本")).to_be_focused()
        expect(storage).to_have_count(0)
        page.go_back()
        expect(storage.get_by_role("heading", name="存储与备份", exact=True)).to_be_visible()


def test_history_filters_can_reopen_their_shareable_routes(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    pid, aid = projects[0]
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page()
        page.goto(url + f"/#project={pid}&analysis={aid}&view=versions&version_tab=history")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        page.get_by_text("其他类型", exact=True).click()
        filters = page.get_by_role("group", name="其他变更类型")
        for domain, label in (
            ("prototype_points", "原型业务点"),
            ("relations", "关联关系"),
            ("evidence", "证据"),
        ):
            filters.get_by_role("button", name=label).click()
            assert parse_qs(urlsplit(page.url).fragment)["history_domain"] == [domain]
            expect(page.get_by_role("heading", name=label + "历史", exact=True)).to_be_visible()
            page.reload()
            expect(page.get_by_role("heading", name=label + "历史", exact=True)).to_be_visible()


def test_document_history_distinguishes_one_record_from_its_documents(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    staged = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        zip_docs([(f"doc-{index:02}.md", f"# 文档 {index:02}\n\n原文 {index:02}。") for index in range(12)]),
        filename="documents.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [staged])
    versions = VersionService(service)
    record = versions.context(owner, pid)
    assert record.get("parent_id") is None

    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        origin = url + f"/#project={pid}&analysis={aid}&view=versions&version_tab=history&history_domain=documents"
        page.goto(origin)
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        records = page.get_by_role("region", name="版本记录列表")
        expect(records.get_by_text("1 条版本记录", exact=True)).to_be_visible()
        expect(records.get_by_role("button", name="文档 工作区 12 篇", exact=True)).to_be_visible()
        directory = page.get_by_role("region", name="此版本的文档", exact=True)
        expect(directory.get_by_text("12 篇", exact=True)).to_be_visible()
        expect(directory.get_by_role("listitem")).to_have_count(10)
        directory.get_by_role("button", name="下一页", exact=True).click()
        expect(directory.get_by_role("listitem")).to_have_count(2)
        search = directory.get_by_role("searchbox")
        search.fill("doc-11.md")
        expect(directory.get_by_role("listitem")).to_have_count(1)
        directory.get_by_role("listitem").get_by_role("button").click()
        query = parse_qs(urlsplit(page.url).fragment)
        assert query["selected_commit"] == [record["commit_id"]]
        assert query["version_read"] == ["yes"]
        expect(page.get_by_text("原文 11。", exact=True)).to_be_visible()

        page.goto(origin)
        records.get_by_role("button", name="打开工作区文档目录", exact=True).click()
        workspace = page.get_by_role("complementary", name="文档目录", exact=True)
        expect(workspace.get_by_text("所有文档", exact=True)).to_be_visible()
        expect(workspace.locator(".sidebar-title > span")).to_have_text("12")
        fields = parse_qs(urlsplit(page.url).fragment)
        assert fields["view"] == ["documents"]
        assert fields["doc_directory"] == ["all"]
        page.reload()
        expect(workspace.get_by_text("所有文档", exact=True)).to_be_visible()


def test_project_restore_reopens_the_server_selected_workspace_and_keeps_the_origin(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, original_aid = projects[0]
    staged = test_materials.stage(
        service, owner, manager, pid, original_aid, "documents", "# 工作区切换\n\n旧工作区原文。",
    )
    test_materials.activate(service, owner, manager, pid, original_aid, [staged])
    knowledge = InteractiveKnowledgeService(service)
    document = knowledge.catalog(owner, pid, original_aid)["documents"][0]
    versions = VersionService(service)
    versions.save_named(owner, pid, {"name": "原工作区保存版"}, 0, "browser-cross-original")
    copied_aid = KnowledgeService(service).clone(owner, pid, original_aid, "较新工作区", "browser-cross-clone")["id"]
    with service.db() as s:
        workspace = s.get(StudioWorkspace, pid)
        workspace.analysis_set_id = copied_aid
        workspace.row_version += 1
    versions.save_document(
        owner,
        pid,
        document["id"],
        {
            "analysis_set_id": copied_aid,
            "base_revision_id": document["revision_id"],
            "markdown": "# 工作区切换\n\n较新工作区原文。",
            "locked_section_ids": [],
        },
        "1",
        versions.context(owner, pid)["workspace_generation"],
        "browser-cross-edit",
    )
    copied_revision = knowledge.catalog(owner, pid, copied_aid)["documents"][0]["revision_id"]

    def resolved_workspace(response):
        return (
            urlsplit(response.url).path == f"/api/v3/projects/{pid}/materials/open"
            and response.request.method == "POST"
            and not response.request.post_data_json.get("analysis_set_id")
        )

    def assert_route(page, **expected):
        page.wait_for_function(
            """expected => {
                const fields = new URLSearchParams(location.hash.slice(1));
                return Object.entries(expected).every(([name, value]) => fields.get(name) === value);
            }""",
            arg=expected,
        )

    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page()
        origin = {
            "project": pid, "analysis": copied_aid, "view": "documents", "reader": "standard", "doc": copied_revision,
        }
        page.goto(url + "/#" + urlencode(origin))
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        expect(page.get_by_text("较新工作区原文。", exact=True)).to_be_visible()
        studio_menu_action(page, "版本管理").click()
        records = page.get_by_role("region", name="版本记录列表")
        records.get_by_role("button", name="原工作区保存版", exact=False).click()
        page.get_by_role("button", name="恢复到工作区", exact=True).click()
        dialog = page.get_by_role("dialog", name="恢复到工作区")
        with page.expect_response(resolved_workspace) as opened:
            dialog.get_by_role("button", name="确认恢复", exact=True).click()
        assert opened.value.status == 200
        assert opened.value.json()["data"]["analysis_set_id"] == original_aid
        expect(page.get_by_text("工作区已恢复，历史记录已保留。", exact=True)).to_be_visible()
        restored_commit = versions.context(owner, pid)["commit_id"]
        assert_route(page, view="versions", analysis=original_aid, selected_commit=restored_commit, selected_release=None)
        page.get_by_role("button", name="打开恢复后的内容", exact=True).click()
        expect(page.get_by_text("旧工作区原文。", exact=True)).to_be_visible()
        expect(page.get_by_text("较新工作区原文。", exact=True)).to_have_count(0)
        expect(page.get_by_role("button", name="返回原页面", exact=True)).to_be_visible()
        page.get_by_role("button", name="返回当前工作区", exact=True).click()
        assert_route(page, view="documents", analysis=original_aid, release=None)
        expect(page.get_by_text("旧工作区原文。", exact=True)).to_be_visible()
        page.go_back()
        page.get_by_role("button", name="返回原页面", exact=True).click()
        assert_route(page, **origin)
        expect(page.get_by_text("较新工作区原文。", exact=True)).to_be_visible()
    with service.db() as s:
        assert s.get(StudioWorkspace, pid).analysis_set_id == original_aid
