"""Desktop and mobile Studio uses real workbench routes and keyboard controls."""

from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from tests.documents.test_reference_core import install
from tests.interactive.test_materials import materials  # noqa: F401
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path


def test_library_and_evidence_usable_with_keyboard_and_mobile(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    png = BytesIO()
    Image.new("RGB", (32, 24), "#168568").save(png, "PNG")
    install((service, owner, pid, aid, manager), {
        "intake.md": (
            "---\nmodule: 开票\n---\n# 开票申请\n\ninvoiceworkbench **提交开票**。\n\n"
            "[规则](rules.md#保存规则)\n\n![开票示意图](https://example.invalid/invoice.png)\n"
        ),
        "rules.md": (
            "# 保存规则\n\n保存七日。 ruletestneedle\n\n- 归档原件\n- 复核有效期\n\n"
            "| 对象 | 期限 | 部门 | 路径 | 负责人 | 状态 | 批次 | 备注 |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
            "| 发票 | 七日 | 财务 | 归档 | 经办人 | 完成 | 当前 | 无 |\n\n"
            "```sh\narchive " + "invoice-" * 18 + "\n```\n\n"
            "![规则附件](figures/rules.png)\n\n"
            "```mermaid\nflowchart LR\n A[归档] --> B[保存]\n```\n\n"
            "```plantuml\n@startuml\nUser -> Archive : save\n@enduml\n```\n"
        ),
        "figures/rules.png": png.getvalue(),
    })
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            errors = []
            attachment_urls = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: attachment_urls.append(request.url)
                    if "/attachments?" in request.url else None)
            page.route("https://example.invalid/invoice.png", lambda route: route.fulfill(
                content_type="image/png", body=png.getvalue(),
            ))
            login(page, url, pid, aid)
            page.get_by_role("button", name="知识工作台", exact=True).click()
            library = page.get_by_role("region", name="资料库查询")
            expect(library.get_by_role("heading", name="资料库", exact=True)).to_be_visible()
            library.get_by_role("textbox", name="搜索资料").fill("开票申请")
            library.get_by_role("textbox", name="搜索资料").press("Enter")
            expect(library.get_by_role("button", name="开票申请")).to_be_visible()
            expect(library.get_by_role("button", name="保存规则")).to_have_count(0)

            library.get_by_role("button", name="保存为新视图").click()
            dialog = page.get_by_role("dialog", name="保存视图")
            view_name = "开票资料视图" + "归档规则" * 20
            dialog.get_by_label("名称").fill(view_name)
            dialog.get_by_role("button", name="保存视图", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(page.get_by_role("navigation", name="保存视图").get_by_role("button", name=view_name)).to_be_visible()

            panel_nav = page.get_by_role("navigation", name="知识工作台功能")
            panel_nav.get_by_role("button", name="证据检索").click()
            page.get_by_label("需要查找什么依据").fill("invoiceworkbench")
            page.get_by_label("引用深度").select_option("3")
            page.get_by_label("需要查找什么依据").press("Enter")
            result = page.get_by_label("检索结果")
            intake = result.get_by_role("article").filter(
                has=page.get_by_role("heading", name="开票申请", level=2, exact=True),
            )
            expect(intake.locator("strong")).to_have_text("提交开票")
            expect(intake.get_by_role("img", name="开票示意图")).to_have_js_property("naturalWidth", 32)
            rules = result.get_by_role("article").filter(
                has=page.get_by_role("heading", name="保存规则", level=2, exact=True),
            )
            expect(rules.get_by_role("listitem").filter(has_text="归档原件")).to_be_visible()
            expect(rules.get_by_role("table").get_by_role("cell", name="七日", exact=True)).to_be_visible()
            code = rules.locator("pre:has(> code.language-sh)")
            expect(code).to_contain_text("archive invoice-")
            rules.locator(".markdown-attachment").scroll_into_view_if_needed()
            attachment = rules.get_by_role("img", name="规则附件")
            expect(attachment).to_have_js_property("naturalWidth", 32)
            assert any(
                query.get("path") == ["figures/rules.png"]
                and query.get("analysis_set_id") == [aid] and "selection_version" in query
                for query in (parse_qs(urlsplit(url).query) for url in attachment_urls)
            )
            for label in ("Mermaid 图表", "PlantUML 图表"):
                diagram = rules.get_by_role("figure", name=label)
                diagram.scroll_into_view_if_needed()
                expect(diagram.get_by_role("img", name=label)).to_be_visible(timeout=20000)
            expect(result.get_by_text("1 跳引用路径")).to_be_visible()
            result.get_by_text("1 跳引用路径").press("Enter")
            expect(result.get_by_text("1. 正向 · 显式引用")).to_be_visible()
            page.get_by_role("button", name="收集证据包").click()
            expect(page.get_by_role("heading", name="证据包 · 2 条原文")).to_be_visible()
            pack = page.get_by_label("检索范围和证据包")
            expect(pack.get_by_role("table").get_by_role("cell", name="七日", exact=True)).to_be_visible()
            expect(pack.get_by_role("button", name="打开证据原文")).to_have_count(2)
            pack.locator(".markdown-attachment").scroll_into_view_if_needed()
            expect(pack.get_by_role("img", name="规则附件")).to_have_js_property("naturalWidth", 32)
            for width in (1440, 737, 736, 390):
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                query = page.get_by_label("需要查找什么依据")
                assert query.evaluate("element => element.getBoundingClientRect().width") >= 160
                assert page.locator(".ke-page").evaluate("(element) => element.scrollWidth <= element.clientWidth")
            assert rules.get_by_role("table").evaluate("(table) => table.scrollWidth > table.clientWidth")
            assert code.evaluate("(code) => code.scrollWidth > code.clientWidth")
            attachment.click()
            viewer = page.get_by_role("dialog", name="规则附件")
            expect(viewer).to_be_visible()
            viewer.get_by_role("button", name="关闭大图").click()
            source = rules.get_by_role("button", name="打开原文")
            source.press("Enter")
            expect(page.locator(".document-reader")).to_contain_text("保存七日。")
            page.get_by_role("button", name="返回证据检索").click()
            expect(page.get_by_role("heading", name="证据检索")).to_be_visible()
            expect(page.get_by_label("需要查找什么依据")).to_have_value("invoiceworkbench")
            expect(page.get_by_role("heading", name="证据包 · 2 条原文")).to_be_visible()
            expect(source).to_be_focused()

            page.get_by_label("需要查找什么依据").fill("ruletestneedle")
            page.get_by_label("引用方向").select_option("incoming")
            page.get_by_role("button", name="检索", exact=True).click()
            expect(intake.get_by_text("反向引用", exact=True)).to_be_visible()
            expect(rules.get_by_text("直接命中", exact=True)).to_be_visible()
            intake.get_by_text("1 跳引用路径").click()
            expect(intake.get_by_text("1. 反向 · 显式引用")).to_be_visible()
            page.get_by_role("button", name="收集证据包").click()
            expect(pack.get_by_text("反向引用", exact=True)).to_be_visible()
            assert not errors


def test_saved_history_keeps_context_and_pages_past_fifty_references(materials, tmp_path, monkeypatch):
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    targets = {f"target-{i}.md": f"# 历史目标 {i}\n\n旧正文 {i}" for i in range(52)}
    references = "\n".join(f"- [历史目标 {i}](target-{i}.md)" for i in range(52))
    install((service, owner, pid, aid, manager), {"source.md": "# 历史来源\n\n" + references, **targets})
    from tests.interactive.test_materials import selected as catalog

    selected = next(row for row in catalog(service, owner, pid, aid)["documents"] if row["name"] == "历史来源")
    versions = VersionService(service)
    current = versions.context(owner, pid)
    named = versions.save_named(owner, pid, {"name": "精确历史引用"}, current["workspace_generation"], "historical-links")
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login(page, url, pid, aid)
        page.goto(
            f"{url}/#project={pid}&view=versions&version_tab=history&version_read=yes"
            f"&selected_release={named['release_id']}&history_domain=documents&history_object={selected['id']}"
        )
        expect(page.get_by_text("历史版本（只读）", exact=True)).to_be_visible()
        page.get_by_role("button", name="引用与嵌入", exact=True).click()
        paging = page.get_by_role("navigation", name="历史引用分页")
        expect(paging).to_be_visible()

        def exact_page(response):
            parts = urlsplit(response.url)
            query = parse_qs(parts.query)
            return parts.path.endswith("/links") and query.get("offset") == ["50"] and query.get("release_id") == [named["release_id"]]

        with page.expect_response(exact_page) as pending:
            paging.get_by_role("button", name="下一页引用").click()
        assert pending.value.ok and len(pending.value.json()["data"]["items"]) == 2
        expect(paging.get_by_role("button", name="下一页引用")).to_be_disabled()
        page.get_by_role("button", name="原型", exact=True).first.click()
        expect(page.get_by_text("历史版本（只读）", exact=True)).to_be_visible()
        assert parse_qs(urlsplit(page.url).fragment)["selected_release"] == [named["release_id"]]
        page.get_by_role("button", name="文档", exact=True).first.click()
        assert parse_qs(urlsplit(page.url).fragment)["selected_release"] == [named["release_id"]]


def test_saved_view_opens_the_original_from_its_pinned_version(materials, tmp_path, monkeypatch):
    from vks_api.knowledge_views import ViewWrite, save_view

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    install((service, owner, pid, aid, manager), {"audit.md": "# 验收规则\n\n保存在准确版本中的正文。"})
    save_view(
        service, owner, pid, ViewWrite(name="原文筛选", visibility="private", definition={"query": "验收规则"}),
        "save-browser-view",
    )
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login(page, url, pid, aid)
        page.get_by_role("button", name="知识工作台", exact=True).click()
        page.get_by_role("navigation", name="保存视图").get_by_role("button", name="原文筛选").click()
        page.get_by_text("视图管理", exact=True).click()
        page.get_by_role("button", name="将视图保存到新快照", exact=True).click()
        dialog = page.get_by_role("dialog", name="保存快照")
        with page.expect_response(lambda response: response.url.endswith("/versions/workspace")) as pending:
            dialog.get_by_role("button", name="创建保存版", exact=True).click()
        saved = pending.value.json()["data"]
        assert saved["storage_format"] == "state_root"
        page.get_by_role("button", name="查看保存的视图", exact=True).click()
        page.get_by_role("region", name="资料库查询").get_by_role("button", name="验收规则").click()
        page.get_by_role("button", name="打开原文", exact=True).click()
        expect(page.get_by_text("保存在准确版本中的正文。", exact=True)).to_be_visible()
        assert parse_qs(urlsplit(page.url).fragment)["selected_release"] == [saved["release_id"]]
