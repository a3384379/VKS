"""Exact Studio reference navigation and repair against an isolated live API."""

from playwright.sync_api import expect, sync_playwright
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import uid

from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_studio_reference_preview_incoming_repair_and_frozen_navigation(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents", zip_docs([
            ("guide.md", "# 操作说明\n\n## 重试依据\n\n唯一检索标记 远山杉枝 用于确认[准确原文](rules.md#准确规则)。\n\n另见[同名目标](rules.md#重复标题)。\n\n以及[缺失待修](missing.md)。"),
            ("rules.md", "# 公共规范\n\n## 准确规则\n\n这里是准确章节原文。\n\n## 重复标题\n\n第一个不同候选。\n\n## 重复标题\n\n第二个不同候选。"),
        ]), name="测试手册", filename="source.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    interactive = InteractiveKnowledgeService(service)
    docs = {item["name"]: item for item in interactive.catalog(owner, pid, aid)["documents"]}
    a = interactive.document(owner, pid, docs["操作说明"]["revision_id"], aid)
    b = interactive.document(owner, pid, docs["公共规范"]["revision_id"], aid)
    seed = next(item for item in a["sections"] if item["name"] == "重试依据")
    exact = next(item for item in b["sections"] if item["name"] == "准确规则")
    second = [item for item in b["sections"] if item["name"] == "重复标题"][1]
    frozen = manager.checkpoint(owner, pid, aid, "修改前版本", uid())["id"]
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_default_timeout(10000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            login(page, url, pid, aid, f"&doc={a['revision_id']}&section={seed['revision_id']}&reader=standard")
            reader = page.locator(".document-reader")
            source = reader.get_by_role("link", name="准确原文", exact=True)
            source.click()
            preview = page.get_by_role("dialog", name="引用预览")
            expect(preview).to_contain_text("这里是准确章节原文。")
            expect(reader).to_contain_text("操作说明")
            page.keyboard.press("Escape")
            expect(preview).to_have_count(0)
            expect(source).to_be_focused()
            source.click()
            page.go_back()
            expect(preview).to_have_count(0)
            expect(reader.locator(".chapter-selected")).to_have_attribute("id", "section-" + seed["revision_id"])

            source.click()
            preview.get_by_role("button", name="打开原文章节", exact=True).click()
            expect(reader.locator(".chapter-selected")).to_have_attribute("id", "section-" + exact["revision_id"])
            for width in (1280, 736, 390):
                page.set_viewport_size({"width": width, "height": 900})
                toggle = page.get_by_role("button", name="文档引用", exact=True)
                toggle.click()
                refs = page.get_by_role("complementary" if width == 1280 else "dialog", name="文档引用")
                refs.get_by_role("button", name="被引用", exact=True).click()
                expect(refs).to_contain_text("操作说明")
                expect(refs).to_contain_text("重试依据")
                expect(refs).to_contain_text("唯一检索标记")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.keyboard.press("Escape")
                expect(refs).to_have_count(0)
                expect(toggle).to_be_focused()
            page.get_by_role("button", name="返回引用", exact=True).click()
            expect(reader.locator(".chapter-selected")).to_have_attribute("id", "section-" + seed["revision_id"])
            page.set_viewport_size({"width": 1280, "height": 900})

            reader.get_by_role("link", name="同名目标", exact=True).click()
            expect(preview).to_contain_text("目标不唯一")
            preview.get_by_role("button", name="查看引用检查", exact=True).click()
            inspector = page.get_by_role("region", name="引用检查")
            inspector.get_by_role("button", name="查看全部问题", exact=True).click()
            expect(inspector).to_contain_text("找不到目标文档")
            issue = inspector.locator(".reference-problem-list > li").filter(has_text="目标不唯一")
            repair = page.get_by_role("dialog", name="修复引用")

            def bind_second_candidate():
                issue.get_by_role("button", name="选择目标", exact=True).click()
                repair.get_by_role("list", name="目标文档").get_by_role("button", name="公共规范").click()
                repair.get_by_label("目标章节", exact=True).select_option(second["revision_id"])
                expect(repair).to_contain_text("第二个不同候选。")
                expect(repair).not_to_contain_text("第一个不同候选。")
                repair.get_by_role("button", name="使用此目标", exact=True).click()
                repair.get_by_role("button", name="保存修改", exact=True).click()
                expect(repair).to_have_count(0)
                expect(issue).to_have_count(0)

            bind_second_candidate()
            page.get_by_role("button", name="撤销本次修改", exact=True).click()
            expect(issue).to_have_count(1)
            bind_second_candidate()
            page.get_by_role("button", name="查看修改", exact=True).click()
            reader.get_by_role("link", name="同名目标", exact=True).click()
            expect(preview).to_contain_text("第二个不同候选。")
            preview.get_by_role("button", name="打开原文章节", exact=True).click()
            expect(reader.locator(".chapter-selected")).to_have_attribute("id", "section-" + second["revision_id"])

            page.get_by_role("button", name="检索知识", exact=True).click()
            search = page.get_by_role("dialog", name="检索知识")
            checkbox = search.get_by_label("补充引用内容")
            expect(checkbox).not_to_be_checked()
            search.get_by_role("searchbox", name="检索词").fill("远山杉枝")
            search.get_by_role("button", name="检索", exact=True).click()
            expect(search).to_contain_text("重试依据")
            expect(search).not_to_contain_text("沿引用补充")
            checkbox.check()
            expect(search).to_contain_text("沿引用补充")
            expect(search).to_contain_text("重试依据 → 引用 → 公共规范")
            page.keyboard.press("Escape")
            page.go_back()
            expect(reader).to_contain_text("操作说明")
            open_editor = page.get_by_role("button", name="编辑草稿文档", exact=True)
            open_editor.click()
            editor = page.get_by_role("dialog", name="编辑草稿文档")
            markdown = editor.get_by_role("textbox", name="Markdown 正文")
            initial_markdown = markdown.input_value()
            markdown.fill(initial_markdown + "\n\n新插入引用 ")
            markdown.press("End")
            editor.get_by_role("button", name="插入引用", exact=True).click()
            editor.get_by_role("list", name="目标文档").get_by_role("button", name="公共规范").click()
            editor.get_by_label("目标章节", exact=True).select_option(exact["revision_id"])
            editor.get_by_role("button", name="使用此目标", exact=True).click()
            editor.get_by_role("button", name="插入选中的引用", exact=True).click()
            assert "[准确规则](vks:document/" in markdown.input_value()
            editor.get_by_role("button", name="保存草稿", exact=True).click()
            expect(editor).to_have_count(0)
            reader.get_by_role("link", name="准确规则", exact=True).click()
            expect(preview).to_contain_text("这里是准确章节原文。")
            page.keyboard.press("Escape")

            open_editor.click()
            pending = markdown.input_value() + "\n\n本窗口保留输入。"
            markdown.fill(pending)
            latest = next(item for item in interactive.catalog(owner, pid, aid)["documents"] if item["id"] == a["id"])
            source = interactive.document(owner, pid, latest["revision_id"], aid, native=False)
            service.save_document(owner, a["id"], {
                "analysis_set_id": aid,
                "base_revision_id": source["revision_id"],
                "markdown": source["content"] + "\n\n另一个会话已写入。",
            }, str(source["row_version"]))
            editor.get_by_role("button", name="保存草稿", exact=True).click()
            expect(editor.get_by_role("alert")).to_contain_text("当前输入已保留")
            expect(markdown).to_have_value(pending)
            editor.get_by_role("button", name="刷新工作区", exact=True).click()
            expect(editor).to_contain_text("另一个会话已写入。")
            expect(markdown).to_have_value(pending)
            page.keyboard.press("Escape")

            page.goto(url + f"/#project={pid}&analysis={aid}&view=documents&doc={b['revision_id']}&reader=standard")
            open_editor.click()
            edited_target = markdown.input_value().replace(
                "## 准确规则\n\n这里是准确章节原文。",
                "## 更新后的章节标题\n\n完全改写的规则内容验证。",
            )
            markdown.fill(edited_target)
            editor.get_by_role("button", name="保留章节身份", exact=True).click()
            mapping = editor.get_by_role("region", name="章节身份映射")

            def preserve_identity(parse_label):
                mapping.get_by_role("button", name=parse_label, exact=True).click()
                mapping.get_by_role("button", name="添加章节映射", exact=True).click()
                old = mapping.get_by_role("combobox", name="原章节 1", exact=True)
                new = mapping.get_by_role("combobox", name="新版章节 1", exact=True)
                old.select_option(old.locator("option").filter(has_text="准确规则").get_attribute("value"))
                new.select_option(new.locator("option").filter(has_text="更新后的章节标题").get_attribute("value"))

            preserve_identity("解析本次编辑的章节")
            markdown.fill(edited_target.replace("完全改写的规则内容验证。", "二次改写的规则内容验证。"))
            expect(editor.get_by_role("button", name="保存草稿", exact=True)).to_be_disabled()
            preserve_identity("重新解析章节")
            editor.get_by_role("button", name="保存草稿", exact=True).click()
            expect(editor).to_have_count(0)
            current_source = next(item for item in interactive.catalog(owner, pid, aid)["documents"] if item["id"] == a["id"])
            page.goto(url + f"/#project={pid}&analysis={aid}&view=documents&doc={current_source['revision_id']}&reader=standard")
            reader.get_by_role("link", name="准确规则", exact=True).click()
            expect(preview).to_contain_text("更新后的章节标题")
            expect(preview).to_contain_text("二次改写的规则内容验证。")
            expect(preview).to_contain_text("目标内容已变化")
            comparison = preview.get_by_role("region", name="目标原文对比")
            comparison.get_by_role("button", name="对比目标原文", exact=True).click()
            expect(comparison).to_contain_text("这里是准确章节原文。")
            expect(comparison).to_contain_text("二次改写的规则内容验证。")
            page.keyboard.press("Escape")

            page.goto(url + f"/#project={pid}&release={frozen}&view=documents&doc={a['revision_id']}&reader=standard")
            reader.get_by_role("link", name="同名目标", exact=True).click()
            expect(preview).to_contain_text("目标不唯一")
            page.keyboard.press("Escape")
            reader.get_by_role("link", name="准确原文", exact=True).click()
            expect(preview).to_contain_text("这里是准确章节原文。")
            expect(preview).not_to_contain_text("二次改写的规则内容验证。")
            page.keyboard.press("Escape")
            expect(page.get_by_role("button", name="编辑草稿文档", exact=True)).to_have_count(0)
            assert not errors
        finally:
            browser.close()
