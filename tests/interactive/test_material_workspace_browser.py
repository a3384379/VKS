"""Exercise the material manager against an isolated Studio and real upload APIs."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_material_workspace_preflight_history_and_trash(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    material = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# 收费资料\n\n原先的收费规则。",
        name="收费资料包", filename="fees.md",
    )
    test_materials.activate(service, owner, manager, pid, aid, [material])
    original = VersionService(service).context(owner, pid)
    artifact_dir = os.getenv("VKS_MATERIAL_AUDIT_SCREENSHOTS")

    def capture(page, name):
        if artifact_dir:
            output = Path(artifact_dir)
            output.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=output / f"{name}.png", animations="disabled")

    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1280, "height": 900}, reduced_motion="reduce")
        page.set_default_timeout(12000)
        errors = []
        traffic = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: traffic.append((request.method, urlsplit(request.url).path)))
        page.goto(url + f"/#project={pid}&analysis={aid}&view=materials")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()

        workspace = page.get_by_role("region", name="资料管理", exact=True)
        history = workspace.get_by_role("button", name="查看历史 收费资料包")
        expect(history).to_be_visible()
        for width in (1280, 1024, 390):
            page.set_viewport_size({"width": width, "height": 900})
            expect(workspace).to_be_visible()
            assert workspace.evaluate("(node) => node.scrollWidth <= node.clientWidth + 1"), width
            capture(page, f"materials-{width}")
        assert any(path.endswith("/materials/current") for _, path in traffic)
        assert not [
            path for _, path in traffic
            if path.endswith(("/history", "/materials/versions", "/materials/pending", "/materials/tasks", "/materials/trash"))
        ]
        search = workspace.get_by_role("textbox", name="搜索资料包")
        with page.expect_response(lambda response: "/materials/current?" in response.url):
            search.fill("收费")
        expect(search).to_be_focused()
        expect(history).to_be_visible()
        capture(page, "materials-filtered-mobile")

        history.press("Enter")
        expect(page.get_by_role("heading", name="版本管理", exact=True)).to_be_visible()
        route = parse_qs(urlsplit(page.url).fragment)
        assert route["history_object"] == [material["package_id"]]
        assert route["history_domain"] == ["document_packages"]
        page.reload()
        expect(page.get_by_role("heading", name="版本管理", exact=True)).to_be_visible()
        page.get_by_role("button", name="返回原页面").click()
        expect(search).to_have_value("收费")
        expect(history).to_be_focused()

        export = workspace.get_by_role("button", name="导出当前成品库")
        export.click()
        exporter = page.get_by_role("dialog", name="导出成品库")
        expect(exporter.get_by_text(original["commit_id"], exact=True)).to_be_visible()
        assert exporter.evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
        capture(page, "materials-export-mobile")
        page.keyboard.press("Escape")
        expect(export).to_be_focused()
        assert VersionService(service).context(owner, pid)["commit_id"] == original["commit_id"]

        trigger = workspace.get_by_role("button", name="更新资料 收费资料包")
        # Native dialog.close() restores focus synchronously, but its close
        # event can arrive after the next keyboard navigation.
        trigger.focus()
        page.locator("dialog.fixed-library-export").dispatch_event("close")
        expect(trigger).to_be_focused()
        trigger.press("Enter")
        dialog = page.get_by_role("dialog", name="更新资料 收费资料包")
        expect(dialog.get_by_role("heading")).to_be_focused()
        for key in ("Shift+Tab", "Tab", "Tab", "Tab", "Tab", "Tab", "Tab", "Tab"):
            page.keyboard.press(key)
            assert dialog.evaluate("(node) => node.contains(document.activeElement)")
        page.keyboard.press("Escape")
        expect(trigger).to_be_focused()

        trigger.click()
        dialog.get_by_label("选择资料文件").set_input_files({
            "name": "fees.md", "mimeType": "text/markdown",
            "buffer": "# 收费资料\n\n新版增加了收费类别。".encode(),
        })
        dialog.get_by_role("button", name="解析并预览").click()
        expect(workspace.get_by_role("heading", name="预检结果", exact=True)).to_be_visible()
        assert VersionService(service).context(owner, pid)["commit_id"] == original["commit_id"]
        capture(page, "materials-preflight-mobile")

        page.reload()
        expect(workspace.get_by_role("heading", name="收费资料包", exact=True)).to_be_visible()
        workspace.get_by_role("checkbox", name="选中 收费资料包").check()
        apply_keys = []

        def lose_response(route):
            apply_keys.append(route.request.headers["idempotency-key"])
            assert route.fetch().ok
            route.abort("failed")

        page.route("**/materials/activate", lose_response)
        workspace.get_by_role("button", name="确认应用").click()
        expect(workspace.get_by_role("button", name="重试上次应用")).to_be_visible()
        page.unroute("**/materials/activate", lose_response)
        page.reload()
        with page.expect_request(lambda request: urlsplit(request.url).path.endswith("/materials/activate")) as repeated:
            workspace.get_by_role("button", name="重试上次应用").click()
        assert repeated.value.headers["idempotency-key"] == apply_keys[0]
        expect(workspace.get_by_text("资料变更已生效。", exact=True)).to_be_visible()
        applied = VersionService(service).context(owner, pid)
        assert applied["workspace_generation"] == original["workspace_generation"] + 1
        workspace.get_by_role("button", name="查看本次变更").click()
        expect(page.get_by_role("heading", name="版本管理", exact=True)).to_be_visible()
        assert parse_qs(urlsplit(page.url).fragment)["selected_commit"] == [applied["commit_id"]]
        page.get_by_role("button", name="返回原页面").click()

        more = workspace.get_by_label("更多操作 收费资料包")
        more.click()
        workspace.get_by_role("button", name="停用", exact=True).click()
        confirmation = page.get_by_role("dialog", name="停用「收费资料包」")
        expect(confirmation.get_by_role("heading")).to_be_focused()
        confirmation.get_by_role("button", name="确认停用").click()
        expect(workspace.get_by_role("table").get_by_text("已停用", exact=True)).to_be_visible()
        more.click()
        workspace.get_by_role("button", name="移入回收站", exact=True).click()
        page.get_by_role("dialog").get_by_role("button", name="移入回收站", exact=True).click()
        workspace.get_by_role("navigation", name="资料范围").get_by_role("button", name="回收站").click()
        expect(workspace.get_by_role("button", name="找回资料包 收费资料包")).to_be_visible()
        capture(page, "materials-trash-mobile")
        workspace.get_by_role("button", name="找回资料包 收费资料包").press("Enter")
        expect(workspace.get_by_text("资料包已找回，当前为停用。", exact=True)).to_be_visible()
        documents = workspace.get_by_role("navigation", name="资料分类").get_by_role("button", name="文档", exact=True)
        expect(documents).to_have_attribute("aria-pressed", "true")
        expect(workspace.get_by_role("table").get_by_text("已停用", exact=True)).to_be_visible()
        expect(workspace.get_by_role("rowheader", name="收费资料包", exact=False)).to_be_focused()
        assert not errors, errors
