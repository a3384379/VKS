"""Exact Studio reference navigation and repair against an isolated live API."""

from playwright.sync_api import expect, sync_playwright
from vks_api.document_references import DocumentReferenceService
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import uid
from vks_api.project_tools import DocumentWrite, ProjectTools

from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_reference_management_retries_the_same_revision_after_a_transient_error(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        "# 重试手册\n\n[规则引用](#规则)\n\n## 规则\n\n重试后可读取。",
        filename="retry.md",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    [document] = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"]
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page()
        attempts = []

        def load_document(route):
            attempts.append(route.request.url)
            if len(attempts) == 1:
                route.fulfill(status=503, json={"error": {"message": "暂时无法读取原文"}})
            else:
                route.continue_()

        page.route(f"**/interactive/documents/{document['revision_id']}?*", load_document)
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=links&reference_tab=documents")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        panel = page.locator(".reference-management")
        alert = panel.get_by_role("alert")
        expect(alert).to_contain_text("暂时无法读取原文")
        selected = panel.get_by_label("文档", exact=True)
        expect(selected).to_have_value(document["id"])
        alert.get_by_role("button", name="重试读取", exact=True).click()
        expect(alert).to_have_count(0)
        expect(panel).to_contain_text("规则引用")
        expect(selected).to_have_value(document["id"])
        assert len(attempts) == 2 and attempts[0] == attempts[1]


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
            issue = inspector.get_by_role("row").filter(has_text="目标不唯一")
            repair = page.get_by_role("dialog", name="修复引用")

            def bind_second_candidate(competing_edit=False):
                issue.get_by_role("button", name="手动修复", exact=True).click()
                repair.get_by_role("list", name="目标文档").get_by_role("button", name="公共规范").click()
                repair.get_by_label("目标章节", exact=True).select_option(second["revision_id"])
                expect(repair).to_contain_text("第二个不同候选。")
                expect(repair).not_to_contain_text("第一个不同候选。")
                repair.get_by_role("button", name="使用此目标", exact=True).click()
                if competing_edit:
                    service.save_document(owner, a["id"], {
                        "analysis_set_id": aid,
                        "base_revision_id": a["revision_id"],
                        "markdown": a["content"] + "\n\n其他会话补充的来源说明。",
                    }, str(a["row_version"]))
                    repair.get_by_role("button", name="保存修改", exact=True).click()
                    expect(repair.get_by_role("alert")).to_contain_text("当前输入已保留")
                    expect(repair.get_by_role("button", name="重试保存")).to_be_disabled()
                    repair.get_by_role("button", name="刷新工作区").click()
                    expect(repair).to_contain_text("其他会话补充的来源说明。")
                    repair.get_by_role("button", name="确认使用最新版本").click()
                    expect(repair).to_contain_text("已选择 · 重复标题")
                repair.get_by_role("button", name="保存修改", exact=True).click()
                expect(repair).to_have_count(0)
                expect(issue).to_have_count(0)

            bind_second_candidate(competing_edit=True)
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
            checkbox = search.get_by_label("关联引用")
            expect(checkbox).to_be_checked()
            checkbox.uncheck()
            search.get_by_role("searchbox", name="检索词").fill("远山杉枝")
            search.get_by_role("button", name="检索", exact=True).click()
            expect(search).to_contain_text("重试依据")
            expect(search).not_to_contain_text("引用依据")
            checkbox.check()
            expect(search).to_contain_text("引用依据")
            expect(search).to_contain_text("重试依据 → 引用 → 公共规范")
            page.keyboard.press("Escape")
            page.go_back()
            expect(reader).to_contain_text("操作说明")
            open_editor = page.get_by_role("button", name="编辑草稿文档", exact=True)
            page.locator(".document-advanced-tools summary").click()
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

            page.locator(".document-advanced-tools summary").click()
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
            confirm = editor.get_by_role("button", name="确认合并并使用最新版本")
            expect(confirm).to_be_disabled()
            markdown.fill(pending + "\n\n另一个会话已写入。")
            confirm.click()
            editor.get_by_role("button", name="保存草稿", exact=True).click()
            expect(editor).to_have_count(0)
            expect(reader).to_contain_text("本窗口保留输入。")
            expect(reader).to_contain_text("另一个会话已写入。")
            expect(reader).to_contain_text("其他会话补充的来源说明。")

            page.goto(url + f"/#project={pid}&analysis={aid}&view=documents&doc={b['revision_id']}&reader=standard")
            page.locator(".document-advanced-tools summary").click()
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



def test_studio_excluded_links_and_conflicting_retarget(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents", zip_docs([
            ("source.md", '# Source\n\n[排除的 Markdown](a.md?case=x&amp;y)\n\n原句 <a href="a.md?case=x&amp;y">排除的 HTML</a>。\n\n[待选择](missing.md)'),
            ("a.md", "# Available A\n\n目标甲的正文。"),
            ("b.md", "# Available B\n\n目标乙的正文。"),
        ]), filename="docs.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    interactive = InteractiveKnowledgeService(service)
    refs = DocumentReferenceService(service)
    tools = ProjectTools(service)

    def current():
        catalog = interactive.catalog(owner, pid, aid)
        docs = {item["name"]: item for item in catalog["documents"]}
        source = interactive.document(owner, pid, docs["Source"]["revision_id"], aid, native=False)
        rows = refs.query(owner, pid, {
            "analysis_set_id": aid, "document_id": source["id"], "revision_id": source["revision_id"],
            "include_excluded": True,
        })["items"]
        return catalog, docs, source, rows

    def apply(catalog, source, patches):
        tools.save_document(owner, pid, DocumentWrite(
            analysis_set_id=aid, document_id=source["id"], base_revision_id=source["revision_id"],
            row_version=source["row_version"], expected_selection_version=catalog["selection_version"],
            markdown=source["content"], reference_patches=patches,
        ), uid())

    catalog, docs, source, rows = current()
    assert len(rows) == 3
    apply(catalog, source, [
        {"op": "exclude", "reference_id": row["reference_id"],
         "expected_source_declaration_sha256": row["source_declaration_sha256"]}
        for row in rows if row.get("href", row["raw_href"]) == "a.md?case=x&y"
    ])
    catalog, docs, source, rows = current()
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            login(page, url, pid, aid, f"&doc={source['revision_id']}&reader=standard")
            reader = page.locator(".document-reader")
            preview = page.get_by_role("dialog", name="引用预览")
            for label in ("排除的 Markdown", "排除的 HTML"):
                link = reader.get_by_role("link", name=label, exact=True)
                link.focus()
                page.keyboard.press("Enter")
                expect(preview).to_contain_text("已排除")
                expect(preview.locator("code")).to_have_text("a.md?case=x&amp;y")
                expect(preview).not_to_contain_text("目标甲的正文")
                expect(preview.get_by_role("button", name="打开原文文档")).to_have_count(0)
                expect(preview.get_by_role("button", name="查看引用检查")).to_be_visible()
                assert preview.evaluate("el => el.scrollWidth <= el.clientWidth")
                page.keyboard.press("Escape")
                expect(link).to_be_focused()
            reader.get_by_role("link", name="待选择").click()
            preview.get_by_role("button", name="查看引用检查").click()
            page.get_by_role("button", name="手动修复", exact=True).click()
            repair = page.get_by_role("dialog", name="修复引用")
            repair.get_by_role("list", name="目标文档").get_by_role("button", name="Available B").click()
            repair.get_by_role("button", name="使用此目标").click()
            row = next(row for row in rows if row["raw_href"] == "missing.md")
            apply(catalog, source, [{
                "op": "bind", "reference_id": row["reference_id"],
                "expected_source_declaration_sha256": row["source_declaration_sha256"],
                "target": {"document_revision_id": docs["Available A"]["revision_id"]},
            }])
            repair.get_by_role("button", name="保存修改").click()
            expect(repair.get_by_role("alert")).to_contain_text("当前输入已保留")
            held_refresh = []
            page.route("**/interactive/catalog?*", lambda route: held_refresh.append(route), times=1)
            with page.expect_request(lambda request: "/interactive/catalog?" in request.url):
                repair.get_by_role("button", name="刷新工作区").click()
            expect(repair.get_by_role("button", name="正在刷新…")).to_be_disabled()
            held_refresh.pop().continue_()
            expect(repair.get_by_role("region", name="保存冲突")).to_contain_text("Available A")
            repair.get_by_role("button", name="确认使用最新版本").click()
            expect(repair.get_by_role("button", name="保存修改")).to_be_disabled()
            expect(repair).to_contain_text("重新选择要绑定的目标")
            assert repair.evaluate("el => el.scrollWidth <= el.clientWidth")
            repair.get_by_role("list", name="目标文档").get_by_role("button", name="Available B").click()
            repair.get_by_role("button", name="使用此目标").click()
            held_save = []
            page.route("**/interactive/tools/document/save", lambda route: held_save.append(route), times=1)
            with page.expect_request(lambda request: request.url.endswith("/interactive/tools/document/save")):
                repair.get_by_role("button", name="保存修改").click()
            expect(repair.get_by_role("button", name="正在保存…")).to_be_disabled()
            page.keyboard.press("Escape")
            expect(repair).to_be_visible()
            held_save.pop().continue_()
            expect(repair).to_have_count(0)
            assert next(r for r in current()[3] if r["reference_id"] == row["reference_id"])["target_document_revision_id"] == docs["Available B"]["revision_id"]
        finally:
            browser.close()


def test_math_is_literal_and_repeated_autolinks_preview_the_exact_occurrence(materials, tmp_path, monkeypatch):
    from urllib.parse import quote

    from vks_api.models import Entity
    from vks_api.readonly_export import html_library, projection
    from vks_connect.library import read_library

    from tests.documents.test_reference_core import documents, edit_source, install, patch_for, reference_query

    web, service, actor, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, actor, pid, aid, manager
    install(workspace, {"source.md": "# Source", "rules.md": "# Rules\n\n目标规则原文。"})
    docs = documents(workspace)
    with service.db() as session:
        key = session.get(Entity, docs["Rules"]["entity_id"]).stable_key
    href = "vks:document/" + quote(key, safe="")
    body = (
        "# Source\n\n🪶 $" + r"\text{[inline](rules.md)}" + "$。\n\n$$\n"
        + r"\text{[formula](rules.md)}" + "\n$$\n\n"
        + f"金额 $5。见 [real](rules.md)。两个出现 <{href}> 与 <{href}>。"
    )
    edit_source(workspace, docs["Source"], "write-links", body)
    src = documents(workspace)["Source"]
    items = reference_query(workspace, src)["items"]
    assert len(items) == 3
    first, second = sorted((row for row in items if row["raw_href"] == href),
                           key=lambda row: row["source_range"]["start_offset"])
    edit_source(workspace, src, "exclude-first", reference_patches=[patch_for(first, "exclude")])
    src = documents(workspace)["Source"]
    snapshot = manager.checkpoint(actor, pid, aid, "Frozen occurrences", "save-links")
    with service.db() as session:
        payload, _, _ = projection(service, session, actor, pid, snapshot["id"], {
            "allowed_source": True, "allowed_confidential": True, "allowed_trace": True,
        })
    assert payload["document_references"]["source_parser_version"] == 3
    file = tmp_path / "frozen.html"
    file.write_bytes(html_library(payload))
    library, _ = read_library(file)
    assert library.references.state == "ready"
    assert len(library.references.rows) == 3

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        try:
            page = browser.new_page()
            login(page, url, pid, aid, f"&doc={src['entity_revision_id']}&reader=standard")
            for offline in (False, True):
                if offline:
                    page.goto(file.as_uri() + "#doc=" + src["entity_revision_id"])
                reader = page if offline else page.locator(".document-reader")
                preview = page.get_by_role("dialog", name="引用原文" if offline else "引用预览")
                expect(reader.get_by_role("link", name="real", exact=True)).to_be_visible()
                expect(reader.locator(".katex")).to_have_count(2)
                expect(reader.get_by_role("link", name="inline", exact=True)).to_have_count(0)
                expect(reader.get_by_role("link", name="formula", exact=True)).to_have_count(0)
                occurrences = reader.get_by_role("link", name=href, exact=True)
                expect(occurrences).to_have_count(2)
                if offline:
                    assert occurrences.evaluate_all("rows => rows.map(row => row.dataset.vksReference)") == [
                        first["reference_id"], second["reference_id"],
                    ]
                occurrences.first.click()
                expect(preview).to_contain_text("已排除")
                page.keyboard.press("Escape")
                occurrences.last.click()
                expect(preview).to_contain_text("Rules")
                expect(preview).not_to_contain_text("已排除")
                page.keyboard.press("Escape")
        finally:
            browser.close()


def test_studio_old_snapshot_without_index_preserves_full_document_preview(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents", zip_docs([
            ("source.md", "# 来源指南\n\n请看[旧版目标](target.md#关键规则)。"),
            ("target.md", "# 目标手册\n\n## 上下文\n\n较前的完整资料。\n\n## 关键规则\n\n目标准确原文。"),
        ]), name="旧版合成手册", filename="legacy.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    documents = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"]
    source = next(doc for doc in documents if doc["name"] == "来源指南")
    target = next(doc for doc in documents if doc["name"] == "目标手册")
    detail = InteractiveKnowledgeService(service).document(owner, pid, target["revision_id"], aid)
    section = next(row for row in detail["sections"] if row["name"] == "关键规则")
    # The pre-4.0 shape retains its frozen materials without a reference extension.
    with monkeypatch.context() as old_version:
        old_version.setattr("vks_api.document_references.freeze_snapshot", lambda *args, **kwargs: (None, {}))
        release = manager.checkpoint(owner, pid, aid, "旧版保存版", uid())["id"]

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            login(page, url, pid, aid, f"&doc={source['revision_id']}&reader=standard")
            page.goto(url + f"/#project={pid}&release={release}&view=documents&doc={source['revision_id']}&reader=standard")
            link = page.get_by_role("link", name="旧版目标", exact=True)
            preview = page.get_by_role("dialog", name="文档预览")
            link.click()
            expect(preview).to_contain_text("较前的完整资料。")
            expect(preview).to_contain_text("目标准确原文。")
            expect(page.get_by_role("dialog", name="引用预览")).to_have_count(0)
            page.go_back()
            expect(preview).to_have_count(0)
            expect(link).to_be_visible()
            link.click()
            preview.get_by_role("button", name="打开文档原文", exact=True).click()
            expect(page.locator(".document-reader .chapter-selected")).to_have_attribute("id", "section-" + section["revision_id"])
            page.get_by_role("button", name="返回引用", exact=True).click()
            expect(link).to_be_visible()
        finally:
            browser.close()


def test_stale_draft_document_bookmark_recovers_same_document_and_saved_link_stays_exact(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        zip_docs([("source.md", "# Bookmarked document\n\nOld body for this document.")]), filename="docs.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    interactive = InteractiveKnowledgeService(service)
    published = manager.checkpoint(owner, pid, aid, "Before document edit", uid())["id"]
    old = interactive.catalog(owner, pid, aid)["documents"][0]
    body = interactive.document(owner, pid, old["revision_id"], aid)
    saved = service.save_document(owner, old["id"], {
        "analysis_set_id": aid, "base_revision_id": old["revision_id"],
        "markdown": "# Bookmarked document\n\nUpdated body from the same document.",
    }, str(body["row_version"]))
    assert saved["entity_revision_id"] != old["revision_id"]

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page()
            resolve = []
            page.on("request", lambda request: resolve.append(request.url) if "/current-location?" in request.url else None)
            login(page, url, pid, aid, f"&doc={old['revision_id']}&reader=standard")
            reader = page.locator(".document-reader")
            expect(reader.get_by_text("Updated body from the same document.", exact=True)).to_be_visible()
            assert f"doc={saved['entity_revision_id']}" in page.url and len(resolve) == 1

            page.goto(url + f"/#project={pid}&release={published}&view=documents&doc={old['revision_id']}&reader=standard")
            expect(reader.get_by_text("Old body for this document.", exact=True)).to_be_visible()
            assert f"doc={old['revision_id']}" in page.url and len(resolve) == 1
        finally:
            browser.close()


def test_reference_table_pagination_and_ai_suggestion_confirmation(materials, tmp_path, monkeypatch):
    import json

    from vks_api import ai_gateway
    from vks_api.association_inference import response_for

    from tests.interactive.test_business_graph_gap_ai import configure

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    links = "\n\n".join(f"[待修引用 {i}](missing-{i}.md)" for i in range(21))
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        zip_docs([
            ("source.md", "# 引用原文\n\n[收费规则](old.md)\n\n" + links),
            ("target.md", "# 收费规则\n\n这是新位置的收费规则。"),
        ]),
        filename="pagination.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    configure(service, pid)
    requests = []

    def suggest(config, body):
        data = json.loads(body["input"][1]["content"])
        assert data["link"] == "收费规则"
        match = next(c for c in data["candidates"] if c["document"] == "收费规则")
        requests.append(match["id"])
        return response_for({"candidate": match["id"], "reason": "标题和规则内容吻合。"}, "responses", (140, 25), ())

    monkeypatch.setattr(ai_gateway, "request_model", suggest)
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as p,
        p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=links&reference_tab=check")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        inspector = page.get_by_role("region", name="引用检查")
        pager = inspector.get_by_role("navigation", name="引用分页")
        expect(pager).to_contain_text("第 1 / 3 页")
        expect(inspector).to_contain_text("22 条引用 · 当前 1–10 条")
        pager.get_by_role("spinbutton", name="跳转引用页").fill("3")
        pager.get_by_role("button", name="跳转", exact=True).click()
        expect(inspector).to_contain_text("22 条引用 · 当前 21–22 条")
        expect(pager.get_by_role("button", name="下一页")).to_be_disabled()
        pager.get_by_role("combobox", name="每页引用条数").select_option("20")
        expect(pager).to_contain_text("第 1 / 2 页")
        issue = inspector.get_by_role("row").filter(has=page.get_by_role("button", name="收费规则", exact=False))
        issue.get_by_role("button", name="AI 匹配", exact=True).click()
        repair = page.get_by_role("dialog", name="修复引用")
        expect(repair).to_contain_text("标题和规则内容吻合。")
        expect(repair).to_contain_text("这是新位置的收费规则。")
        before = DocumentReferenceService(service).check(owner, pid, {"analysis_set_id": aid})["summary"]
        assert before["unresolved_reference_count"] == 22 and len(requests) == 1
        repair.get_by_role("button", name="保存修改", exact=True).click()
        expect(repair).to_have_count(0)
        expect(inspector).to_contain_text("21 条引用 · 当前 1–20 条")
        inspector.get_by_role("button", name="批量修复可确定引用").click()
        receipt = inspector.get_by_role("complementary", name="本次批量修复结果")
        expect(receipt).to_contain_text("本次修复 0 条")
        expect(receipt).to_contain_text("剩余 21 条需处理")
        receipt.get_by_role("button", name="找不到目标文档 21").click()
        expect(inspector.get_by_role("combobox", name="问题类型")).to_have_value("missing_document")
        expect(inspector).to_contain_text("21 条引用 · 当前 1–20 条")

        tabs = page.get_by_role("navigation", name="知识管理分类")
        expect(tabs.locator("button")).to_have_text(["原型关联", "图谱管理", "自动维护", "资料同步"])
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=links&reference_tab=documents")
        references = page.get_by_role("region", name="文档引用", exact=True)
        references.get_by_role("combobox", name="文档", exact=True).select_option(label="引用原文")
        table = references.get_by_role("table")
        row = table.get_by_role("row").filter(has_text="收费规则").first
        status = row.get_by_text("可定位", exact=True)
        preview = row.get_by_role("button", name="预览", exact=True)
        expect(status).to_be_visible()
        expect(preview).to_be_visible()
        status_box, preview_box = status.bounding_box(), preview.bounding_box()
        assert status_box["width"] > status_box["height"] and status_box["x"] + status_box["width"] < preview_box["x"]

        page.set_viewport_size({"width": 390, "height": 840})
        expect(row).to_be_visible()
        assert references.evaluate("node => node.getBoundingClientRect().left >= 0 && node.getBoundingClientRect().right <= innerWidth")
        assert table.evaluate("node => node.scrollWidth <= node.parentElement.clientWidth + 1")
        assert preview.evaluate("node => node.getBoundingClientRect().right <= innerWidth")
        preview.click()
        expect(page.get_by_role("dialog", name="引用预览")).to_be_visible()


def test_task_drawer_displays_exact_reference_receipt_and_old_history(materials, tmp_path, monkeypatch):
    from vks_api import document_references as core

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    material = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        "# 指引\n\n[本章](#指引)\n\n[缺失资料](absent.md)", filename="guide.md",
    )
    test_materials.activate(service, owner, manager, pid, aid, [material])
    with service.db() as s:
        older = service._new_job(s, owner, pid, "document_reference_rebuild", {"analysis_set_id": aid})
        older.state = "succeeded"
        older.result_json = {"index_state": "ready"}
    monkeypatch.setattr(core, "REBUILD_INLINE_LIMIT", 0)
    job = DocumentReferenceService(service).rebuild(owner, pid, aid)
    service.process_job(job["job_id"])

    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as p,
        p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 880})
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=links&reference_tab=check")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        page.get_by_role("button", name="项目任务").click()
        drawer = page.get_by_role("dialog", name="项目任务")
        drawer.get_by_role("button", name="已完成", exact=True).click()
        cards = drawer.get_by_role("listitem").filter(has_text="文档引用检查与修复")
        expect(cards).to_have_count(2)
        expect(cards.first.get_by_role("definition")).to_have_text(["0", "1", "2", "1"])
        cards.first.get_by_role("button", name="任务详情").click()
        detail = page.get_by_role("dialog", name="文档引用检查与修复")
        expect(detail.get_by_role("region", name="执行结果")).to_contain_text("缺失资料")
        expect(detail).to_contain_text("找不到目标文档 1 条")
        assert detail.evaluate("el => el.scrollWidth <= el.clientWidth")
        detail.get_by_role("button", name="关闭详情").click()
        page.route(f"**/jobs/{older.id}?*", lambda route: route.fulfill(
            status=503, json={"error": {"message": "任务详情暂不可用"}},
        ), times=1)
        cards.last.get_by_role("button", name="任务详情").click()
        expect(page.get_by_role("alert")).to_contain_text("任务详情暂不可用")
        page.get_by_role("button", name="重新读取", exact=True).click()
        expect(detail).to_contain_text("此历史任务保留了索引状态")
        expect(detail.get_by_role("region", name="执行结果").get_by_role("definition")).to_have_count(0)


def test_batch_ai_repairs_all_pages_without_confirmation(materials, tmp_path, monkeypatch):
    import json

    from vks_api import ai_gateway
    from vks_api.association_inference import response_for

    from tests.interactive.test_business_graph_gap_ai import configure

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    links = "\n\n".join(f"[收费规则 {i}](missing-{i}.md)" for i in range(103))
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        zip_docs([
            ("source.md", "# 引用原文\n\n" + links),
            ("other.md", "# 另一篇\n\n[收费规则 103](missing.md)"),
            ("target.md", "# 收费规则\n\n收费标准。"),
        ]),
        filename="batch.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    configure(service, pid)
    calls = []

    def suggest(config, body):
        data = json.loads(body["input"][1]["content"])
        calls.append(data["link"])
        match = next(c for c in data["candidates"] if c["document"] == "收费规则")
        candidate = None if data["link"] == "收费规则 2" else match["id"]
        if data["link"] == "收费规则 3" and calls.count(data["link"]) == 1:
            candidate = 999
        return response_for({"candidate": candidate, "reason": "核对标题。"}, "responses", (140, 25), ())

    monkeypatch.setattr(ai_gateway, "request_model", suggest)
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as p,
        p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=links&reference_tab=check")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        inspector = page.get_by_role("region", name="引用检查")
        expect(inspector).to_contain_text("104 条引用")
        inspector.get_by_role("button", name="AI 批量匹配").click()
        result = inspector.get_by_role("complementary", name="AI 批量匹配结果")
        expect(result).to_contain_text("AI 匹配完成", timeout=60000)
        expect(result).to_contain_text("已保存 102 条 · 未匹配 1 条 · 失败 1 条")
        expect(inspector).to_contain_text("2 条引用 · 当前")
        assert len(calls) == len(set(calls)) == 104
        result.get_by_role("button", name="仅重试失败项").click()
        expect(result).to_contain_text("已保存 1 条 · 未匹配 0 条 · 失败 0 条")
        expect(inspector).to_contain_text("1 条引用 · 当前")
        assert len(calls) == 105 and calls[-1] == "收费规则 3"
        check = DocumentReferenceService(service).check(owner, pid, {"analysis_set_id": aid})
        assert check["summary"]["unresolved_reference_count"] == 1
        assert check["items"][0]["link_text"] == "收费规则 2"


def test_batch_ai_stops_after_current_section_and_respects_filters(materials, tmp_path, monkeypatch):
    import json
    from threading import Event

    from vks_api import ai_gateway
    from vks_api.association_inference import response_for

    from tests.interactive.test_business_graph_gap_ai import configure

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        zip_docs([
            ("source.md", ("# 规则索引\n\n[收费规则](#old)\n\n[收费规则二](#old2)\n\n"
             "[文档](lost.md)\n\n## 收费规则\n\n规则内容")),
            ("other.md", "# 另一篇\n\n[其他](#missing)"),
        ]),
        filename="sections.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    configure(service, pid)
    calls = []
    resume = Event()

    def suggest(config, body):
        data = json.loads(body["input"][1]["content"])
        calls.append(data["link"])
        match = next(c for c in data["candidates"] if c["heading"] == "收费规则")
        assert resume.wait(15)
        return response_for({"candidate": match["id"], "reason": "章节相符。"}, "responses", (140, 25), ())

    monkeypatch.setattr(ai_gateway, "request_model", suggest)
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as p,
        p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 840})
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=links&reference_tab=check")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        inspector = page.get_by_role("region", name="引用检查")
        inspector.get_by_label("文档", exact=True).select_option(label="规则索引")
        inspector.get_by_label("问题类型").select_option("missing_section")
        expect(inspector).to_contain_text("2 条引用 · 当前")
        inspector.get_by_role("button", name="AI 批量匹配").click()
        result = inspector.get_by_role("complementary", name="AI 批量匹配结果")
        try:
            expect(result).to_contain_text("AI 正在匹配")
            expect(result).to_contain_text("已处理 0 / 2 条")
            inspector.get_by_role("button", name="停止匹配").click()
        finally:
            resume.set()
        expect(result).to_contain_text("已停止")
        expect(result).to_contain_text("已保存 1 条")
        expect(inspector).to_contain_text("1 条引用 · 当前")
        assert len(calls) == 1 and calls[0].startswith("收费规则")
        assert inspector.evaluate("node => node.getBoundingClientRect().right <= innerWidth")
        check = DocumentReferenceService(service).check(owner, pid, {"analysis_set_id": aid})
        assert check["summary"]["unresolved_reference_count"] == 3
