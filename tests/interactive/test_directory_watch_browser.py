"""Studio exposes a single sync workflow, independent of the old desktop runtime."""

from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright

from vks_api.material_sync import MaterialSync

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import login, native_studio, studio_menu_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_materials_and_workbench_do_not_mount_legacy_collector(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    pid, aid = projects[0]
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        legacy_requests = []

        def record_legacy_request(request):
            if "/collector/directory" in request.url or "/api/v2/collector-agent" in request.url:
                legacy_requests.append(request.url)

        page.on("request", record_legacy_request)
        login(page, url, pid, aid)
        studio_menu_action(page, "资料管理").click()
        expect(page.locator(".management-count")).to_contain_text("0 个已启用资料包")
        expect(page.get_by_role("region", name="本机目录同步")).to_have_count(0)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        expect(panel.get_by_role("heading", name="先添加文档包")).to_be_visible()
        expect(panel.get_by_text("本机目录监听与旧版采集器")).to_have_count(0)
        expect(panel.locator('a[href*="collector-agent"]')).to_have_count(0)
        assert not legacy_requests


def test_manual_material_sync_only_transmits_changed_file(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Test\n\nBefore")
    test_materials.activate(service, owner, manager, pid, aid, [item])
    folder = tmp_path / "work"
    folder.mkdir()
    (folder / "guide.md").write_text("# Test\n\nAfter")
    (folder / "new.md").write_text("# Another")
    (folder / ".env").write_text("ignored")
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login(page, url, pid, aid)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        panel.get_by_text("添加来源").click()
        panel.get_by_label("来源名称").fill("公司电脑")
        panel.get_by_text("保存来源").click()
        panel.get_by_text("手动同步", exact=True).click()
        expect(panel.get_by_role("button", name="选择文件夹")).to_be_visible()
        page.screenshot(path=tmp_path/"sync.png")
        with page.expect_file_chooser(timeout=4500) as picker:
            panel.get_by_role("button", name="选择文件夹").click()
        picker.value.set_files(folder)
        expect(panel).to_contain_text("已选 2 个文件")
        sent = []
        page.on("request", lambda r: sent.append(r.post_data_json) if "/upload-sessions" in r.url and r.method == "POST" else None)
        panel.get_by_text("比对差异").click()
        panel.get_by_role("checkbox", name="新增 new.md").uncheck()
        assert not sent
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 900})
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        panel.get_by_text("应用所选 1 项").click()
        expect(panel).to_contain_text("已更新 1 项")
        assert len(sent) == 1 and sent[0]["filename"] == "guide.md" and sent[0]["size_bytes"] == (folder / "guide.md").stat().st_size
        panel.get_by_text("设备与记录").click()
        expect(panel).to_contain_text("新增 0 篇 · 修改 1 篇 · 上传 1 项")
        archive_path = tmp_path / "docs.zip"
        with ZipFile(archive_path, "w", compression=8) as archive:
            archive.writestr("guide.md", (folder / "guide.md").read_bytes())
            archive.writestr("assets/a.png", b"synthetic attachment")
            archive.writestr(".env.md", "ignored")
        panel.get_by_text("手动同步", exact=True).click()
        with page.expect_file_chooser() as picker:
            panel.get_by_role("button", name="选择文件或 ZIP").click()
        picker.value.set_files(archive_path)
        panel.get_by_text("比对差异").click()
        expect(panel).to_contain_text("变化 1 项")
        expect(panel).to_contain_text("assets/a.png")
        panel.get_by_text("应用所选 1 项").click()
        expect(panel).to_contain_text("已更新 1 项")
        assert [u["filename"] for u in sent] == ["guide.md", "a.png"]


def test_paired_browser_syncs_immediately_and_reschedules_without_repairing(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Test\n\nBefore")
    test_materials.activate(service, owner, manager, pid, aid, [item])
    doc = test_materials.selected(service, owner, pid, aid)["documents"][0]
    service.save_document(owner, doc["id"], dict(analysis_set_id=aid, base_revision_id=doc["revision_id"],
                                                 markdown="# Test\n\nStudio", locked_section_ids=[]), "1")
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        login(page, url, pid, aid)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        panel.get_by_text("添加来源").click()
        panel.get_by_label("来源名称").fill("采集演练")
        panel.get_by_label("检查方式").select_option("interval")
        panel.get_by_text("保存来源").click()
        panel.get_by_text("自动同步", exact=True).click()
        device = browser.new_page(viewport={"width": 1280, "height": 960}, timezone_id="UTC")
        login(device, url, pid, aid)
        studio_menu_action(device, "知识工作台").click()
        device.get_by_role("button", name="资料同步").click()
        # Simulate the OS folder grant. The Site, API, database and timers are real.
        device.evaluate("""() => {
          window.contents = "# Test\\n\\nBefore";
          window.showDirectoryPicker = async () => ({name: '文档', async *values(){
            yield {kind:'file',name:'guide.md',getFile:async()=>new File([window.contents],"guide.md",{lastModified:1})}
          }});
        }""")
        device.get_by_text("自动同步", exact=True).click()
        expect(device.get_by_placeholder("粘贴一次性配对码")).to_have_count(0)
        device.get_by_text("选择目录并开始同步").click()
        expect(device.get_by_text("其中 1 项冲突已采用来源版本", exact=False)).to_be_visible(timeout=15000)
        sync_panel = device.get_by_role("region", name="资料同步", exact=True)
        for width in (390, 1366):
            device.set_viewport_size({"width": width, "height": 960})
            assert sync_panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            device.screenshot(path=tmp_path / f"running-{width}.png")
        expect(device.get_by_role("checkbox")).to_have_count(0)
        expect(device.get_by_text("比对差异")).to_have_count(0)
        # Both the last and upcoming check use this browser's UTC timezone.
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc)
        recent = sync_panel.get_by_text("最近检查", exact=False)
        expect(recent).not_to_contain_text("最近检查 —")
        assert any((now - timedelta(minutes=m)).strftime("%H:%M") in recent.inner_text() for m in range(3))
        expect(device.get_by_label("间隔（分钟）")).to_have_value("15")
        device.get_by_label("检查方式").select_option("daily")
        device.get_by_label("资料电脑当地时间").fill("17:42")
        device.get_by_text("保存定时设置").click()
        expect(device.get_by_text("定时设置已保存")).to_be_visible()
        expect(device.get_by_text("下次检查", exact=False)).to_contain_text("17:42")
        device.get_by_text("刷新", exact=True).click()
        expect(device.get_by_label("资料电脑当地时间")).to_have_value("17:42")
        expect(device.get_by_text("停止采集")).to_be_visible()
        for freq, label, day in [("weekly", "每周执行日", "5"), ("monthly", "每月执行日", "31")]:
            device.get_by_label("检查方式").select_option(freq)
            device.get_by_label(label).select_option(day)
            if freq == "monthly":
                expect(sync_panel).to_contain_text("当月最后一天")
            device.get_by_text("保存定时设置").click()
            expect(device.get_by_text("定时设置已保存")).to_be_visible()
            device.get_by_text("刷新", exact=True).click()
            expect(device.get_by_label(label)).to_have_value(day)
            expect(device.get_by_label("资料电脑当地时间")).to_have_value("17:42")
            device.set_viewport_size({"width": 390, "height": 940})
            device.screenshot(path=tmp_path / f"{freq}.png")
            assert sync_panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            device.set_viewport_size({"width": 1366, "height": 960})
        # A future monthly run must not be pulled forward by a reconnect.
        previews = []
        device.on("request", lambda r: previews.append(r.url) if r.url.endswith("/materials/sync/preview") else None)
        device.context.set_offline(True)
        expect(sync_panel.get_by_text("等待联网", exact=True)).to_be_visible()
        device.context.set_offline(False)
        expect(sync_panel.get_by_text("自动同步中", exact=True)).to_be_visible()
        assert not previews
        panel.get_by_text("设备与记录").click()
        device.evaluate("window.contents = '# Test\\n\\nAfter'")
        panel.get_by_text("立即检查", exact=True).click()
        page.close()
        expect(device.get_by_text("已更新 1 项，", exact=False)).not_to_contain_text("冲突", timeout=25000)
        expect(device.get_by_text("已更新 1 项，", exact=False)).to_be_visible(timeout=25000)
        device.get_by_text("暂停", exact=True).click()
        expect(device.get_by_role("button", name="恢复", exact=True)).to_be_enabled()
        device.get_by_role("button", name="恢复", exact=True).click()
        expect(device.get_by_role("button", name="立即同步", exact=True)).to_be_enabled()
        device.get_by_text("停止采集").click()
        expect(device.get_by_text("选择目录并开始同步")).to_be_visible()


def test_directory_recovers_on_login_without_opening_sync_panel(materials, tmp_path, monkeypatch):
    """Restart Chrome with real IDB, Web Locks and a cloneable OPFS test directory."""
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Test\n\nBefore")
    test_materials.activate(service, owner, manager, pid, aid, [item])
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        def browser():
            return playwright.chromium.launch_persistent_context(
                str(tmp_path / "chrome"), executable_path=chromium_path(playwright), headless=True,
            )

        def wait_for_paint(page):
            # Restored tabs can expose the new controls before the first paint.
            page.evaluate("""async () => {
              await document.fonts.ready;
              await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            }""")

        def open_panel(page):
            # The project switcher appears before the document catalog finishes
            # mounting. Wait for this fixture's document before opening the menu.
            if "view=documents" in page.url:
                expect(page.get_by_role("button", name="阅读 Test", exact=True).first).to_be_visible(timeout=15000)
            page.bring_to_front()
            wait_for_paint(page)
            studio_menu_action(page, "知识工作台").click()
            sync_tab = page.get_by_role("button", name="资料同步", exact=True)
            expect(sync_tab).to_be_visible()
            wait_for_paint(page)
            sync_tab.click()
            return page.get_by_role("region", name="资料同步", exact=True)

        def write(page, text):
            page.evaluate("""async text => {
              const dir = await (await navigator.storage.getDirectory()).getDirectoryHandle("公司电脑", {create:true});
              const file = await dir.getFileHandle("guide.md", {create:true});
              const writer = await file.createWritable();
              await writer.write("# Test\\n\\n" + text);
              await writer.close();
              window.showDirectoryPicker = async () => dir;
            }""", text)

        with browser() as first:
            page = first.pages[0]
            login(page, url, pid, aid)
            panel = open_panel(page)
            panel.get_by_text("添加来源").click()
            panel.get_by_label("来源名称").fill("恢复演练")
            panel.get_by_label("检查方式").select_option("interval")
            panel.get_by_text("保存来源").click()
            write(page, "First")
            panel.get_by_text("选择目录并开始同步").click()
            expect(panel).to_contain_text("已更新 1 项", timeout=15000)
            expect(panel).to_contain_text("此浏览器已记住目录")
            expect(panel.get_by_text("下载采集器")).to_have_count(0)
            expect(panel.get_by_text("生成配对码")).to_have_count(0)
            submissions = []
            page.on("request", lambda r: submissions.append(r.url) if r.url.endswith("/materials/sync/apply") else None)
            first.set_offline(True)
            expect(panel.get_by_text("等待联网", exact=True)).to_be_visible()
            write(page, "While offline")
            with page.expect_response("**/materials/sync/apply", timeout=12000) as recovered:
                first.set_offline(False)
                page.evaluate("() => { for (let i=0;i<3;i++) window.dispatchEvent(new Event('online')); }")
            assert recovered.value.ok
            expect(panel.get_by_text("自动同步中", exact=True)).to_be_visible()
            assert len(submissions) == 1
            write(page, "While closed")
            # A different account on the same browser must not trigger a second heartbeat.
            page.evaluate("""() => new Promise((resolve, reject) => {
              const open = indexedDB.open("vks-directory-grants");
              open.onsuccess = () => {
                const tx = open.result.transaction("grants", "readwrite");
                const store = tx.objectStore("grants");
                const read = store.getAll();
                read.onsuccess = () => store.put({...read.result[0], account:"other", source:"other-source"});
                tx.oncomplete = () => { open.result.close(); resolve(); };
                tx.onabort = () => reject(tx.error);
              };
            })""")
            first.clear_cookies()

        with browser() as second:
            page = second.pages[0]
            actions = []
            second.on("request", lambda r: actions.append(r.post_data_json["action"])
                      if r.url.endswith("/materials/sync/command") else None)
            with page.expect_response("**/materials/sync/apply", timeout=20000) as resumed:
                login(page, url, pid, aid)
            assert resumed.value.ok and actions == ["heartbeat"]
            assert "view=documents" in page.url
            with service.db() as db:
                sync = MaterialSync(service, db, owner, pid, aid)
                assert sync.snapshot(sync.packages[item["package_id"]])[0]["guide.md"] == b"# Test\n\nWhile closed"
            # Only one tab scans. The waiting tab takes over after the leader closes.
            other = second.new_page()
            other.goto(page.url)
            panel = open_panel(other)
            expect(panel).to_contain_text("等待接管")
            assert "connect" not in actions
            with other.expect_response("**/materials/sync/preview", timeout=15000):
                page.close()
            panel.get_by_text("暂停", exact=True).click()
            expect(panel.get_by_role("button", name="恢复", exact=True)).to_be_enabled()
            write(other, "Paused")
            second.clear_cookies()

        with browser() as third:
            page = third.pages[0]
            sent = []
            page.on("request", lambda r: sent.append(r.url) if "/materials/sync/preview" in r.url else None)
            page.add_init_script("""(() => {
              const handles = FileSystemHandle.prototype;
              handles.queryPermission = async () => window.granted ? "granted" : "prompt";
              handles.requestPermission = async () => { window.granted = true; return "granted"; };
            })()""")
            login(page, url, pid, aid)
            panel = open_panel(page)
            expect(panel.get_by_role("button", name="恢复", exact=True)).to_be_enabled()
            expect(page.get_by_text("授权并恢复同步")).to_have_count(0)
            panel.get_by_role("button", name="恢复", exact=True).click()
            expect(page.get_by_text("授权并恢复同步")).to_be_visible()
            assert not sent
            with page.expect_response("**/materials/sync/apply", timeout=15000) as applied:
                page.get_by_text("授权并恢复同步").click()
            assert applied.value.ok and len(sent) == 1
            panel.get_by_text("停止采集").click()
            expect(panel.get_by_text("选择目录并开始同步")).to_be_visible()
            page.reload()
            expect(open_panel(page).get_by_text("选择目录并开始同步")).to_be_visible()
            expect(page.get_by_text("授权并恢复同步")).to_have_count(0)
            assert len(sent) == 1


def test_bad_text_preflight_switch_handbook_and_cancel_upload(materials, tmp_path, monkeypatch):
    import base64

    from tests.interactive.test_native_documents import source_handbook

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", source_handbook(),
                                   filename="before.html")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        login(page, url, pid, aid)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        panel.get_by_text("添加来源").click()
        panel.get_by_label("来源名称").fill("手册切换")
        panel.get_by_text("保存来源").click()
        uploads, applied = [], []

        def record_request(request):
            if request.url.endswith("/upload-sessions"):
                uploads.append(request.post_data_json["filename"])
            if request.url.endswith("/materials/sync/apply"):
                applied.append(request.post_data_json["uploads"])

        page.on("request", record_request)
        page.evaluate("""async raw => {
          const root = await navigator.storage.getDirectory();
          const folder = await root.getDirectoryHandle('company',{create:true});
          const book = await root.getFileHandle('book.html',{create:true});
          window.writeFile = async (handle, bytes) => {
            const w = await handle.createWritable();
            await w.write(bytes);
            await w.close();
          };
          await writeFile(book, Uint8Array.from(atob(raw), c => c.charCodeAt(0)));
          await writeFile(await folder.getFileHandle("a.md",{create:true}),"# Valid");
          await writeFile(await folder.getFileHandle("b.md",{create:true}),new Uint8Array([0xff,0xfd,0x00]));
          window.showDirectoryPicker = async () => folder;
          window.showOpenFilePicker = async () => [book];
        }""", base64.b64encode(source_handbook() + b"\n<!-- updated -->").decode())
        panel.get_by_text("选择目录并开始同步").click()
        expect(panel).to_contain_text("1 个文件无法按 UTF-8 读取", timeout=12000)
        assert not uploads and not applied
        page.route("**/materials/sync/apply", lambda route: route.fulfill(
            status=422, json={"error": {"code": "VKS_INVALID_ARCHIVE", "message": "手册暂不可用"}}
        ), times=1)
        panel.get_by_text("改用 HTML 手册").click()
        expect(panel).to_contain_text("本批未写入", timeout=15000)
        assert uploads == ["book.html"] and len(applied) == 1
        # The old client would have restarted the entire upload after ten seconds.
        page.wait_for_timeout(12500)
        assert uploads == ["book.html"] and len(applied) == 1
        panel.get_by_text("立即同步", exact=True).click()
        expect(panel).to_contain_text("复用已上传的 1 项", timeout=15000)
        assert uploads == ["book.html"] and len(applied) == 2
        for width in (390, 1366):
            page.set_viewport_size({"width": width, "height": 940})
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            page.screenshot(path=tmp_path / f"one-book-{width}.png")
        with page.expect_response("**/materials/sync/preview", timeout=15000):
            page.reload()
        expect(panel).to_contain_text("来源没有新变化")
        assert len(uploads) == 1
        page.evaluate("""async () => {
          const root = await navigator.storage.getDirectory();
          const book = await root.getFileHandle('book.html');
          const w = await book.createWritable({keepExistingData:true});
          await w.seek((await book.getFile()).size);
          await w.write(" ");
          await w.close();
        }""")
        # A reader-only change compares the members but does not resend the HTML.
        panel.get_by_text("立即同步", exact=True).click()
        expect(panel).to_contain_text("文档内容一致，未上传文件", timeout=15000)
        assert len(uploads) == 1 and len(applied) == 3
        pending = []
        page.route("**/uploads/*", lambda route: pending.append(route))
        with page.expect_request("**/uploads/*"):
            panel.get_by_text("更新 HTML 原件", exact=True).click()
        panel.get_by_role("button", name="暂停", exact=True).click()
        expect(panel.get_by_role("button", name="恢复", exact=True)).to_be_enabled()
        with page.expect_request("**/uploads/*"):
            panel.get_by_text("恢复", exact=True).click()
        panel.get_by_text("停止采集", exact=True).click()
        expect(panel.get_by_text("选择 HTML 手册", exact=True)).to_be_enabled()
        assert len(applied) == 3
        with service.db() as s:
            sync = MaterialSync(service, s, owner, pid, aid)
            source = sync.listing()["sources"][0]
            assert not source["paired"] and len(source["history"]) == 2


def test_separate_html_sources_and_large_handbook(materials, tmp_path, monkeypatch):
    import base64
    import gzip
    import json
    from hashlib import sha256

    from packages.analyzers.offline_prototype import HANDBOOK, _scripts
    from tests.interactive.test_native_documents import source_handbook

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    doc = test_materials.stage(service, owner, manager, pid, aid, "documents", source_handbook(), filename="old.html")
    proto = test_materials.stage(service, owner, manager, pid, aid, "prototype", "<button>Before</button>")
    test_materials.activate(service, owner, manager, pid, aid, [doc, proto])
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1366, "height": 940})
        login(page, url, pid, aid)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        kinds = panel.get_by_role("navigation", name="同步资料类型")
        uploads = []
        page.on("request", lambda req: uploads.append(req.post_data_json) if req.url.endswith("/upload-sessions") else None)
        # Exercise both limits independently of the real document count or member sizes.
        packed = _scripts(source_handbook(), {HANDBOOK: "application/octet-stream"})
        inner = gzip.decompress(base64.b64decode(packed[HANDBOOK])) + b" " * (81 * 1048576)
        meta = {"format": "fh-gzip-html-1", "bytes": len(inner), "sha256": sha256(inner).hexdigest()}
        large = (b'<script id="fh-pack-meta" type="application/json">' + json.dumps(meta).encode()
                 + b'</script><script id="fh-pack-data" type="application/octet-stream">'
                 + base64.b64encode(gzip.compress(inner)) + b"</script>")
        del inner
        page.evaluate("""async (raw) => {
          const dir = await navigator.storage.getDirectory();
          const save = async (name, data) => {
            const file = await dir.getFileHandle(name, {create: true});
            const writer = await file.createWritable();
            await writer.write(data);
            await writer.close();
            return file;
          };
          const book = await save('book.html', new Blob([Uint8Array.from(atob(raw), c => c.charCodeAt(0)),
            '<!--', new Uint8Array(81 * 1048576).fill(32), '-->']));
          const demo = await save('demo.html','<button>After</button>');
          window.showOpenFilePicker = async options => [options.types[0].description === 'HTML 原型' ? demo : book];
        }""", base64.b64encode(large).decode())
        panel.get_by_text("添加来源").click()
        panel.get_by_label("来源名称").fill("文档电脑")
        expect(panel.get_by_label("HTML 单文件上限")).to_have_count(0)
        panel.get_by_label("单批上限").fill("1")
        panel.get_by_text("保存来源").click()
        panel.get_by_text("选择 HTML 手册").click()
        expect(panel).to_contain_text("本次上传", timeout=45000)
        assert len(uploads) == 1 and uploads[0]["size_bytes"] > 80 * 1048576
        # Reopen the saved file handle with the legacy default and without a picker.
        with page.expect_response("**/materials/sync/preview", timeout=30000):
            page.reload()
        expect(panel).to_contain_text("来源没有新变化", timeout=20000)
        assert len(uploads) == 1
        # Reload removed the test picker. Allow only the separate prototype connection.
        page.evaluate("""() => {
          window.showOpenFilePicker = async options => {
            if (options.types[0].description !== "HTML 原型") throw Error("Unexpected handbook pairing");
            return [await (await navigator.storage.getDirectory()).getFileHandle("demo.html")];
          };
        }""")
        kinds.get_by_text("交互原型").click()
        panel.get_by_text("添加来源").click()
        expect(panel.get_by_label("目标原型包").locator("option")).to_have_count(2)
        expect(panel.get_by_label("单批上限")).to_have_count(0)
        panel.get_by_label("HTML 单文件上限").fill("10")
        panel.get_by_text("保存来源").click()
        expect(panel.get_by_text("选择目录并开始同步")).to_have_count(0)
        panel.get_by_text("选择 HTML 原型").click()
        expect(panel).to_contain_text("本次上传", timeout=20000)
        for width in (390, 1366):
            page.set_viewport_size({"width": width, "height": 940})
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            page.screenshot(path=tmp_path / f"html-sources-{width}.png")
        panel.get_by_role("button", name="暂停", exact=True).click()
        expect(panel.get_by_text("恢复", exact=True)).to_be_enabled()
        kinds.get_by_text("知识文档").click()
        expect(panel).not_to_contain_text("HTML 上限")
        expect(panel.get_by_role("button", name="暂停", exact=True)).to_be_enabled()
        panel.get_by_role("button", name="立即同步").click()
        expect(panel).to_contain_text("来源没有新变化", timeout=20000)
        assert [item["filename"] for item in uploads] == ["book.html", "demo.html"]
        with service.db() as db:
            sync = MaterialSync(service, db, owner, pid, aid)
            sources = {s["package_id"]: s for s in sync.listing()["sources"]}
            assert sources[proto["package_id"]]["state"]["paused"]
            assert not sources[doc["package_id"]]["state"]["paused"]
            assert all(s["paired"] and len(s["history"]) == 1 for s in sources.values())


def test_site_resume_and_materials_link_to_same_active_revision(materials, tmp_path, monkeypatch):
    import base64
    from urllib.parse import parse_qs, urlsplit

    from tests.interactive.test_native_documents import source_handbook

    web, service, owner, manager, projects = materials
    service.catalogue_writes = True
    pid, aid = projects[0]
    doc = test_materials.stage(service, owner, manager, pid, aid, "documents", source_handbook(),
                               name="产品手册", filename="old.html")
    proto = test_materials.stage(service, owner, manager, pid, aid, "prototype", "<button>Original</button>")
    test_materials.activate(service, owner, manager, pid, aid, [doc, proto])
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1366, "height": 940})
        offsets = []
        sessions = []

        def hosted_index(route):
            response = route.fetch()
            html = response.text().replace("</head>", '<meta name="vks-hosted-studio" content="1"></head>')
            route.fulfill(response=response, body=html)

        def part(route):
            query = parse_qs(urlsplit(route.request.url).query)
            offsets.append(int(query["offset"][0]))
            if len(offsets) == 2:
                # Simulate losing the acknowledgement after the server has accepted the bytes.
                assert route.fetch().ok
                route.fulfill(status=503, json={"error": {"code": "VKS_MAC_OFFLINE", "message": "Offline"}})
            else:
                route.continue_()

        page.route(url + "/", hosted_index)
        page.route("**/uploads/*", part)
        page.on("request", lambda r: sessions.append(r.url) if "/upload-sessions" in r.url else None)
        login(page, url, pid, aid)
        studio_menu_action(page, "资料管理").click()
        page.locator(".materials-sync-link").first.click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        expect(panel.get_by_label("目标文档包")).to_have_value(doc["package_id"])
        panel.get_by_text("保存来源").click()
        expect(panel.locator(".ms-package")).to_contain_text(doc["revision_id"][:8])
        page.evaluate("""async (raw) => {
          const dir = await navigator.storage.getDirectory();
          const file = await dir.getFileHandle("manual.html", {create:true});
          const writer = await file.createWritable();
          await writer.write(new Blob([Uint8Array.from(atob(raw), c => c.charCodeAt(0)),
            '<!--', new Uint8Array(2 * 1048576).fill(32), '-->']));
          await writer.close();
          window.showOpenFilePicker = async () => [file];
        }""", base64.b64encode(source_handbook()).decode())
        panel.get_by_text("选择 HTML 手册").click()
        expect(panel).to_contain_text("本次上传", timeout=45000)
        assert len(sessions) == 1
        assert offsets.count(0) == 1 and offsets[1] > 0 and offsets.count(offsets[1]) == 2
        assert len(set(offsets)) == len(offsets) - 1
        with service.db() as db:
            sync = MaterialSync(service, db, owner, pid, aid)
            active = sync.packages[doc["package_id"]].id
            assert active != doc["revision_id"]
            assert sync.packages[proto["package_id"]].id == proto["revision_id"]
        expect(panel.locator(".ms-package")).to_contain_text(active[:8])
        panel.locator(".ms-package").click()
        expect(page.locator(".materials-sync-link")).to_contain_text("已同步")
        expect(page.locator("tbody code").first).to_have_text(active[:8])
        page.locator(".materials-sync-link").first.click()
        expect(panel.locator(".ms-package")).to_contain_text(active[:8])


def test_handbook_only_sends_changed_text_and_refreshes_reader(materials, tmp_path, monkeypatch):
    import base64
    import gzip
    import json
    from hashlib import sha256
    from tests.interactive.test_native_documents import source_handbook
    from packages.analyzers.offline_prototype import HANDBOOK, _inflate, _scripts

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    original = source_handbook()
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", original, filename="manual.html")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    inner = _inflate(_scripts(original, {HANDBOOK: "application/octet-stream"})[HANDBOOK])
    index = _scripts(inner, {"source-data": "application/json"})["source-data"]
    docs = json.loads(index)
    added = b"# Added from handbook\n\nNew rule."
    docs["extra"] = dict(path="new.md", sha256=sha256(added).hexdigest(), base64=base64.b64encode(added).decode())
    inner = inner.replace(index.encode(), json.dumps(docs).encode())
    inner += (b'<nav class="toc"><div class="toc-group" data-name="A &amp; B">'
              b'<a class="toc-doc" data-doc="extra"></a><a class="toc-doc" data-doc="article-b"></a>'
              b'</div></nav>')
    meta = dict(format="fh-gzip-html-1", bytes=len(inner), sha256=sha256(inner).hexdigest())
    updated = (b'<script type="application/json" id="fh-pack-meta">' + json.dumps(meta).encode()
               + b'</script><script type="application/octet-stream" id="fh-pack-data">'
               + base64.b64encode(gzip.compress(inner)) + b'</script>')
    with (native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright,
          playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser):
        page = browser.new_page()
        login(page, url, pid, aid)
        studio_menu_action(page, "知识工作台").click()
        page.get_by_role("button", name="资料同步").click()
        panel = page.get_by_role("region", name="资料同步", exact=True)
        panel.get_by_text("添加来源").click()
        panel.get_by_label("来源名称").fill("Office")
        panel.get_by_text("保存来源").click()
        uploads = []
        page.on("request", lambda req: uploads.append(req.post_data_json["size_bytes"])
                if "/upload-sessions" in req.url else None)
        page.evaluate("""async source => {
          const dir=await navigator.storage.getDirectory();
          const handle=await dir.getFileHandle("manual.html",{create:true});
          window.writeBook=async data=>{
            const writer=await handle.createWritable();
            await writer.write(Uint8Array.from(atob(data),c=>c.charCodeAt(0)));
            await writer.close();
          };
          await window.writeBook(source);
          window.showOpenFilePicker=async()=>[handle];
        }""", base64.b64encode(original).decode())
        panel.get_by_text("选择 HTML 手册").click()
        expect(panel).to_contain_text("来源没有新变化", timeout=20000)
        assert not uploads
        reader = browser.new_page()
        login(reader, url, pid, aid)
        reader.get_by_role("navigation", name="项目工作区").get_by_role("button", name="知识文档").click()
        count = reader.locator(".hb-stats strong").first
        expect(count).to_have_text("2", timeout=15000)
        page.evaluate("data=>window.writeBook(data)", base64.b64encode(updated).decode())
        panel.get_by_text("立即同步", exact=True).click()
        expect(panel).to_contain_text("已更新 1 / 3 篇文档", timeout=20000)
        assert uploads == [len(added)+4]
        expect(count).to_have_text("3", timeout=20000)
        with service.db() as db:
            sync = MaterialSync(service, db, owner, pid, aid)
            nav = sync.packages[package["package_id"]].metadata_json["material_package"]["document_navigation"]
            assert nav["categories"][0] == dict(name="A & B", flat=True,
                                                paths=["handbook/new.md", "handbook/b/shared.md"])
        panel.get_by_text("更新 HTML 原件", exact=True).click()
        expect(panel).to_contain_text("本次上传", timeout=20000)
        assert uploads == [len(added)+4, len(updated)]
        expect(panel.get_by_text("更新 HTML 原件", exact=True)).to_have_count(0)
        with service.db() as db:
            sync = MaterialSync(service, db, owner, pid, aid)
            assert len(sync.snapshot(sync.packages[package["package_id"]])[0]) == 3
