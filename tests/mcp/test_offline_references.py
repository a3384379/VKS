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
            link.click()
            preview = page.get_by_role("dialog", name="引用原文")
            expect(preview).to_contain_text("目标内容已变化")
            expect(preview).to_contain_text("已冻结的目标正文 9")
            preview.get_by_role("button", name="打开原文").click()
            assert page.url.endswith("#section=section-9")
            page.get_by_role("button", name="文档引用").click()
            links = page.get_by_role("dialog", name="文档引用")
            links.get_by_role("button", name="被引用").click()
            expect(links.get_by_role("button", name="primaryterm", exact=True)).to_be_visible()
            links.get_by_role("button", name="关闭").click()
            page.get_by_role("button", name="返回引用前位置").click()
            assert page.url.endswith("#section=section-0")
            assert not errors and not [url for url in requests if url.startswith(("http:", "https:"))]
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
