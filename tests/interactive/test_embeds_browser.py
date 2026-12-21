"""Studio embed reading and explicit fixed-version editing through a live fixture."""

from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from vks_api.interactive import InteractiveKnowledgeService

from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_materials import activate, materials, stage  # noqa: F401
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path


def test_studio_embed_split_graph_shortcut_and_pinned_edit(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    source = zip_docs(
        [
            ("host.md", "# 阅读示例\n\n## 原文引用\n\n🙂 ![[公共规则#生效条款]]\n\n示例：`![[ignore]]`\n"),
            ("rules.md", "# 公共规则\n\n## 生效条款\n\n准确规则原文。\n"),
        ]
    )
    activate(
        service,
        owner,
        manager,
        pid,
        aid,
        [
            stage(service, owner, manager, pid, aid, "documents", source, filename="embeds.zip"),
        ],
    )
    interactive = InteractiveKnowledgeService(service)
    host, rules = (
        next(item for item in interactive.catalog(owner, pid, aid)["documents"] if item["name"] == name)
        for name in ("阅读示例", "公共规则")
    )
    chapter = interactive.document(owner, pid, host["revision_id"], aid)["sections"][1]
    rule = interactive.document(owner, pid, rules["revision_id"], aid)["sections"][1]
    fixed = manager.checkpoint(owner, pid, aid, "规则基线", str(uuid4()))
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors, queries = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: queries.append(request.url))
            login(page, url, pid, aid, f"&doc={host['revision_id']}&section={chapter['revision_id']}&reader=standard")
            reader = page.locator(".document-reader")
            embed = reader.get_by_role("complementary", name="内容嵌入 · 公共规则 / 生效条款")
            expect(embed).to_contain_text("准确规则原文。")
            assert not any("/document-references/query" in request for request in queries)
            expect(reader.locator(".studio-embed")).to_have_count(1)
            expect(reader).to_contain_text("![[ignore]]")
            split = page.get_by_role("complementary", name="分屏原文")
            opener = embed.get_by_role("button", name="分屏对照")
            opener.click()
            expect(split).to_contain_text("准确规则原文。")
            for width in (1280, 390):
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            split.get_by_role("button", name="关闭对照").click()
            expect(split).to_have_count(0)
            expect(opener).to_be_focused()
            toolbar = page.locator(".contextbar")
            more = toolbar.locator("summary").filter(has_text="高级")
            edit = toolbar.get_by_role("button", name="编辑草稿文档", exact=True)
            batch = toolbar.get_by_role("button", name="批量编辑", exact=True)
            references = toolbar.get_by_role("button", name="文档引用", exact=True)
            graph_action = page.get_by_role("button", name="局部引用图", exact=True)
            graph = page.get_by_role("dialog", name="局部引用图", exact=True)
            expect(graph_action).to_have_count(0)
            for width in (1280, 390):
                page.set_viewport_size({"width": width, "height": 900})
                expect(edit).to_have_count(0)
                expect(batch).to_have_count(0)
                more.press("Enter")
                expect(edit).to_be_visible()
                expect(batch).to_have_count(0)
                assert toolbar.get_by_role("group", name="文档高级操作").evaluate(
                    "e => e.getBoundingClientRect().left >= 0 && e.getBoundingClientRect().right <= innerWidth"
                )
                edit.press("Escape")
                expect(more).to_be_focused()
                expect(edit).to_have_count(0)
                references.click()
                expect(graph_action).to_be_visible()
                position = reader.evaluate("e => e.scrollTop")
                graph_action.click()
                expect(graph.get_by_role("button", name="公共规则")).to_be_visible()
                assert reader.evaluate("e => e.scrollTop") == position
                assert graph.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                page.keyboard.press("Escape")
                expect(graph).to_have_count(0)
                expect(graph_action).to_be_focused()
                page.keyboard.press("Escape")
                expect(references).to_be_focused()
            references.click()
            graph_action.click()
            expect(graph.get_by_role("button", name="公共规则")).to_be_visible()
            graph.get_by_role("button", name="公共规则").click()
            expect(reader.locator(".chapter-selected")).to_have_attribute("id", "section-" + rule["revision_id"])
            page.get_by_role("button", name="返回引用", exact=True).click()
            expect(reader.locator(".chapter-selected")).to_have_attribute("id", "section-" + chapter["revision_id"])
            page.keyboard.press("Control+k")
            expect(page.get_by_role("dialog", name="检索知识")).to_be_visible()
            page.keyboard.press("Escape")
            embed.get_by_role("button", name="编辑嵌入").click()
            editor = page.get_by_role("dialog", name="编辑内容嵌入")
            editor.get_by_label("呈现方式").select_option("pinned")
            editor.get_by_label("来源保存版").select_option(fixed["id"])
            editor.get_by_role("list", name="目标文档").get_by_role("button", name="公共规则").click()
            editor.get_by_label("目标章节", exact=True).select_option(rule["revision_id"])
            editor.get_by_role("button", name="使用此目标", exact=True).click()
            editor.get_by_role("button", name="使用选中的目标", exact=True).click()
            editor.get_by_role("button", name="保存草稿", exact=True).click()
            expect(editor).to_have_count(0)
            expect(embed).to_contain_text("固定 · 保存版")
            embed.get_by_role("button", name="查看来源").click()
            expect(reader.locator(".chapter-selected")).to_have_attribute("id", "section-" + rule["revision_id"])
            assert f"release={fixed['id']}" in page.url
            page.get_by_role("button", name="返回引用", exact=True).click()
            expect(embed).to_contain_text("准确规则原文。")
            assert f"analysis={aid}" in page.url
            from vks_api.readonly_export import html_library, projection

            snapshot = manager.checkpoint(owner, pid, aid, "固定嵌入成品", str(uuid4()))
            latest = next(row for row in interactive.catalog(owner, pid, aid)["documents"] if row["id"] == host["id"])
            with service.db() as s:
                payload, _, _ = projection(service, s, owner, pid, snapshot["id"], {
                    "allowed_source": True, "allowed_confidential": True, "allowed_trace": True,
                })
            exported = tmp_path / "embeds.html"
            exported.write_bytes(html_library(payload))
            offline = browser.new_context(offline=True)
            try:
                library = offline.new_page()
                library.goto(exported.as_uri() + "#doc=" + latest["revision_id"])
                article = library.get_by_role("complementary", name="内容嵌入 · 公共规则 / 生效条款")
                expect(article).to_contain_text("准确规则原文。")
                expect(article).to_contain_text("固定保存版")
                article.get_by_role("button", name="查看来源").click()
                expect(library.get_by_role("dialog", name="固定版原文")).to_contain_text("准确规则原文。")
            finally:
                offline.close()
            assert not errors


def test_nested_split_selects_source_and_returns_keyboard_focus_to_the_host(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    source = zip_docs([
        ("guide.md", "# 办理指南\n\n## 步骤\n\n![[办理规则#条款]]\n"),
        ("rules.md", "# 办理规则\n\n## 条款\n\n第一层原文。\n\n![[凭据说明#材料]]\n"),
        ("source.md", "# 凭据说明\n\n## 材料\n\n第二层原文。\n"),
    ])
    package = stage(service, owner, manager, pid, aid, "documents", source, filename="nested.zip")
    activate(service, owner, manager, pid, aid, [package])
    interactive = InteractiveKnowledgeService(service)
    host = next(doc for doc in interactive.catalog(owner, pid, aid)["documents"] if doc["name"] == "办理指南")
    chapter = interactive.document(owner, pid, host["revision_id"], aid)["sections"][1]
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login(page, url, pid, aid, f"&doc={host['revision_id']}&section={chapter['revision_id']}&reader=standard")
        host_card = page.locator(".document-reader").get_by_role("complementary", name="内容嵌入 · 办理规则 / 条款")
        opener = host_card.locator(":scope > footer").get_by_role("button", name="分屏对照")
        split = page.get_by_role("complementary", name="分屏原文")
        close = split.get_by_role("button", name="关闭对照")

        def expect_visible_focus(button):
            expect(button).to_be_focused()
            # Scroll offsets round to CSS pixels while button edges can be fractional.
            clipped = button.evaluate("""element => new Promise(resolve => {
                const observer = new IntersectionObserver(([entry]) => {
                    observer.disconnect();
                    const full = entry.boundingClientRect, shown = entry.intersectionRect;
                    resolve([full.width - shown.width, full.height - shown.height]);
                });
                observer.observe(element);
            })""")
            assert max(clipped) <= 1, clipped

        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 844})
            opener.press("Enter")
            expect(close).to_be_focused()
            expect(split.get_by_role("heading", name="办理规则", exact=True)).to_be_visible()
            split.get_by_role("button", name="分屏对照").press("Enter")
            expect(split.get_by_role("heading", name="凭据说明", exact=True)).to_be_visible()
            expect(split).to_contain_text("第二层原文。")
            expect_visible_focus(close)
            page.keyboard.press("Enter")
            expect(split).to_have_count(0)
            expect_visible_focus(opener)
            expect(host_card).to_be_visible()
