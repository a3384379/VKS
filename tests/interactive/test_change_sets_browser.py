"""Studio batch editing against a real isolated API and browser."""

from playwright.sync_api import expect, sync_playwright

from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_studio_prepares_applies_and_restores_document_batch(materials, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from vks_api import knowledge_assessments
    from vks_api.knowledge_evidence import EvidenceCollect, collect_evidence

    from tests.documents.test_reference_core import documents, reference_query

    web, service, actor, manager, projects = materials
    pid, aid = projects[0]
    docs = [
        ("a.md", "# 业务说明\n\n[规则](b.md#规则)"),
        ("b.md", "# 公共规则\n\n## 规则\n\n旧规则"),
    ]
    package = test_materials.stage(
        service, actor, manager, pid, aid, "documents", zip_docs(docs), name="批量资料", filename="batch.zip",
    )
    test_materials.activate(service, actor, manager, pid, aid, [package])
    work = service, actor, pid, aid, manager
    [reference] = reference_query(work, documents(work)["业务说明"], direction="outgoing")["items"]
    token = service.create_token(actor, pid, {
        "name": "Synthetic assessment service", "scopes": ["knowledge:read", "knowledge:edit"],
    })["token"]
    evaluator = service.authenticate(token, "token")
    pack = collect_evidence(service, evaluator, pid, EvidenceCollect(
        analysis_set_id=aid, question="旧规则", reference_depth=0,
    ).model_dump(mode="json", exclude_none=True))
    evidence = next(
        item for item in pack["items"] if item["source"].get("section_revision_id") == reference["target_section_revision_id"]
    )
    monkeypatch.setattr(knowledge_assessments, "graph_question", lambda *_: (
        SimpleNamespace(question="当前规则？", missing_evidence="规则原文"),
        [{
            "document_revision_id": reference["target_document_revision_id"],
            "section_revision_id": reference["target_section_revision_id"],
        }],
    ))
    with service.db() as s:
        assessment = knowledge_assessments.save_assessment(service, s, evaluator, pid, {
            "graph_release_id": str(uuid4()), "graph_key": "graph", "gap_key": "rule", "pack_id": pack["pack_id"],
            "answerability": "answerable", "reason": "准确引用原规则", "evaluator_version": "synthetic",
            "quotes": [{"pack_id": pack["pack_id"], "item_id": evidence["item_id"], "quote": "旧规则"}],
        })
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=changes")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        panel = page.get_by_role("region", name="批量编辑", exact=True)
        expect(panel).to_be_visible()
        expect(panel.get_by_role("heading", name="批量编辑")).to_be_visible()
        expect(panel.get_by_role("button", name="生成变更计划")).to_be_disabled()
        expect(panel.get_by_role("button", name="加入批次：业务说明")).to_be_visible()
        nav = page.get_by_role("navigation", name="知识工作台功能")
        for label in ("资料库", "自动维护", "批量编辑", "资料同步"):
            expect(nav.get_by_role("button", name=label)).to_be_in_viewport(ratio=0.99)
        for width in (390, 1024, 1900):
            page.set_viewport_size({"width": width, "height": 844})
            icon = panel.locator(".document-change-filter svg").bounding_box()
            field = panel.get_by_label("筛选文档").bounding_box()
            assert abs(icon["y"] + icon["height"] / 2 - field["y"] - field["height"] / 2) < 1
            assert icon["x"] + icon["width"] < field["x"] + 34
            assert field["height"] >= 36
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=tmp_path / "batch-edit-mobile-initial.png", animations="disabled")
        page.set_viewport_size({"width": 1440, "height": 900})
        page.screenshot(path=tmp_path / "batch-edit-desktop.png", animations="disabled")
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.get_by_role("dialog")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        panel.get_by_label("筛选文档").fill("业务")
        expect(panel.get_by_role("button", name="加入批次：公共规则")).to_have_count(0)
        panel.get_by_role("button", name="加入批次：业务说明").press("Enter")
        panel.get_by_label("准备方式").select_option("model")
        panel.get_by_label("修改目标").fill("依据「公共规则」补充说明")
        panel.get_by_role("button", name="预览候选依据").click()
        expect(panel.get_by_text("候选依据 ·", exact=False)).to_be_visible(timeout=15000)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        panel.get_by_label("修改目标").fill("")
        expect(panel.get_by_text("候选依据 ·", exact=False)).to_have_count(0)
        panel.get_by_label("准备方式").select_option("manual")
        panel.get_by_label("正文 · 业务说明").fill("# 业务说明\n\n按[规则](b.md#规则)处理。")
        panel.get_by_label("筛选文档").fill("")
        panel.get_by_role("button", name="加入批次：公共规则").click()
        panel.get_by_label("正文 · 公共规则").fill("# 公共规则\n\n## 规则\n\n新规则")
        panel.get_by_role("heading", name="批量编辑").scroll_into_view_if_needed()
        page.screenshot(path=tmp_path / "batch-edit-mobile.png", animations="disabled")
        panel.get_by_role("button", name="业务说明", exact=True).click()
        panel.get_by_text("确认已处理的引用", exact=True).click()
        panel.get_by_role("button", name="读取此文档的引用").click()
        panel.get_by_label("判断回执编号").fill(assessment["assessment_id"])
        panel.get_by_role("button", name="加入引用确认").click()
        expect(panel.get_by_role("list", name="待确认引用")).to_contain_text("公共规则")
        panel.get_by_label("修改说明").fill("同步更新两份演示文档")
        panel.get_by_role("button", name="生成变更计划").press("Enter")
        summary = panel.get_by_role("status").filter(has_text="1 个提交组")
        expect(summary).to_contain_text("待提交")
        expect(summary).to_be_focused()
        expect(summary).to_be_in_viewport()
        expect(panel.get_by_role("region", name="引用确认计划")).to_contain_text("最终指纹")
        expect(panel.get_by_role("region", name="计划正文")).to_contain_text("处理")
        contents = panel.get_by_role("button", name="完整正文")
        contents.focus()
        page.keyboard.press("Enter")
        expect(contents).to_have_attribute("aria-pressed", "true")
        expect(panel.get_by_role("region", name="计划正文")).to_contain_text("业务说明")
        for width in (390, 736, 1440):
            page.set_viewport_size({"width": width, "height": 844})
            assert panel.evaluate("(panel) => panel.scrollWidth <= panel.clientWidth")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if width in {390, 1440}:
                panel.get_by_role("heading", name="批量编辑").scroll_into_view_if_needed()
                page.screenshot(path=tmp_path / f"batch-preview-{width}.png", animations="disabled")
        panel.get_by_role("button", name="下一份").click()
        expect(panel.get_by_role("region", name="计划正文")).to_contain_text("新规则")

        def lose_receipt(route):
            assert route.fetch().ok
            route.abort("connectionclosed")

        page.route("**/knowledge/change-sets/*/apply", lose_receipt, times=1)
        panel.get_by_role("button", name="提交变更").press("Enter")
        expect(panel).to_contain_text("2 个新修订")
        expect(summary).to_contain_text("已提交")
        expect(summary).to_be_focused()
        expect(panel).to_contain_text("已确认 1 条准确引用")
        panel.get_by_role("button", name="生成恢复计划").click()
        expect(panel).to_contain_text("恢复计划")
        panel.get_by_role("button", name="提交变更").click()
        expect(panel).to_contain_text("已提交")
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=documents")
        more = page.locator(".document-advanced-tools summary")
        opener = page.get_by_role("button", name="批量编辑", exact=True)
        expect(opener).to_have_count(0)
        more.press("Enter")
        expect(opener).to_be_enabled()
        opener.press("Enter")
        dialog = page.get_by_role("dialog", name="批量编辑")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label("选择文档")).to_be_visible()
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        expect(opener).to_be_focused()
        assert not errors



def test_studio_conflict_shows_document_and_rereads_exact_current_head(materials, tmp_path, monkeypatch):
    from vks_api.project_tools import ProjectTools

    from tests.documents.test_reference_core import documents, write_doc

    web, service, actor, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, actor, pid, aid, manager
    package = test_materials.stage(
        service, actor, manager, pid, aid, "documents", zip_docs([
            ("changes.md", "# 规则正文\n\n旧内容"),
            ("background.md", "# 核对资料\n\n原来的背景。"),
        ]), name="更新资料", filename="changes.zip",
    )
    test_materials.activate(service, actor, manager, pid, aid, [package])
    before = documents(workspace)["规则正文"]
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 736, "height": 844})
        page.set_default_timeout(12000)
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=changes")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        panel = page.get_by_role("region", name="批量编辑", exact=True)
        panel.get_by_role("button", name="加入批次：核对资料").click()
        expect(panel.get_by_label("正文 · 核对资料")).to_have_value("# 核对资料\n\n原来的背景。")
        panel.get_by_role("button", name="加入批次：规则正文").click()
        panel.get_by_label("正文 · 规则正文").fill("# 规则正文\n\n我的正文。")
        panel.get_by_label("修改说明").fill("冲突演示")
        panel.get_by_label("提交方式").select_option("atomic")
        panel.get_by_role("button", name="生成变更计划").click()
        expect(panel.get_by_role("region", name="修改前")).to_contain_text("旧内容")
        outside = ProjectTools(service).save_document(
            actor, pid, write_doc(workspace, before, "# 规则正文\n\n其他编辑。"), "outside",
        )
        background = ProjectTools(service).save_document(
            actor, pid, write_doc(workspace, documents(workspace)["核对资料"], "# 核对资料\n\n并发更新的背景。"), "background",
        )
        panel.get_by_role("button", name="提交变更").click()
        expect(panel).to_contain_text("有冲突")
        expect(panel).to_contain_text(outside["entity_revision_id"][:8])
        assert documents(workspace)["规则正文"]["entity_revision_id"] == outside["entity_revision_id"]
        panel.get_by_role("button", name="重新读取并编辑").click()
        expect(panel.get_by_label("正文 · 规则正文")).to_have_value("# 规则正文\n\n我的正文。")
        panel.get_by_role("button", name="核对资料", exact=True).click()
        expect(panel.get_by_label("正文 · 核对资料")).to_have_value("# 核对资料\n\n并发更新的背景。")
        panel.get_by_role("button", name="生成变更计划").click()
        expect(panel.get_by_role("region", name="修改前")).to_contain_text("其他编辑")
        panel.get_by_role("button", name="提交变更").click()
        expect(panel).to_contain_text("已提交")
        assert documents(workspace)["核对资料"]["entity_revision_id"] == background["entity_revision_id"]
        applied = documents(workspace)["规则正文"]
        newer = ProjectTools(service).save_document(
            actor, pid, write_doc(workspace, applied, "# 规则正文\n\n提交后的编辑。"), "later",
        )
        panel.get_by_role("button", name="生成恢复计划").click()
        recovery = panel.get_by_role("region", name="恢复冲突")
        expect(recovery).to_contain_text(newer["entity_revision_id"][:8])
        recovery.get_by_role("button", name="比较恢复目标").click()
        expect(recovery.get_by_role("region", name="当前正文")).to_contain_text("提交后的编辑")
        expect(recovery.get_by_role("region", name="恢复目标")).to_contain_text("其他编辑")
        assert documents(workspace)["规则正文"]["entity_revision_id"] == newer["entity_revision_id"]
