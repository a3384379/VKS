"""Compare the same document revision through Studio and a fresh offline export."""

from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright
from vks_api.document_presentation import PresentationInput, PresentationService
from vks_api.models import uid
from vks_api.versioning.service import VersionService
from vks_connect.library import decode_envelope

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path
from tests.versioning.test_fixed_library_export import accepted, data, queue
from tests.versioning.test_fixed_library_export import login as api_login

materials = test_materials.materials


def test_same_revision_keeps_article_styles_and_reading_controls(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    service.catalogue_writes = True
    pid, aid = projects[0]
    markdown = (
        "# 对照手册\n\n## 核对条件\n\n| 字段 | 值 |\n| --- | --- |\n| 账期 | 当月 |\n\n"
        "## 回查流程\n\n" + ("先核对账期，再回查原账。\n\n" * 45)
    )
    staged = test_materials.stage(service, owner, manager, pid, aid, "documents", markdown)
    test_materials.activate(service, owner, manager, pid, aid, [staged])
    settings = PresentationService(service)
    current = settings.get(owner, pid, aid)
    settings.update(owner, pid, PresentationInput(analysis_set_id=aid, mode="handbook"),
                    str(current["selection_version"]), uid())
    release = VersionService(service).save_workspace(owner, pid, {"name": "阅读对照", "analysis_set_id": aid}, uid())
    rid = release["release_id"]
    csrf = api_login(web)
    base = f"/api/v5/projects/{pid}/exports"
    files = {}
    for mode in ("handbook", "standard"):
        job = accepted(queue(web, base, {"release_id": rid}, uid(), csrf, document_mode=mode, modules=["documents"]))
        service.process_job(job["id"])
        result = data(web.get(f"/api/v1/jobs/{job['id']}?project_id={pid}"))
        assert result["state"] == "succeeded"
        export = web.get(result["result"]["download_url"])
        export.raise_for_status()
        _, payload = decode_envelope(export.content)
        assert payload["reader_mode"] == mode and payload["snapshot"]["id"] == rid
        [doc] = payload["documents"]
        assert doc["markdown"].rstrip() == markdown.rstrip()
        files[mode] = tmp_path / (mode + ".html")
        files[mode].write_bytes(export.content)

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        studio = browser.new_page(reduced_motion="reduce")
        offline = browser.new_page(offline=True, reduced_motion="reduce")
        login(studio, url, pid, aid)
        expect(studio.get_by_role("navigation", name="项目工作区")).to_be_visible()
        route = {"project": pid, "view": "documents", "doc": doc["id"]}
        for view in ("handbook", "standard", "history"):
            mode = "standard" if view == "standard" else "handbook"
            params = {"release": rid} if view == "history" else {"analysis": aid}
            studio.goto(url + "/#" + urlencode({**route, **params, "reader": mode}))
            offline.goto(files[mode].as_uri() + "#doc=" + doc["id"])
            online_article = studio.locator(".version-article" if view == "history" else "article.document-reader")
            offline_article = offline.locator("article.document-reader")
            studio_scroll = {
                "handbook": studio.locator(".hb-main"),
                "standard": online_article,
                "history": studio.locator("html"),
            }[view]
            for width in (1440, 390):
                for page in (studio, offline):
                    page.set_viewport_size({"width": width, "height": 900})
                if view == "handbook" and width == 1440:
                    for page in (studio, offline):
                        sidebar = page.locator(".hb-sidebar")
                        page.get_by_role("button", name="收起文档目录", exact=True).click()
                        expect(sidebar).not_to_be_visible()
                        page.get_by_role("button", name="展开文档目录", exact=True).click()
                        expect(sidebar).to_be_visible()
                if view == "standard" and width == 390:
                    directory = offline.get_by_role("button", name="文档目录", exact=True)
                    directory.click()
                    offline.get_by_role("complementary", name="文章与章节目录").get_by_role(
                        "button", name="对照手册", exact=True,
                    ).click()
                    expect(directory).to_have_attribute("aria-expanded", "false")
                titles = [article.locator(".document-title > h1") for article in (online_article, offline_article)]
                expect(titles[0]).to_have_text("对照手册")
                for page in (studio, offline):
                    expect(page.get_by_role("button", name="阅读设置", exact=True)).to_be_visible()
                expect(titles[1]).to_have_css("font-size", titles[0].evaluate("el => getComputedStyle(el).fontSize"))
                expect(titles[1]).to_have_css("font-family", titles[0].evaluate("el => getComputedStyle(el).fontFamily"))
                # The shared reading preference applies to both modes and viewport sizes.
                body_size = "17px"
                for page, article, pane in (
                    (studio, online_article, studio_scroll), (offline, offline_article, offline.locator(".doc-scroll")),
                ):
                    expect(article.locator(".markdown")).to_have_css("font-size", body_size)
                    expect(article.locator("summary").first).to_contain_text("2 个章节")
                    outline = article.get_by_role("navigation", name="本篇目录", exact=True)
                    expect(outline.get_by_role("link")).to_have_count(2)
                    outline.get_by_role("link", name="回查流程").click()
                    expect(article.get_by_role("heading", name="回查流程", exact=True)).to_be_in_viewport()
                    pane.evaluate("el => el.scrollTo({ top: el.scrollHeight, behavior: 'instant' })")
                    assert pane.evaluate("el => el.scrollTop") > 250
                    page.get_by_role("button", name="回到顶部", exact=True).click()
                    expect(pane).to_have_js_property("scrollTop", 0)

        studio.set_viewport_size({"width": 1440, "height": 900})
        studio.goto(url + "/#" + urlencode({"project": pid, "analysis": aid, "view": "materials"}))
        studio.get_by_role("button", name="导出当前成品库", exact=True).click()
        dialog = studio.get_by_role("dialog", name="导出成品库")
        presentation = dialog.get_by_label("文档呈现")
        expect(presentation.locator("option")).to_have_text([
            "跟随保存版 · 手册模板", "标准阅读", "手册模板", "原样 HTML",
        ])
        presentation.select_option("original")
        fallback = dialog.get_by_text("1 篇将使用标准阅读", exact=True)
        expect(fallback).to_be_visible()
        presentation.select_option("standard")
        expect(fallback).to_have_count(0)
        browser.close()
