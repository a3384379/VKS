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
            page.set_viewport_size({"width": 1280, "height": 900})
            reader.get_by_role("button", name="局部引用图").click()
            graph = reader.get_by_role("region", name="局部引用图")
            expect(graph.get_by_role("button", name="公共规则")).to_be_visible()
            assert sum("/document-references/query" in request for request in queries) == 1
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
