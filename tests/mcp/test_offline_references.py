"""Freeze and read exact links without needing a server or changing legacy library reading."""

import json
import os
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from playwright.sync_api import expect, sync_playwright
from vks_api.readonly_export import html_library, project_references
from vks_connect.library import Library

from tests.ui.test_frontend_browser import chromium_path


def digest(value):
    return sha256(value.encode()).hexdigest()


@pytest.fixture
def indexed_library():
    def document(number, title, content):
        return {
            "id": f"document-{number}", "title": title, "path": f"document-{number}.md",
            "namespace": "fixture", "markdown": content,
            "sections": [{"id": f"section-{number}", "title": title, "content": content, "start_line": 1}],
            "partial": False,
        }

    link = "[修正后的引用](document-1.md#无效片段)"
    root = document(0, "primaryterm", "primaryterm\n\n😀 " + link + "\n")
    documents = [root]
    documents.extend(document(i, f"primaryterm{i}", f"primaryterm {i}") for i in range(1, 9))
    documents.extend(document(i, f"准确文档 {i}", f"已冻结的目标正文 {i}") for i in range(9, 21))

    def endpoint(doc, section=False):
        return {
            "document_revision_id": doc["id"], "section_revision_id": doc["sections"][0]["id"] if section else None,
            "document_stable_key": doc["path"], "section_stable_key": doc["sections"][0]["id"] if section else None,
            "content_sha256": digest(doc["markdown"]),
        }

    def reference(number, target, *, source=root, section=True, occurrence_location=False, **changes):
        start = root["markdown"].index(link)
        return {
            "id": f"ref-{number:02}", "kind": "references", "origin": "explicit_binding",
            "source": endpoint(source, True), "target": endpoint(target, section),
            "target_kind": "section" if section else "document",
            "raw_href": "document-1.md#无效片段" if occurrence_location else f"document-{target['id'].split('-')[-1]}.md",
            "source_range": {
                "basis": "document_markdown_unicode_codepoints", "start_offset": start, "end_offset": start + len(link),
            } if occurrence_location else None,
            "resolution_status": "resolved", "content_status": "unchanged", "excluded": False,
            "basis_target_content_sha256": digest(target["markdown"]),
            "occurrence_key": f"occ-{number:02}", "declaration_sha256": digest(f"declaration-{number}"), "role": "content",
            **changes,
        }

    refs = [
        reference(0, documents[9], occurrence_location=True, content_status="changed", basis_target_content_sha256=digest("old")),
        reference(1, documents[9], section=False),
        reference(2, documents[1]),
        reference(3, documents[19], role="navigation"),
        reference(4, documents[20], excluded=True),
        reference(5, documents[18], source=documents[9]),
        *[reference(i, documents[i]) for i in range(10, 18)],
    ]
    return {
        "schema_version": 1, "project": {"id": "references", "name": "引用合成成品"}, "prototypes": [], "bindings": [],
        "snapshot": {"id": "saved", "name": "v4", "sha256": digest("manifest")},
        "documents": documents,
        "capabilities": {"document_references": True, "document_references_version": 1},
        "document_references": {
            "version": 1, "scope": {"project_id": "references", "release_id": "saved", "manifest_sha256": digest("manifest")},
            "generation": digest("generation"), "index_state": "ready", "generated_at": "2026-12-01T15:00:00Z",
            "resolver_version": "document-references-v1", "references": refs, "warnings": [],
        },
    }


@pytest.mark.asyncio
async def test_offline_reference_tools_use_fixed_library_and_bounded_search(tmp_path, indexed_library):
    path = tmp_path / "中文 # 成品.html"
    path.write_bytes(html_library(indexed_library))
    config = tmp_path / "config"
    config.mkdir()
    (config / "default.library.json").write_text(json.dumps({"path": str(path)}, ensure_ascii=False), encoding="utf-8")
    package = Path(__file__).resolve().parents[2] / "packages/vks-connect/src"
    env = {**os.environ, "VKS_CONNECT_CONFIG_DIR": str(config), "PYTHONPATH": str(package)}
    sdk = StdioServerParameters(command=sys.executable, args=["-m", "vks_connect", "mcp", "--codex-library"], env=env)
    async with stdio_client(sdk) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        read_tool, check_tool = "read_vks_library_references", "check_vks_library_references"
        for name in (read_tool, check_tool):
            assert tools[name].meta["ui"]["visibility"] == ["app", "model"]
            assert tools[name].annotations.readOnlyHint and not tools[name].annotations.openWorldHint
        context = (await client.call_tool("get_vks_library_context", {})).structuredContent["data"]
        assert context["capabilities"]["reference_index_state"] == "ready"
        key = {"library_ref": context["library_ref"]}
        outgoing = {**key, "section_id": "section-0", "direction": "outgoing", "limit": 1}
        page = (await client.call_tool(read_tool, outgoing)).structuredContent["data"]
        assert page["items"][0]["reference_id"] == "ref-00"
        assert page["items"][0]["target_file_url"].endswith("#section=section-9")
        cursor = page["next_cursor"]
        assert cursor
        page = (await client.call_tool(read_tool, {**outgoing, "cursor": cursor})).structuredContent["data"]
        assert page["items"][0]["target_file_url"].endswith("#doc=document-9")
        stale = await client.call_tool(read_tool, {**outgoing, "direction": "incoming", "cursor": cursor})
        assert stale.structuredContent["error"]["code"] == "VKS_REFERENCE_CURSOR_STALE"
        incoming = (await client.call_tool(read_tool, {
            **key, "document_revision_id": "document-9", "direction": "incoming",
        })).structuredContent["data"]
        assert [row["reference_id"] for row in incoming["items"]] == ["ref-00", "ref-01"]
        checked = (await client.call_tool(check_tool, key)).structuredContent["data"]
        assert checked["summary"] == {
            "checked_reference_count": 14, "unresolved_reference_count": 0,
            "changed_reference_count": 1, "excluded_reference_count": 1,
        }

        search = {**key, "query": "primaryterm"}
        direct = (await client.call_tool("search_vks_library", search)).structuredContent
        result = (await client.call_tool("search_vks_library", {**search, "include_references": True})).structuredContent
        assert [(a["section_id"], a["match"]) for a in result["data"][:4]] == [
            (a["section_id"], a["match"]) for a in direct["data"][:4]
        ]
        assert result["retrieval"]["reference_result_count"] == 4
        assert result["data"][4]["reference_path"]["target_section_revision_id"] == "section-9"
        assert result["data"][4]["notice"]
        assert result["data"][5]["section_id"] is None and result["data"][5]["file_url"].endswith("#doc=document-9")
        enlarged = (await client.call_tool("search_vks_library", {
            **search, "limit": 20, "include_references": True,
        })).structuredContent
        assert enlarged["retrieval"]["reference_result_count"] == 6
        assert all(item["section_id"] not in {"section-18", "section-19", "section-20"} for item in enlarged["data"])
        assert sum(len(item["excerpt"]) for item in enlarged["data"]) <= 6000

        previous = deepcopy(indexed_library)
        previous.pop("document_references")
        path.write_bytes(html_library(previous))
        changed = await client.call_tool(check_tool, key)
        assert changed.structuredContent["error"]["code"] == "VKS_LIBRARY_CHANGED"
        context = (await client.call_tool("get_vks_library_context", {})).structuredContent["data"]
        checked = (await client.call_tool(check_tool, {"library_ref": context["library_ref"]})).structuredContent["data"]
        assert checked["index_state"] == "not_available" and checked["summary"] is checked["generation"] is None


def test_offline_reference_projection_and_corrupt_extension(tmp_path, indexed_library):
    extension = indexed_library["document_references"]
    first, *remaining = indexed_library["documents"]
    single = project_references(extension, [first], {})
    assert all(
        row["resolution_status"] == "out_of_scope" and not any(row["target"].values())
        and row["basis_target_content_sha256"] is None
        for row in single["references"]
    )
    reduced = Library(tmp_path / "single.html", "revision", {
        **indexed_library, "documents": [first], "document_references": single,
    })
    assert reduced.references.check()["summary"]["unresolved_reference_count"] == sum(
        not row["excluded"] for row in single["references"]
    )
    altered = {**first, "markdown": first["markdown"] + " modified"}
    unreadable = Library(tmp_path / "corrupt.html", "revision", {
        **indexed_library, "documents": [altered, *remaining],
    })
    assert unreadable.context()["capabilities"]["reference_index_error"] == "VKS_REFERENCE_INDEX_INVALID"
    assert unreadable.search("primaryterm", 1)
    unsupported = Library(tmp_path / "future.html", "revision", {
        **indexed_library, "document_references": {**extension, "version": 2},
    })
    assert unsupported.context()["capabilities"]["reference_index_error"] == "VKS_REFERENCE_INDEX_UNSUPPORTED"
    assert unsupported.read("section-0", 0, 100)["content"] == first["markdown"]


def test_partial_document_discards_unverifiable_source_and_whole_target_hash(indexed_library):
    extension = deepcopy(indexed_library["document_references"])
    source = {**indexed_library["documents"][0], "partial": True}
    target = {**indexed_library["documents"][9], "partial": True, "markdown": "只包含可见正文"}
    prefix = "# 隐藏的首章\n\n"
    known, whole_document = extension["references"][:2]
    for key in ("start_offset", "end_offset"):
        known["source_range"][key] += len(prefix)
    unknown = deepcopy(known)
    unknown.update(id="unknown-source", occurrence_key="unknown-occurrence", raw_href="hidden-file.md", source_range=None)
    unknown["source"].update(section_revision_id=None, section_stable_key=None)
    extension["references"] = [known, whole_document, unknown]
    projected = project_references(extension, [source, target], {
        source["id"]: (None, SimpleNamespace(content=prefix + source["markdown"])),
        source["sections"][0]["id"]: (None, SimpleNamespace(locator={"startLine": 3})),
    })
    assert projected["index_state"] == "partial"
    assert projected["warnings"][0]["code"] == "SOURCE_LOCATOR_UNAVAILABLE"
    retained, document_only = projected["references"]
    assert retained["source_range"]["start_offset"] == source["markdown"].index("[修正后的引用]")
    assert document_only["target"]["content_sha256"] == digest(target["markdown"])
    assert document_only["content_status"] == "unknown" and document_only["basis_target_content_sha256"] is None


def test_html_reader_uses_frozen_link_at_unicode_occurrence_and_preserves_return(tmp_path, indexed_library):
    root = indexed_library["documents"][0]
    prefix, suffix = "来源 😀" * 151, "🧩后文" * 151
    root["markdown"] = root["sections"][0]["content"] = prefix + root["markdown"] + suffix
    for row in indexed_library["document_references"]["references"]:
        if row["source"]["document_revision_id"] == root["id"]:
            row["source"]["content_sha256"] = digest(root["markdown"])
            if position := row["source_range"]:
                for key in ("start_offset", "end_offset"):
                    position[key] += len(prefix)
    position = indexed_library["document_references"]["references"][0]["source_range"]
    excerpt = root["markdown"][position["start_offset"] - 140 : position["end_offset"] + 140]
    file = tmp_path / "Unicode 文件.html"
    file.write_bytes(html_library(indexed_library))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        page = browser.new_page()
        errors, requests = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: requests.append(request.url))
        try:
            page.goto(file.as_uri() + "#section=section-0")
            link = page.get_by_role("link", name="修正后的引用")
            expect(link).to_have_attribute("href", "#section=section-9")
            # A pointer click in WebKit can activate a link without focusing it.
            link.evaluate("el => el.addEventListener('mousedown', e => e.preventDefault(), {once: true})")
            link.click()
            preview = page.get_by_role("dialog", name="引用原文")
            expect(preview).to_contain_text("目标内容已变化")
            expect(preview).to_contain_text("已冻结的目标正文 9")
            original_url = page.url
            page.go_back()
            expect(preview).to_have_count(0)
            expect(link).to_be_focused()
            assert page.url == original_url
            link.click()
            preview.get_by_role("button", name="打开原文").click()
            assert page.url.endswith("#section=section-9")
            page.get_by_role("button", name="文档引用").click()
            links = page.get_by_role("dialog", name="文档引用")
            links.get_by_role("button", name="被引用").click()
            links.get_by_role("button", name="primaryterm", exact=True).click()
            assert preview.locator("pre").text_content() == excerpt
            expect(preview).to_contain_text("😀 [修正后的引用]")
            page.keyboard.press("Escape")
            expect(preview).to_have_count(0)
            page.get_by_role("button", name="返回引用前位置").click()
            assert page.url.endswith("#section=section-0")
            assert not errors and not [url for url in requests if url.startswith(("http:", "https:"))]
        finally:
            browser.close()


def test_reader_reference_open_scrolls_to_the_exact_chapter_and_source_occurrence(tmp_path, indexed_library):
    source, target = (indexed_library["documents"][index] for index in (0, 9))
    occurrence = "[修正后的引用](document-1.md#无效片段)"
    for document, title, text in (
        (source, "来源章节", "来源正文\n\n" + occurrence),
        (target, "目标章节", "已冻结的目标正文"),
    ):
        prefix = "## 前序章节\n\n" + "\n\n".join(f"前序段落 {i}" for i in range(80))
        chapter = document["sections"][0]
        chapter.update(
            title=title, content=f"## {title}\n\n{text}", heading_level=2, start_line=len(prefix.splitlines()) + 2,
        )
        document["markdown"] = prefix + "\n\n" + chapter["content"]
        document["sections"].insert(0, {
            "id": f'{document["id"]}-intro', "title": "前序章节", "content": prefix, "heading_level": 2, "start_line": 1,
        })

    extension = indexed_library["document_references"]
    row = extension["references"][0]
    extension["references"] = [row]
    row["source"]["content_sha256"] = digest(source["markdown"])
    row["target"]["content_sha256"] = digest(target["sections"][1]["content"])
    start = source["markdown"].index(occurrence)
    row["source_range"].update(start_offset=start, end_offset=start + len(occurrence))
    indexed_library["reader_mode"] = "handbook"
    file = tmp_path / "Handbook reference.html"
    file.write_bytes(html_library(indexed_library))

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 760}, offline=True)
            page.goto(file.as_uri() + "#section=section-0")
            expect(page.get_by_role("heading", name="来源章节", exact=True)).to_be_in_viewport()
            chooser = page.get_by_role("dialog", name="文档引用")
            preview = page.get_by_role("dialog", name="引用原文")
            page.get_by_role("button", name="文档引用").click()
            chooser.get_by_role("button", name="目标章节", exact=True).click()
            expect(preview.get_by_role("heading", name="目标章节", exact=True)).to_be_visible()
            assert page.url.endswith("#section=section-0")
            preview.get_by_role("button", name="打开原文").click()
            assert page.url.endswith("#section=section-9")
            target_chapter = page.locator("#section-section-9")
            expect(target_chapter).to_have_class("highlight")
            # Once the chapter is highlighted, the reading pane must already show its heading.
            assert target_chapter.evaluate("""node => {
              const reading = document.querySelector(".doc-scroll").getBoundingClientRect();
              const heading = node.querySelector("h2").getBoundingClientRect();
              return heading.top >= reading.top && heading.bottom <= reading.bottom;
            }""")

            page.get_by_role("button", name="文档引用").click()
            chooser.get_by_role("button", name="被引用").click()
            chooser.get_by_role("button", name="来源章节", exact=True).click()
            expect(preview.get_by_role("heading", name="来源章节", exact=True)).to_be_visible()
            assert page.url.endswith("#section=section-9")
            preview.get_by_role("button", name="打开原文").click()
            assert page.url.endswith("#section=section-0")
            occurrence = page.locator('#section-section-0 [data-vks-reference="ref-00"]')
            expect(occurrence).to_be_in_viewport()
            expect(occurrence).to_have_class("highlight")
        finally:
            browser.close()


@pytest.mark.parametrize("mode", ["native", "markdown", "markdown-missing-occurrence"])
def test_repeated_href_does_not_use_previously_selected_chapter(tmp_path, indexed_library, mode):
    native = mode == "native"
    source = indexed_library["documents"][0]
    references = indexed_library["document_references"]["references"]
    first, second = references[0], references[6]
    href = first["raw_href"] = second["raw_href"] = "#original-anchor"
    source["sections"] = [
        {"id": "section-0", "title": "第一章", "content": f"## 第一章\n\n[第一处引用]({href})", "start_line": 1},
        {"id": "second-section", "title": "第二章", "content": f"## 第二章\n\n[第二处引用]({href})", "start_line": 5},
    ]
    source["markdown"] = "\n\n".join(section["content"] for section in source["sections"])
    for item, chapter, label in zip((first, second), source["sections"], ("第一处引用", "第二处引用"), strict=True):
        declaration = f"[{label}]({href})"
        start = source["markdown"].index(declaration)
        item["source"].update(
            section_revision_id=chapter["id"], section_stable_key=chapter["id"], content_sha256=digest(source["markdown"]),
        )
        item["source_range"] = {
            "basis": "document_markdown_unicode_codepoints", "start_offset": start, "end_offset": start + len(declaration),
        }
    indexed_library["document_references"]["references"] = [first, second]
    if mode == "markdown-missing-occurrence":
        second["source_range"] = None
    if native:
        source["native"] = {
            "package_id": "native-package", "page": "index.html", "document_anchor": "",
            "sections": [
                {"revision_id": "section-0", "anchor": "first-heading"},
                {"revision_id": "second-section", "anchor": "second-heading"},
            ],
        }
        indexed_library["native_documents"] = [{
            "id": "native-package", "format": "html-document", "pages": {"index.html": f"""
                <!doctype html><html><head><title>原样文档</title></head><body>
                <h2 id="first-heading">第一章</h2><a href="{href}">第一处引用</a>
                <div style="height:2200px"></div>
                <h2 id="second-heading">第二章</h2><a href="{href}">第二处引用</a>
                <div id="original-anchor">原位置</div></body></html>
            """},
        }]
    file = tmp_path / "同一地址.html"
    file.write_bytes(html_library(indexed_library))
    url = file.as_uri() + "#section=section-0"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page()
            page.goto(url)
            reader = page.frame_locator(".native-document-frame") if native else page
            link = reader.get_by_role("link", name="第二处引用")
            link.scroll_into_view_if_needed()
            assert page.url == url  # Scrolling inside the original does not change the selected chapter.
            link.click()
            if mode != "markdown":
                chooser = page.get_by_role("dialog", name="选择准确引用")
                expect(chooser).to_be_visible(timeout=3000)
                expect(chooser.get_by_role("button", name="第一章 → 准确文档 9")).to_be_visible()
                expect(page.get_by_role("dialog", name="引用原文")).to_have_count(0)
                chooser.get_by_role("button", name="第二章 → 准确文档 10").click()
            preview = page.get_by_role("dialog", name="引用原文")
            expect(preview).to_contain_text("已冻结的目标正文 10")
            preview.get_by_role("button", name="打开原文").click()
            assert page.url.endswith("#section=section-10")
        finally:
            browser.close()



@pytest.mark.parametrize("native", [False, True], ids=["markdown", "native"])
def test_excluded_reader_click_shows_status_without_opening_target(tmp_path, indexed_library, native):
    data = indexed_library
    source = data["documents"][0]
    row = data["document_references"]["references"][0]
    row["excluded"] = True
    row["href"] = "document-1.md#a&b"
    row["raw_href"] = "document-1.md#a&amp;b"
    declaration = "[已排除的引用](" + row["raw_href"] + ")"
    source["markdown"] = source["sections"][0]["content"] = "😀前文 " + declaration
    row["source"]["content_sha256"] = digest(source["markdown"])
    row["source_range"].update(start_offset=len("😀前文 "), end_offset=len(source["markdown"]))
    data["document_references"]["references"] = [row]
    if native:
        source["native"] = {
            "package_id": "native", "page": "index.html", "document_anchor": "", "sections": [],
        }
        data["native_documents"] = [{
            "id": "native", "format": "html-document", "pages": {"index.html":
                '<html><head></head><body><a href="document-1.md#a&amp;b">已排除的引用</a></body></html>'},
        }]
    file = tmp_path / "excluded.html"
    file.write_bytes(html_library(data))
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            url = file.as_uri() + "#doc=document-0"
            page.goto(url)
            reader = page.frame_locator(".native-document-frame") if native else page
            link = reader.get_by_role("link", name="已排除的引用", exact=True)
            link.focus()
            page.keyboard.press("Enter")
            preview = page.get_by_role("dialog", name="引用原文")
            expect(preview).to_contain_text("已排除")
            expect(preview.get_by_role("button", name="打开原文")).to_have_count(0)
            expect(preview).not_to_contain_text("已冻结的目标正文")
            assert preview.evaluate("el => el.scrollWidth <= el.clientWidth")
            assert preview.get_by_role("button", name="关闭").bounding_box()["height"] >= 44
            page.keyboard.press("Escape")
            expect(preview).to_have_count(0)
            assert page.url == url
        finally:
            browser.close()


@pytest.mark.parametrize("changed", ["range", "href", "raw_spelling"])
def test_reader_discards_mismatched_frozen_source_declaration(tmp_path, indexed_library, changed):
    row = indexed_library["document_references"]["references"][0]
    if changed == "range":
        row["source_range"].update(start_offset=0, end_offset=2)
    elif changed == "raw_spelling":
        row["href"] = row["raw_href"]
        row["raw_href"] = "forged-spelling.md"
    else:
        row["raw_href"] = "wrong.md"
    file = tmp_path / "corrupt.html"
    file.write_bytes(html_library(indexed_library))
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page()
            page.goto(file.as_uri() + "#doc=document-0")
            expect(page.get_by_text("修正后的引用", exact=True)).to_be_visible()
            page.get_by_role("button", name="文档引用").click()
            expect(page.get_by_role("dialog", name="文档引用")).to_contain_text("文档引用索引损坏")
        finally:
            browser.close()


def test_mobile_reader_reference_controls_focus_and_empty_scope(tmp_path, indexed_library):
    data = indexed_library
    # One valid occurrence leaves the check tab with zero issues.
    row = data["document_references"]["references"][0]
    row.update(content_status="unchanged", basis_target_content_sha256=row["target"]["content_sha256"])
    data["document_references"]["references"] = [row]
    file = tmp_path / "mobile.html"
    file.write_bytes(html_library(data))
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(file.as_uri() + "#doc=document-0")
            opener = page.get_by_role("button", name="文档引用")
            opener.press("Enter")
            dialog = page.get_by_role("dialog", name="文档引用")
            expect(dialog.get_by_role("button", name="关闭")).to_be_focused()
            assert dialog.get_by_role("button").evaluate_all(
                "buttons => buttons.every(b => b.offsetHeight >= 44 && b.offsetWidth >= 44)"
            )
            assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
            dialog.get_by_role("button", name="被引用").press("Enter")
            expect(dialog).to_contain_text("当前范围没有被引用记录")
            dialog.get_by_role("button", name="引用检查").press("Enter")
            expect(dialog).to_contain_text("已检查 1 项")
            expect(dialog).to_contain_text("本次检查未发现需处理的引用")
            page.keyboard.press("Escape")
            expect(opener).to_be_focused()
            source = r"""😀 [定义式][id] 和 [转义](a\(b\).md)。
原样 <a title="href='ignored.md'" href="a&amp;b.md">完整链接</a>。
未闭合 <a href='open.md'>文字

[id]: <a&amp;b.md>

文中脚注[^n]。
[^n]: [完整脚注文档](doc.md)

[^unused]: [隐藏](unused.md)
"""
            actual = page.evaluate("""s => Array.from(window.VksReaderMarkdown.documentLinkPositions(s),
                ([start, row]) => [s.slice(start, row.end), row.href, row.rawHref])""", source)
            assert sorted(actual) == sorted([
                ["[完整脚注文档](doc.md)", "doc.md", "doc.md"],
                ["[定义式][id]", "a&b.md", "a&amp;b.md"],
                [r"[转义](a\(b\).md)", "a(b).md", r"a\(b\).md"],
                ['''<a title="href='ignored.md'" href="a&amp;b.md">完整链接</a>''', "a&b.md", "a&amp;b.md"],
                ["<a href='open.md'>", "open.md", "open.md"],
            ])
        finally:
            browser.close()


def test_connector_checks_exact_source_links_once_per_document(tmp_path, indexed_library, monkeypatch):
    from vks_connect import library_references

    source = indexed_library["documents"][0]
    extension = indexed_library["document_references"]
    raw = "doc.md?a=1&amp;b=2"
    href = "doc.md?a=1&b=2"
    expressions = ["[规范][说明]", f'<a href="{raw}">HTML</a>', "[旧版][说明]"]
    markdown = "😀\r\n\r\n" + "\r\n\r\n".join(expressions) + f"\r\n\r\n[说明]: {raw}\r\n\r\n`[示例][说明]`"
    source["markdown"] = source["sections"][0]["content"] = markdown
    original = extension["references"][0]
    rows = []
    for index, expression in enumerate(expressions):
        row = deepcopy(original)
        row.update(id=f"ref-{index}", occurrence_key=f"occ-{index}", raw_href=raw, href=href)
        if index == 2:
            row.pop("href")
            row["raw_href"] = href  # Pre-upgrade frozen destination.
        row["source"]["content_sha256"] = digest(markdown)
        start = markdown.index(expression)
        row["source_range"].update(start_offset=start, end_offset=start + len(expression))
        rows.append(row)
    extension["references"] = rows

    parsed = []
    source_occurrences = library_references.SourceOccurrences

    def observed(content, path):
        parsed.append(path)
        return source_occurrences(content, path)

    monkeypatch.setattr(library_references, "SourceOccurrences", observed)
    library = Library(tmp_path / "exact.html", "revision", indexed_library)
    assert library.references.state == "ready" and parsed == [source["path"]]
    first = library.references.read(document_revision_id=source["id"])["items"][0]
    assert (first["raw_href"], first["href"]) == (raw, href)

    literal = markdown.index("[示例]")
    alterations = [
        {"source_range": {**rows[0]["source_range"], "start_offset": literal, "end_offset": literal + len("[示例][说明]")}},
        {"source_range": {**rows[0]["source_range"], "end_offset": rows[0]["source_range"]["end_offset"] - 1}},
        {"source_range": rows[1]["source_range"]},  # Different IDs claim the very same occurrence.
        {"raw_href": href},
        {"href": "other.md"},
        {"href": None},
    ]
    for index, change in enumerate(alterations):
        extension["references"] = [{**rows[0], **change}, *rows[1:]]
        rejected = Library(tmp_path / f"broken-{index}.html", "revision", indexed_library)
        assert rejected.references.error == "VKS_REFERENCE_INDEX_INVALID", change
        assert rejected.read("section-0", 0, 500)["content"] == markdown


def test_reference_syntax_cache_requires_a_valid_tag_for_same_html(tmp_path, indexed_library, monkeypatch):
    from vks_connect import library_cache, library_references
    from vks_connect.library import read_library

    monkeypatch.setattr(library_references, "MIN_SECTIONS", 1)
    cache = tmp_path / "shared-cache"
    source = tmp_path / "first.html"
    original = html_library(indexed_library)
    source.write_bytes(original)
    parsed = []
    parser = library_references.SourceOccurrences

    def observe(markdown, path):
        parsed.append(path)
        return parser(markdown, path)

    monkeypatch.setattr(library_references, "SourceOccurrences", observe)
    first, _ = read_library(source, cache_root=cache)
    assert first.references.state == "ready" and len(parsed) == 1
    proof = cache / "reference-syntax.json"
    valid_proof = proof.read_bytes()

    moved = tmp_path / "relocated.html"
    moved.write_bytes(original)
    repeat, _ = read_library(moved, cache_root=cache)
    assert repeat.references.rows == first.references.rows and len(parsed) == 1
    assert repeat.references.read(section_id="section-0")["items"][0]["source"]["file_url"].startswith(moved.as_uri())

    proof.write_text(json.dumps({"tag": "00" * 32}), encoding="utf-8")
    recovered, _ = read_library(moved, cache_root=cache)
    assert recovered.references.rows == first.references.rows and len(parsed) == 2
    assert proof.read_bytes() == valid_proof

    bogus = indexed_library["document_references"]["references"][0]["source_range"]
    bogus["end_offset"] -= 1
    moved.write_bytes(html_library(indexed_library))
    rejected, _ = read_library(moved, cache_root=cache)
    assert rejected.references.error == "VKS_REFERENCE_INDEX_INVALID" and len(parsed) == 3
    assert proof.read_bytes() == valid_proof

    original_version = library_cache.version
    monkeypatch.setattr(library_cache, "version", lambda package: original_version(package) + ".1")
    rebuilt, _ = read_library(source, cache_root=cache)
    assert rebuilt.references.rows == first.references.rows and len(parsed) == 4
    assert proof.read_bytes() != valid_proof


def test_partial_export_hides_removed_reference_definition_and_sidecar_destination(tmp_path, indexed_library):
    source = indexed_library["documents"][0]
    visible = "[正文引用][定义]"
    hidden = "\n\n[定义]: 私有文档.md"
    source["partial"] = True
    source["markdown"] = source["sections"][0]["content"] = visible
    extension = indexed_library["document_references"]
    declared, sidecar = extension["references"][:2]
    declared.update(origin="markdown", raw_href="私有文档.md")
    declared["source_range"].update(start_offset=0, end_offset=len(visible))
    sidecar.update(raw_href="私有侧车&amp;目标.md", href="私有侧车&目标.md")
    sidecar["target"]["document_stable_key"] = "私有侧车目标"
    extension["references"] = [declared, sidecar]
    projected = project_references(extension, [source], {
        source["id"]: (None, SimpleNamespace(content=visible + hidden)),
        source["sections"][0]["id"]: (None, SimpleNamespace(locator={"startLine": 1})),
    })
    assert projected["index_state"] == "partial"
    assert [row["id"] for row in projected["references"]] == [sidecar["id"]]
    assert projected["references"][0]["resolution_status"] == "out_of_scope"
    assert "私有" not in json.dumps(projected, ensure_ascii=False)
    assert any(w["code"] == "SOURCE_LOCATOR_UNAVAILABLE" for w in projected["warnings"])
    library = Library(tmp_path / "partial.html", "revision", {
        **indexed_library, "documents": [source], "document_references": projected,
    })
    assert library.references.state == "partial"


def test_converted_native_character_references_open_their_exact_repaired_targets(tmp_path, indexed_library):
    source = indexed_library["documents"][0]
    # Native href="C&amp;amp;D.md" becomes canonical Markdown containing C&amp;D.md,
    # then its rendered anchor has C&D.md. Two occurrences still have distinct repaired targets.
    declarations = [
        ("命名实体", "C&amp;amp;D.md", "C&amp;D.md", "C&amp;D.md", "html"),
        ("数字实体", "C&#38;amp;D.md", "C&amp;D.md", "C&amp;D.md", "explicit_binding"),
        ("属性歧义", "doc.md?a=1&copy=2&a=3", None, "doc.md?a=1©=2&a=3", "html"),
    ]
    expressions = [f"[{label}]({canonical})" for label, _, _, canonical, _ in declarations]
    markdown = "😀 " + " 与 ".join(expressions)
    source["markdown"] = source["sections"][0]["content"] = markdown
    extension = indexed_library["document_references"]
    rows = [extension["references"][i] for i in (0, 6, 7)]
    extension["references"] = rows
    for row, (_, raw, href, _, origin), expression in zip(rows, declarations, expressions, strict=True):
        start = markdown.index(expression)
        row.update(origin=origin, raw_href=raw, source_range={
            "basis": "document_markdown_unicode_codepoints", "start_offset": start, "end_offset": start + len(expression),
        })
        if href is not None:
            row["href"] = href
        row["source"]["content_sha256"] = digest(markdown)

    file = tmp_path / "实体.html"
    assert Library(file, "revision", indexed_library).references.state == "ready"
    file.write_bytes(html_library(indexed_library))
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page()
            page.goto(file.as_uri() + "#doc=document-0")
            for row, (label, *_) in zip(rows, declarations, strict=True):
                link = page.get_by_role("link", name=label, exact=True)
                expect(link).to_have_attribute("href", "#section=" + row["target"]["section_revision_id"])
                link.click()
                preview = page.get_by_role("dialog", name="引用原文")
                section = row["target"]["section_revision_id"].removeprefix("section-")
                expect(preview).to_contain_text(f"已冻结的目标正文 {section}")
                page.keyboard.press("Escape")
        finally:
            browser.close()


def test_source_html_links_match_offline_reader_and_connector_across_blocks(tmp_path, indexed_library):
    from packages.analyzers.document_references import extract

    source = indexed_library["documents"][0]
    markdown = (
        '<div>\n<a href="doc.md?a=1&copy=2&a=3">\n\nOne\n\nTwo\n\n</a>\n</div>'
        "\n\nA second <a href='doc.md?a=1\r\nx=2'>newline</a>."
    )
    source["markdown"] = source["sections"][0]["content"] = markdown
    declarations, _ = extract(markdown, source["path"])
    extension = indexed_library["document_references"]
    rows = [extension["references"][i] for i in (0, 6)]
    extension["references"] = rows
    for row, declaration in zip(rows, declarations, strict=True):
        row.update(origin="html", raw_href=declaration["raw_href"], source_range=declaration["source_range"])
        if declaration["raw_href"] != declaration["href"]:
            row["href"] = declaration["href"]
        row["source"]["content_sha256"] = digest(markdown)
    assert rows[0]["raw_href"] == "doc.md?a=1&copy=2&a=3"
    assert rows[1]["raw_href"] == "doc.md?a=1\r\nx=2" and rows[1]["href"] == "doc.md?a=1\nx=2"
    file = tmp_path / "raw-links.html"
    assert Library(file, "revision", indexed_library).references.state == "ready"
    file.write_bytes(html_library(indexed_library))
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        try:
            page = browser.new_page()
            page.goto(file.as_uri() + "#doc=document-0")
            for row, label in zip(rows, ("One Two", "newline"), strict=True):
                link = page.get_by_role("link", name=label, exact=True)
                expect(link).to_have_attribute("href", "#section=" + row["target"]["section_revision_id"])
                link.click()
                expect(page.get_by_role("dialog", name="引用原文")).to_be_visible()
                page.keyboard.press("Escape")
        finally:
            browser.close()


def test_previous_frozen_math_requires_the_entire_previous_document(tmp_path, indexed_library):
    source = indexed_library["documents"][0]
    ext = indexed_library["document_references"]
    proto = ext["references"][0]
    href = "vks:document/rules"
    markdown = f"😀 公式 $[old](rules.md)$，普通 [real](rules.md) 与 <{href}>。"
    source["markdown"] = source["sections"][0]["content"] = markdown
    rows = []
    for i, expression in enumerate(("[old](rules.md)", "[real](rules.md)", None)):
        row = deepcopy(proto)
        row.update(id=f"ref-{i}", occurrence_key=f"occ-{i}", origin="markdown", raw_href="rules.md" if expression else href)
        row["source"]["content_sha256"] = digest(markdown)
        if expression:
            start = markdown.index(expression)
            row["source_range"].update(start_offset=start, end_offset=start + len(expression))
        else:
            row["source_range"] = None
        rows.append(row)
    ext.update(references=rows, index_state="partial", warnings=[{
        "code": "SOURCE_LOCATOR_UNAVAILABLE", "message": "历史引用缺少位置。", "source_document_revision_id": source["id"],
    }])

    def read():
        return Library(tmp_path / "frozen.html", "fixed", indexed_library).references

    assert read().state == "partial" and len(read().rows) == 3
    ext["source_parser_version"] = 3
    assert read().error == "VKS_REFERENCE_INDEX_INVALID"
    del ext["source_parser_version"]
    removed = rows.pop()
    assert read().error == "VKS_REFERENCE_INDEX_INVALID"
    rows.append(removed)
    rows[0]["source_range"]["start_offset"] += 1
    assert read().error == "VKS_REFERENCE_INDEX_INVALID"


def test_reference_only_cache_does_not_write_terms_or_sections(tmp_path, indexed_library, monkeypatch):
    from vks_connect import library, library_query_cache, library_references

    for module in (library, library_query_cache, library_references):
        monkeypatch.setattr(module, "MIN_SECTIONS", 1)
    source = tmp_path / "library.html"
    source.write_bytes(html_library(indexed_library))
    preference = tmp_path / "profile/default.library.json"
    root = preference.parent / "library-cache"
    monkeypatch.delenv("VKS_CONNECT_LIBRARY_CACHE", raising=False)
    first = library.LibraryStore(preference).select(source)
    assert not root.exists()
    monkeypatch.setenv("VKS_CONNECT_LIBRARY_CACHE", "references")
    cached = library.LibraryStore(preference).current()
    assert cached.references.state == "ready"
    assert cached.references.rows == first.references.rows
    monkeypatch.setattr(library_references, "SourceOccurrences", lambda *_: pytest.fail("parsed twice"))
    assert library.LibraryStore(preference).current().references.rows == first.references.rows
    assert {file.name for file in root.iterdir()} == {"reference-syntax.json", "reference-syntax.key"}
