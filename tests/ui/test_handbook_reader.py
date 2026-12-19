"""The clean source framework is shared by Studio and portable file:// readers."""

import re
from base64 import b64encode

import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api.readonly_export import html_library

from tests.ui.test_frontend_browser import chromium_path


@pytest.fixture
def handbook_file(tmp_path):
    diagram = "```mermaid\nflowchart LR\n  A[Source] --> B[Result]\n```"
    markdown = (
        "# Overview\n\n## Introduction\n\n**Strong original text.**\n\n![Original asset](images/local.svg)\n\n"
        + diagram
    )
    payload = {
        "schema_version": 1,
        "reader_mode": "handbook",
        "project": {"id": "synthetic", "name": "Synthetic Atlas"},
        "snapshot": {"id": "v1", "name": "Synthetic handbook"},
        "prototypes": [],
        "documents": [
            {
                "id": "a",
                "title": "Overview",
                "path": "guide/overview.md",
                "namespace": "first",
                "markdown": markdown,
                "images": {
                    "images/local.svg": "data:image/svg+xml;base64,"
                    + b64encode(
                        b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="50"><rect width="100" height="50" fill="teal"/></svg>'
                    ).decode()
                },
                "sections": [
                    {"id": "s0", "title": "Overview", "content": "# Overview", "heading_level": 1, "start_line": 1},
                    {
                        "id": "s1",
                        "title": "Introduction",
                        "content": markdown.split("\n\n", 1)[1],
                        "heading_level": 2,
                        "start_line": 3,
                    },
                ],
            },
            {
                "id": "b",
                "title": "Rules",
                "path": "business/rules.md",
                "namespace": "first",
                "sections": [
                    {
                        "id": "s2",
                        "title": "Rule detail",
                        "content": "## Rule detail\n\nExact rule body.",
                        "heading_level": 2,
                    }
                ],
            },
            {
                "id": "c",
                "title": "Other source",
                "path": "other.md",
                "namespace": "second",
                "sections": [{"id": "s3", "title": "Other source", "content": "# Other source"}],
            },
        ],
        "navigation": {
            "packages": [
                {
                    "id": "one",
                    "name": "First source",
                    "categories": [
                        {
                            "id": "intro",
                            "name": "Introduction",
                            "path": "guide",
                            "children": [
                                {
                                    "kind": "folder",
                                    "id": "guide",
                                    "name": "Guide",
                                    "path": "guide",
                                    "children": [
                                        {"kind": "document", "id": "a", "name": "Overview", "path": "guide/overview.md"}
                                    ],
                                }
                            ],
                        },
                        {
                            "id": "business",
                            "name": "Business",
                            "path": "business",
                            "children": [{"kind": "document", "id": "b", "name": "Rules", "path": "business/rules.md"}],
                        },
                        {
                            "id": "unselected",
                            "name": "Unselected category",
                            "path": "private",
                            "children": [
                                {"kind": "document", "id": "secret", "name": "Unselected secret", "path": "private.md"}
                            ],
                        },
                    ],
                },
                {
                    "id": "two",
                    "name": "Second source",
                    "categories": [
                        {
                            "id": "other",
                            "name": "Other",
                            "path": "",
                            "children": [{"kind": "document", "id": "c", "name": "Other source", "path": "other.md"}],
                        }
                    ],
                },
            ]
        },
        "bindings": [],
        "rag": {"chunks": []},
        "ai": {"model": ""},
    }
    path = tmp_path / "clean-handbook.html"
    path.write_bytes(html_library(payload))
    return path


def test_handbook_export_keeps_framework_markdown_exact_links_and_readonly(handbook_file, tmp_path):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        requests, errors = [], []
        page.on("request", lambda request: requests.append(request.url))
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            page.goto(handbook_file.as_uri())
            book = page.get_by_role("region", name="知识手册阅读模板")
            expect(book.get_by_role("heading", name="Synthetic Atlas 项目知识手册")).to_be_visible()
            expect(book.locator(".hb-stats > div").filter(has_text="幅图表").locator("strong")).to_have_text("1")
            expect(book.locator(".hb-stats > div")).to_have_count(3)
            expect(book.locator(".hb-sidebar .hb-brand")).to_have_count(0)
            expect(book.locator(".hb-sidebar")).not_to_be_visible()
            expect(book.locator(".hb-actions .hb-search-launch")).to_have_attribute("aria-label", "搜索全文")
            expect(book.get_by_role("button", name="阅读 Overview", exact=True)).to_be_visible()
            expect(book.get_by_text("Unselected category", exact=True)).to_have_count(0)
            expect(book.get_by_text("Unselected secret", exact=True)).to_have_count(0)
            expect(book.get_by_text("没有匹配文档", exact=True)).to_have_count(0)
            expect(book.get_by_role("button", name="更新文档", exact=True)).to_have_count(0)
            assert book.get_attribute("data-template-version") == "1.0.0"
            page.screenshot(path=str(tmp_path / "portable-handbook-cover.png"))
            book.get_by_role("button", name="开始阅读", exact=True).click()
            expect(book.locator(".hb-article h1")).to_have_text("Overview")
            expect(book.locator(".hb-toc .document-link[aria-current='page']")).to_contain_text("Overview")
            page.set_viewport_size({"width": 1920, "height": 1000})
            body = book.locator(".hb-article .markdown").first
            assert body.evaluate("node => node.clientWidth") >= 1000
            assert book.locator(".hb-main").evaluate("""main => {
                const article = main.querySelector(".hb-article").getBoundingClientRect();
                const pager = main.querySelector(".document-reading-footer").getBoundingClientRect();
                const info = main.querySelector(".hb-book-footer");
                const center = (article.left + article.right) / 2;
                const button = main.querySelector(".document-reading-footer button:only-child");
                const bounds = button.getBoundingClientRect();
                return Math.abs((pager.left + pager.right) / 2 - center) < 1 &&
                    Math.abs(bounds.left - center - 6) < 1 &&
                    Math.abs(article.bottom - pager.top) < 1 &&
                    Math.abs(article.width - pager.width) < 1 &&
                    bounds.width === 280 && bounds.height >= 44 && bounds.height <= 60 &&
                    getComputedStyle(button).justifyContent === "center" &&
                    getComputedStyle(button).flexDirection === "row-reverse" &&
                    [info.firstChild, info.querySelector("span")].every(node => {
                        const range = document.createRange();
                        range.selectNodeContents(node);
                        const rect = range.getBoundingClientRect();
                        return Math.abs((rect.left + rect.right) / 2 - center) < 1;
                    });
            }""")
            book.get_by_role("button", name="阅读设置", exact=True).click()
            width = book.locator(".reading-options").get_by_label("行宽")
            width.select_option("42")
            expect(body).to_have_css("max-width", "714px")
            width.select_option("自适应")
            book.locator(".reading-options").get_by_text("完成").click()
            page.set_viewport_size({"width": 1440, "height": 1000})
            expect(book.locator(".hb-article strong").get_by_text("Strong original text.", exact=True)).to_be_visible()
            expect(book.get_by_role("img", name="Original asset", exact=True)).to_be_visible()
            expect(book.get_by_role("img", name="Mermaid 图表", exact=True)).to_be_visible()
            book.get_by_role("button", name="沉浸阅读", exact=True).click()
            expect(book.locator(".hb-sidebar")).not_to_be_visible()
            expect(book.get_by_role("button", name="退出沉浸阅读")).to_be_visible()
            page.keyboard.press("Escape")
            expect(book.get_by_role("button", name="沉浸阅读", exact=True)).to_be_visible()
            page.screenshot(path=str(tmp_path / "portable-handbook-article.png"))
            book.get_by_role("navigation", name="文章翻页").get_by_role(
                "button", name="下一篇：Rules", exact=True
            ).click()
            expect(book.locator(".hb-article h1")).to_have_text("Rules")
            expect(
                book.get_by_role("navigation", name="文章翻页").get_by_role("button", name=re.compile("Other source"))
            ).to_have_count(0)
            more = book.locator(".hb-more summary")
            assert book.locator(".hb-actions > *").evaluate_all(
                "items => items.map(item => item.getAttribute('aria-label') || item.querySelector('summary')?.textContent)"
            ) == ["搜索全文", "阅读设置", "沉浸阅读", "更多"]
            expect(book.get_by_role("button", name="打印 / PDF")).to_be_hidden()
            more.click()
            page.keyboard.press("Escape")
            expect(more).to_be_focused()
            more.click()
            book.locator(".hb-actions").get_by_role("button", name="手册总览", exact=True).click()
            expect(book.locator(".hb-cover")).to_be_visible()
            expect(book.get_by_role("button", name="继续阅读 Rules", exact=True)).to_be_visible()
            book.get_by_role("button", name="搜索全文", exact=True).click()
            page.get_by_role("textbox", name="搜索知识库", exact=True).fill("Strong original")
            page.locator(".search-result").first.click()
            expect(page).to_have_url(re.compile(r"#section=s1$"))
            expect(book.locator(".hb-article h1")).to_have_text("Overview")
            more.click()
            book.get_by_role("button", name="向手册 AI 提问", exact=True).click()
            assistant = page.frame_locator('iframe[title="知识手册 AI 助手"]')
            expect(assistant.locator("#fh-ai-question")).to_be_visible()
            expect(assistant.locator(".fh-ai-head h2 svg circle")).to_have_count(6)
            for icon in assistant.locator(".fh-ai-head svg").all():
                expect(icon).to_have_css("width", "16px")
                expect(icon).to_have_css("height", "16px")
            window = page.locator(".document-ai-window")
            expect(window).to_have_attribute("data-window-mode", "floating")
            expect(assistant.locator("#fh-ai-send")).to_have_css("background-color", "rgb(66, 89, 223)")
            assistant.get_by_role("button", name="打开助手设置", exact=True).click()
            assistant.get_by_role("button", name="侧边展开", exact=True).click()
            expect(window).to_have_attribute("data-window-mode", "docked")
            assistant.get_by_role("button", name="浮动小窗", exact=True).click()
            expect(window).to_have_attribute("data-window-mode", "floating")
            assert not errors, errors
            assert not [url for url in requests if url.startswith("http")]
        finally:
            browser.close()


def test_handbook_export_mobile_directory_and_deep_link(handbook_file):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        page = browser.new_page(viewport={"width": 375, "height": 800})
        try:
            page.goto(handbook_file.as_uri() + "#section=s2")
            book = page.get_by_role("region", name="知识手册阅读模板")
            expect(book.locator(".hb-article h1")).to_have_text("Rules")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert book.locator(".hb-main").bounding_box()["y"] < 260
            book.get_by_role("button", name="打开手册目录", exact=True).click()
            expect(book.get_by_label("手册目录", exact=True)).to_be_visible()
            book.get_by_label("文档资料包", exact=True).select_option("two")
            expect(book.locator(".hb-article h1")).to_have_text("Other source")
            expect(book.get_by_role("button", name="关闭手册目录", exact=True)).to_be_hidden()
            page.keyboard.press("Control+k")
            expect(page.get_by_role("textbox", name="搜索知识库", exact=True)).to_be_focused()
            page.keyboard.press("Escape")
            expect(page.get_by_role("textbox", name="搜索知识库", exact=True)).to_have_count(0)
        finally:
            browser.close()


def test_reading_preferences_and_structured_links_offline(tmp_path):
    source = (
        "## 进一步阅读\n\n资金问题给源单；文件问题给批次；入口问题给路径。\n\n"
        "- [异常处理日志](other.md)、[线程池上下文](other.md)。\n"
        "- [模拟面试](other.md)\n\n"
        "保留 [普通链接](other.md) 前后文。\n\n"
        "### detail\n\n原始内容"
    )
    path = tmp_path / "read.html"
    path.write_bytes(html_library({
        "schema_version": 1, "reader_mode": "standard",
        "project": {"id": "read", "name": "阅读"}, "snapshot": {"id": "v1", "name": "阅读"},
        "documents": [{"id": "a", "title": "告警定位手册", "path": "a.md", "markdown": source,
                       "sections": [{"id": "s", "title": "进一步阅读", "content": source, "heading_level": 2}]},
                      {"id": "b", "title": "告警定位实例", "path": "other.md",
                       "sections": [{"id": "t", "title": "详情", "content": "# 详情\n\n使用请求编号追踪异常日志。\n\n```json\n{}\n```"}]}],
        "prototypes": [], "bindings": [], "rag": {"chunks": []}, "ai": {"model": ""},
    }))
    with sync_playwright() as engine:
        browser = engine.chromium.launch(executable_path=chromium_path(engine))
        try:
            page = browser.new_page(offline=True)
            page.goto(path.as_uri() + "#doc=a")
            reader = page.locator("article.document-reader")
            expect(reader.locator(".reading-pairs dt")).to_have_count(3)
            expect(reader.locator("[data-reading-links] a")).to_have_count(3)
            expect(reader.locator("[data-read-group]")).to_have_count(2)
            expect(reader.locator(".reading-suggestions button")).to_have_text("告警定位实例")
            reader.locator("[data-reading-links] a").first.hover()
            expect(reader.locator(".reading-excerpt")).to_contain_text("请求编号")
            page.keyboard.press("Escape")
            page.mouse.move(1, 1)
            expect(reader.get_by_text("保留", exact=False).first).to_be_visible()
            reader.locator(".reading-settings").click()
            controls = reader.locator(".reading-options")
            controls.get_by_label("字号").select_option("21")
            controls.get_by_label("纸张").select_option("深色")
            controls.get_by_label("内容").select_option("原文排版")
            controls.get_by_text("完成").click()
            page.reload()
            expect(reader.locator(".reading-pairs")).to_be_hidden()
            expect(reader.locator(".markdown")).to_have_css("font-size", "21px")
            expect(reader.locator(".markdown")).to_have_css("color", "rgb(220, 225, 235)")
            page.set_viewport_size({"width": 375, "height": 720})
            reader.locator(".reading-settings").click()
            controls.get_by_text("恢复默认").click()
            page.keyboard.press("Escape")
            expect(reader.locator(".reading-pairs")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            reader.locator("[data-reading-links] a").first.click()
            reader.locator(".reading-code").get_by_text("折叠").click()
            expect(reader.locator(".markdown pre")).to_be_hidden()
            reader.locator(".reading-code").get_by_text("展开").click()
            expect(reader.locator(".markdown pre")).to_be_visible()
        finally:
            browser.close()
