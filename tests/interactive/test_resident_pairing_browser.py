import httpx
from playwright.sync_api import expect, sync_playwright

from packages.collector.pairing import redeem
from packages.collector.resident_watch import Watch
from tests.interactive import test_materials, test_resident_sync
from tests.interactive.test_native_documents import source_handbook
from tests.interactive.test_native_documents_browser import login, native_studio, studio_menu_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_resident_pairing_stays_separate_from_browser_grants(materials, tmp_path, monkeypatch):
    monkeypatch.setenv("VKS_RESIDENT_SYNC", "1")
    monkeypatch.setenv("VKS_COLLECTOR_ORIGIN", "https://device.example.test")
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", source_handbook(), filename="book.html")
    test_materials.activate(service, owner, manager, pid, aid, [item])
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        login(page, url, pid, aid)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        panel.get_by_text("添加来源").click()
        panel.get_by_label("来源名称").fill("Windows 资料")
        panel.get_by_label("检查方式").select_option("daily")
        panel.get_by_text("保存来源").click()
        panel.get_by_text("自动同步", exact=True).click()
        pair = panel.get_by_role("button", name="生成配对码")
        expect(pair).to_be_visible()
        panel.get_by_role("button", name="设备与记录", exact=True).click()
        expect(pair).to_be_visible()
        page.once("dialog", lambda d: d.accept())
        pair.click()
        field = panel.get_by_label("Windows 一次性配对码")
        expect(field).to_be_visible()
        code = field.input_value()
        assert code.startswith("VKS1|device.example.test|") and "vks_device_" not in code
        assert not page.evaluate(
            "token=>JSON.stringify(localStorage).includes(token)||JSON.stringify(sessionStorage).includes(token)", code
        )
        panel.get_by_role("button", name="完成", exact=True).click()
        expect(field).to_have_count(0)
        path = tmp_path / "book.html"
        path.write_bytes(source_handbook())
        transport = httpx.MockTransport(
            lambda r: web.post(r.url.path, headers={**r.headers, "host": "testserver"}, content=r.content)
        )
        info = redeem(code, path, reader=lambda p, _: p.read_bytes(), transport=transport)
        client = test_resident_sync.connect(web, info["source_id"], info["token"])
        client.heartbeat()
        panel.get_by_role("button", name="设备与记录", exact=True).click()
        panel.get_by_role("button", name="自动同步", exact=True).click()
        expect(panel.get_by_role("heading", name="Windows 常驻采集")).to_be_visible()
        expect(panel.get_by_role("button", name="选择 HTML 手册")).to_have_count(0)
        expect(panel.get_by_label("检查方式")).to_have_value("daily")
        # Simulate an offline reader update without any Markdown changes.
        watch = Watch(client, path, "handbook", tmp_path / "device", lambda _: None, reader=lambda p, _: p.read_bytes())
        monkeypatch.setattr(watch.stop_batch, "wait", lambda _: False)
        try:
            for suffix in (b"", b"<!-- updated offline reader -->"):
                path.write_bytes(source_handbook() + suffix)
                watch.scan()
                watch.tick()
            panel.get_by_role("button", name="设备与记录", exact=True).click()
            panel.get_by_role("button", name="自动同步", exact=True).click()
            panel.get_by_role("button", name="更新 HTML 原件").click()
            expect(panel.get_by_role("button", name="原件待更新")).to_be_disabled()
            assert client.heartbeat()["request_original"]
            watch.tick()
            assert not client.heartbeat()["request_original"]
            with service.db() as db:
                row = db.get(test_resident_sync.SyncSource, info["source_id"])
                assert row.history[0]["mode"] == "original" and not row.state["original_pending"]
                assert row.settings["schedule"] == "daily" and row.state["resident"]
        finally:
            client.close()
        panel.get_by_role("button", name="暂停", exact=True).click()
        expect(panel.get_by_role("button", name="恢复", exact=True)).to_be_visible()


def test_browser_transfer_offers_code_alongside_installer(materials, tmp_path, monkeypatch):
    from uuid import uuid4
    from vks_api.material_sync import MaterialSync, SyncCommand

    monkeypatch.setenv("VKS_RESIDENT_SYNC", "1")
    monkeypatch.setenv("VKS_COLLECTOR_ORIGIN", "https://device.example.test")
    monkeypatch.setenv("VKS_COLLECTOR_INSTALLER", str(tmp_path / "setup.exe"))
    monkeypatch.setenv("VKS_COLLECTOR_SHA256", "a" * 64)
    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    sid, _ = test_resident_sync.bind(materials, "handbook")
    browser_id = uuid4().hex

    def command(action, **fields):
        with service.db() as db:
            return MaterialSync(service, db, owner, pid, aid).command(
                SyncCommand(analysis_set_id=aid, source_id=sid, action=action, **fields)
            )

    command("disconnect")
    command("connect", code=command("pair")["code"], device=browser_id, label="manual.html",
            handbook=True, source_wins=True)
    command("schedule", timing={"schedule": "daily", "daily": "09:00", "minutes": 30})
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium_path(pw), headless=True)
        page = browser.new_page()
        login(page, url, pid, aid)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        for tab in ("自动同步", "设备与记录"):
            panel.get_by_role("button", name=tab, exact=True).click()
            panel.get_by_role("button", name="下载采集器").click()
            download = panel.get_by_role("link", name="下载 Windows 安装包", exact=False)
            expect(download).to_have_attribute("href", "/api/v3/collector-installer")
            panel.get_by_role("button", name="macOS", exact=True).click()
            expect(download).to_have_count(0)
            expect(panel.get_by_text("macOS 暂无常驻安装包", exact=False)).to_be_visible()
            panel.get_by_role("button", name="Windows", exact=True).click()
            expect(download).to_be_visible()
            pair = panel.get_by_role("button", name="生成配对码")
            expect(pair).to_be_enabled()
        page.once("dialog", lambda dialog: dialog.accept())
        pair.click()
        field = panel.get_by_label("Windows 一次性配对码")
        expect(field).to_be_visible()
        assert field.input_value().startswith(f"VKS1|device.example.test|{sid}|")
        command("heartbeat", device=browser_id)
        with service.db() as db:
            row = db.get(test_resident_sync.SyncSource, sid)
            assert row.settings["daily"] == "09:00" and not row.state.get("resident")
        browser.close()
