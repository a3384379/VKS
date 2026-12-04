"""The browser reaches only an already-authorized, project-local watcher."""

from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright

from packages.collector.agent import AgentClient, LocalCollectorAgent, authorize_profile
from packages.collector.directory_watch import DirectoryWatch
from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import login, native_studio, studio_menu_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_studio_directory_watch_controls_exact_project_profile(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    pid, aid = projects[0]
    private_store = tmp_path / ".vks" / "collector"
    folder = tmp_path / "授权本机来源"
    folder.mkdir()
    monkeypatch.setenv("VKS_COLLECTOR_DATA_DIR", str(private_store))
    with native_studio(web.app, tmp_path, monkeypatch) as url:
        profile = authorize_profile(
            root=folder, provider="directory", project_id=pid, project_key="material-0",
            source_key="authorized-source", base_url=url, analysis_set_id=aid, consent=True,
        )
        watch = DirectoryWatch(LocalCollectorAgent(private_store), profile, None)
        try:
            with (
                sync_playwright() as playwright,
                playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
            ):
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                login(page, url, pid, aid)
                studio_menu_action(page, "资料管理").click()
                panel = page.get_by_role("region", name="本机目录同步")
                panel.get_by_role("button", name="本机目录同步").click()
                expect(panel).to_contain_text("authorized-source")
                assert str(folder) not in panel.inner_text()
                panel.get_by_role("button", name="暂停监听").click()
                expect(panel).to_contain_text("本机连接器已收到操作。")
                assert watch.scan_once()["state"] == "paused"
                expect(panel.get_by_role("button", name="继续监听")).to_be_visible()
                panel.get_by_role("button", name="继续监听").click()
                expect(panel).to_contain_text("本机连接器已收到操作。")
                assert watch.scan_once()["state"] == "pending"
        finally:
            watch.close()


def test_workbench_shows_setup_then_real_directory_sync_on_desktop_and_mobile(materials, tmp_path, monkeypatch):
    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    private_store = tmp_path / ".vks" / "collector"
    folder = tmp_path / "授权本机来源"
    folder.mkdir()
    (folder / "rules.md").write_text("# Workflow\n\nA synthetic directory-sync passage.", encoding="utf-8")
    monkeypatch.setenv("VKS_COLLECTOR_DATA_DIR", str(private_store))
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        login(page, url, pid, aid)
        page.get_by_role("button", name="知识工作台", exact=True).click()
        page.get_by_role("navigation", name="知识工作台功能").get_by_role("button", name="目录同步").click()
        panel = page.get_by_role("region", name="本机目录同步")
        expect(panel.get_by_role("heading", name="目录同步", exact=True)).to_be_visible()
        expect(panel.get_by_role("heading", name="连接本机目录")).to_be_visible()
        expect(panel.get_by_role("region", name="采集器连接信息")).to_contain_text(aid)
        with page.expect_download() as download:
            panel.get_by_role("link", name="下载本机采集器").click()
        with ZipFile(download.value.path()) as archive:
            assert "start-windows.cmd" in archive.namelist()
            assert "packages/collector/agent_gui.py" in archive.namelist()

        def check_layout(state):
            for width in (1440, 390):
                page.set_viewport_size({"width": width, "height": 900})
                expect(panel.get_by_role("heading", name="目录同步", exact=True)).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
                page.screenshot(path=tmp_path / f"directory-{state}-{width}.png")

        check_layout("empty")
        profile = authorize_profile(
            root=folder, provider="directory", project_id=pid, project_key="material-0",
            source_key="product-handbook", base_url=url, analysis_set_id=aid, consent=True,
        )
        token = service.create_token(owner, pid, {
            "name": "Test collector", "scopes": ["knowledge:read", "source:read", "source:import"],
        })["token"]
        client = AgentClient(profile.base_url, token)
        watch = DirectoryWatch(LocalCollectorAgent(private_store), profile, client)
        try:
            entry = panel.get_by_role("article", name="product-handbook")
            expect(entry).to_contain_text("尚未同步")
            assert str(folder) not in panel.inner_text()
            entry.get_by_role("button", name="立即扫描").press("Enter")
            expect(panel).to_contain_text("本机连接器已收到操作。")
            job = watch.scan_once()
            assert job["state"] == "queued"
            service.process_job(job["job_id"])
            assert watch.scan_once(force=True)["state"] == "succeeded"
            expect(entry).to_contain_text("同步完成")
            success = service.get_job(owner, job["job_id"], pid)["updated_at"]
            last_sync = entry.get_by_text("上次同步", exact=True).locator("..").locator("time")
            expect(last_sync).to_have_attribute("datetime", success)
            expect(entry.get_by_label("最近文件变化")).to_contain_text("新增1")
            check_layout("connected")
            entry.get_by_role("button", name="暂停监听").click()
            expect(panel).to_contain_text("本机连接器已收到操作。")
            assert watch.scan_once()["state"] == "paused"
            expect(entry.get_by_role("button", name="继续监听")).to_be_visible()
            expect(last_sync).to_have_attribute("datetime", success)
            assert not errors
        finally:
            watch.close()
            client.close()
