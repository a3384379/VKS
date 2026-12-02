"""The browser reaches only an already-authorized, project-local watcher."""

from playwright.sync_api import expect, sync_playwright

from packages.collector.agent import LocalCollectorAgent, authorize_profile
from packages.collector.directory_watch import DirectoryWatch
from tests.interactive.test_materials import materials  # noqa: F401
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path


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
            with sync_playwright() as playwright:
                with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    login(page, url, pid, aid)
                    page.get_by_role("button", name="资料管理", exact=True).click()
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
