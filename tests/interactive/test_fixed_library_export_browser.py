"""Drive the fixed export dialog and its actual backend job with a fresh browser profile."""

import re

from playwright.sync_api import expect, sync_playwright
from vks_api.readonly_export import decode_envelope

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_fixed_library_export_keyboard_narrow_screen_and_download(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    service.catalogue_writes = True
    pid, aid = projects[0]
    _, document = test_materials.install(service, owner, manager, pid, aid)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        browser_context = browser.new_context(viewport={"width": 1280, "height": 850}, accept_downloads=True)
        try:
            page = browser_context.new_page()
            problems = []
            page.on("pageerror", lambda error: problems.append(str(error)))
            page.goto(url + f"/#project={pid}&analysis={aid}&view=materials")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            trigger = page.get_by_role("button", name="导出当前成品库", exact=True)
            dialog = page.get_by_role("dialog", name="导出成品库", exact=True)
            expect(trigger).to_be_enabled()
            for width in (1280, 1024, 390):
                page.set_viewport_size({"width": width, "height": 740})
                trigger.focus()
                page.keyboard.press("Enter")
                expect(dialog.get_by_role("button", name="关闭", exact=True)).to_be_focused()
                expect(dialog.get_by_role("button", name="开始导出", exact=True)).to_be_enabled()
                assert dialog.evaluate("(node) => node.scrollWidth <= node.clientWidth")
                assert dialog.locator("label.fixed-library-export-check").first.evaluate("""label => {
                    const box = label.querySelector("input").getBoundingClientRect();
                    const text = label.querySelector("span").getBoundingClientRect();
                    return box.right <= text.left && box.top < text.bottom && box.bottom > text.top;
                }""")
                for _ in range(10):
                    page.keyboard.press("Tab")
                    assert dialog.evaluate("(node) => node.contains(document.activeElement)")
                page.keyboard.press("Escape")
                expect(dialog).not_to_be_visible()
                expect(trigger).to_be_focused()
            trigger.click()
            expect(dialog.get_by_role("button", name="开始导出", exact=True)).to_be_enabled()
            # The close event is dispatched later. Reopening in the same task
            # must keep the new fixed-version request and its keyboard focus.
            trigger.evaluate("""button => {
                document.querySelector("dialog.fixed-library-export[open]").close();
                button.click();
            }""")
            expect(dialog.get_by_role("button", name="关闭", exact=True)).to_be_focused()
            expect(dialog.get_by_role("button", name="开始导出", exact=True)).to_be_enabled()
            pinned = dialog.locator("code").inner_text()
            for label in ("原型", "文档", "关联图谱"):
                expect(dialog.get_by_role("checkbox", name=label, exact=True)).to_be_checked()
            dialog.get_by_role("checkbox", name="原型", exact=True).uncheck()
            dialog.get_by_role("checkbox", name="关联图谱", exact=True).uncheck()
            dialog.get_by_role("checkbox", name="文档", exact=True).uncheck()
            expect(dialog.get_by_role("button", name="开始导出", exact=True)).to_be_disabled()
            dialog.get_by_role("checkbox", name="文档", exact=True).check()
            dialog.get_by_label("生成离线语义检索向量").uncheck()
            staged = test_materials.stage(
                service, owner, manager, pid, aid, "documents",
                "# 另一个工作区原文", package_id=document["package_id"],
            )
            test_materials.activate(service, owner, manager, pid, aid, [staged])
            sent = []

            def lose_response(route):
                response = route.fetch()
                assert response.status == 202
                sent.append((route.request.headers["idempotency-key"], response.json()["data"]["id"]))
                route.abort("failed")

            target = f"**/api/v5/projects/{pid}/exports"
            page.route(target, lose_response)
            dialog.get_by_role("button", name="开始导出", exact=True).click()
            expect(dialog.get_by_text("导出结果待确认。请重试原请求以取回任务。", exact=True)).to_be_visible()
            page.unroute(target, lose_response)
            page.reload()
            trigger.click()
            expect(dialog.get_by_text("上次导出结果待确认。", exact=True)).to_be_visible()
            with page.expect_response(target) as response:
                dialog.get_by_role("button", name="确认上次导出", exact=True).click()
            assert response.value.request.post_data_json["commit_id"] == pinned
            job_id = response.value.json()["data"]["id"]
            assert sent == [(response.value.request.headers["idempotency-key"], job_id)]
            service.process_job(job_id)
            link = dialog.get_by_role("link", name="下载只读 HTML", exact=True)
            expect(link).to_be_visible()
            expect(dialog.get_by_text("文档 1", exact=True)).to_be_visible()
            page.evaluate("""() => {
                const original = window.fetch;
                window.fetch = async (input, options) => {
                    if (!String(input).endsWith("/download")) return original(input, options);
                    await new Promise((resolve, reject) => {
                        const timer = setTimeout(resolve, 500);
                        options.signal.addEventListener("abort", () => {
                            clearTimeout(timer);
                            reject(options.signal.reason);
                        }, { once: true });
                    });
                    const response = await original(input, options);
                    const stream = response.body.pipeThrough(new TransformStream({
                        async transform(chunk, controller) {
                            controller.enqueue(chunk.subarray(0, 4096));
                            await new Promise(resolve => setTimeout(resolve, 150));
                            controller.enqueue(chunk.subarray(4096));
                            await new Promise(resolve => setTimeout(resolve, 150));
                        },
                    }));
                    return new Response(stream, { headers: response.headers, status: response.status });
                };
            }""")
            link.click()
            expect(dialog.get_by_text("正在准备文件…", exact=True)).to_be_visible()
            expect(link).to_have_attribute("aria-disabled", "true")
            dialog.get_by_role("button", name="取消下载", exact=True).click()
            expect(dialog.get_by_text("下载已取消。", exact=True)).to_be_visible()
            with page.expect_download() as download:
                link.click()
                expect(dialog.get_by_text("正在下载…", exact=True)).to_be_visible()
                expect(dialog.get_by_role("progressbar", name="文件下载进度")).to_have_attribute("max", re.compile(r"[1-9]\d*"))
            expect(dialog.get_by_text("已交给浏览器保存。", exact=True)).to_be_visible()
            payload = decode_envelope(download.value.path().read_bytes())[1]
            assert payload["snapshot"]["commit_id"] == pinned
            assert payload["modules"] == ["documents"] and not payload["prototypes"]
            assert "删除前检查引用" in payload["documents"][0]["markdown"]
            page.reload()
            trigger.click()
            expect(page.get_by_role("link", name="下载只读 HTML", exact=True)).to_be_visible()
            expect(dialog.get_by_role("heading", name="上次导出", exact=True)).to_be_visible()
            expect(dialog.get_by_role("heading", name="新导出", exact=True)).to_be_visible()
            expect(dialog.get_by_role("button", name="开始导出", exact=True)).to_be_enabled()
            dialog.get_by_role("button", name="导出历史", exact=True).click()
            with page.expect_download() as second_download:
                dialog.get_by_role("link", name="重新下载", exact=True).click()
            assert second_download.value.path().read_bytes() == download.value.path().read_bytes()
            dialog.get_by_role("button", name="删除", exact=True).click()
            expect(dialog.get_by_text("删除后无法重新下载此成品。", exact=True)).to_be_visible()
            dialog.get_by_role("button", name="确认删除", exact=True).click()
            expect(dialog.get_by_text("暂无成品库导出记录。", exact=True)).to_be_visible()
            assert not problems
        finally:
            browser_context.close()
            browser.close()
