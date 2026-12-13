"""Regression coverage for snapshot-bound graph evidence and document reads."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session
from vks_api import mcp_gateway  # noqa: F401  # Loads the source connector package.
from vks_connect import library, library_graphs, library_mcp
from vks_connect.library_graph_contracts import INPUTS, OUTPUTS
from vks_connect.library_graphs import digest_text

ROOT = Path(__file__).resolve().parents[2]
CURRENT_REFERENCES = "应遵守限额[^limit]，详见[办理规则][rules]。"
CURRENT_DEFINITIONS = "[^limit]: 单次金额上限 5000 元。\n\n[rules]: https://example.com/rules"


def scene_fixture(body, *, historical=False):
    origin = {
        "source_release_id": "previous" if historical else "current",
        "document_revision_id": "previous-doc" if historical else "doc",
        "section_revision_id": "previous-section" if historical else "rules",
        "revision_fingerprint": "c" * 64,
        "body_sha256": sha256(body.encode("utf-8")).hexdigest(),
        "relation_to_readable": "same_revision",
    }
    evidence = {
        "key": "policy", "label": "依据", "claim": "此处是图谱主张", "document_label": "材料",
        "document_revision_id": origin["document_revision_id"], "section_revision_id": origin["section_revision_id"],
        "origin": origin,
    }
    return {
        "key": "normal", "label": "日常办理", "applicability": "当单据有效",
        "start_step": "start", "terminal_steps": ["end"], "main_path": ["start", "end"],
        "modules": [{"key": "counter", "label": "窗口", "kind": "menu", "prototype_refs": []}],
        "steps": [{"key": k, "module_key": "counter", "label": k, "action": "按规则操作", "evidence_keys": ["policy"]}
                  for k in ("start", "end")],
        "transitions": [
            {"key": "go", "from_step": "start", "to_step": "end", "kind": "conditional",
             "condition": "校验通过", "outcome": "处理完成", "evidence_keys": ["policy"]},
            {"key": "back", "from_step": "end", "to_step": "start", "kind": "retry",
             "condition": "需要重试", "outcome": "重新核对", "evidence_keys": ["policy"]},
        ],
        "data_objects": [], "effects": [], "impacts": [], "gaps": [], "evidence": [evidence],
    }


@pytest.fixture
def graph_payload():
    current = f"现行正文 🧾\r\n{CURRENT_REFERENCES}\r\n" + "详细条件。" * 100
    previous = "历史原文 🏷️\narchive_only_fixture\n" + "历史规则。" * 100
    return {
        "schema_version": 1,
        "project": {"id": "proj", "name": "项目"},
        "snapshot": {"id": "current", "name": "v2", "sha256": "a" * 64},
        "capabilities": {"business_graphs_version": 1},
        "documents": [{
            "id": "doc", "title": "材料", "markdown": current, "partial": False,
            "sections": [{"id": "rules", "title": "规则", "content": current, "start_line": 1},
                         {"id": "outside", "title": "范围外条款",
                          "content": f"禁止泄漏的范围外正文\n\n{CURRENT_DEFINITIONS}\n\n[unused]: https://example.com/unused"}],
        }, {
            "id": "partial", "title": "仅部分", "partial": True, "markdown": "缺少其余原文。",
            "sections": [{"id": "part", "title": "已打包原文", "content": "严格按本章核对。"}],
        }],
        "bindings": [], "prototypes": [],
        "business_graphs": [
            {"graph_key": "cash", "title": "现金业务", "release_no": release,
             "source_release_id": source, "default_scenario_key": "normal", "menu": {"label": "办理"},
             "scenarios": [scene_fixture(body, historical=source == "previous")]}
            for source, release, body in (("current", "v2", current), ("previous", "v1", previous))
        ],
        "graph_evidence_sections": [{
            "document_revision_id": "previous-doc", "section_revision_id": "previous-section",
            "content": previous, "title": "旧规则", "document_title": "材料", "source_release": "v1",
            "body_sha256": digest_text(previous), "reference_source": "辅助定义", "images": {},
        }],
    }


def write_payload(path, data):
    import base64
    import gzip

    encoded = base64.b64encode(gzip.compress(json.dumps(data).encode("utf-8"))).decode("ascii")
    path.write_text(
        '<script id="vks-payload" type="application/octet-stream" data-encoding="gzip-base64">' + encoded + "</script>",
        encoding="utf-8",
    )
    return path


@pytest.mark.asyncio
async def test_stdio_graph_and_document_contracts(tmp_path, graph_payload):
    source = write_payload(tmp_path / "中文 成品库.html", graph_payload)
    config = tmp_path / "config"
    code = "from vks_connect.cli import main; raise SystemExit(main())"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(ROOT / "packages/vks-connect/src"), str(ROOT)))}
    cli = [sys.executable, "-c", code, "--config-dir", str(config)]
    await asyncio.to_thread(
        subprocess.run, [*cli, "library", "use", str(source), "--host", "qoder"],
        env=env, check=True, capture_output=True,
    )
    params = StdioServerParameters(
        command=cli[0], args=[*cli[1:], "mcp", "--library", "--host", "qoder"], env=env,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert all(not tool.meta for tool in tools.values())
        assert not {"vkl_open_workspace", "save_workspace_document", "vkl_analyze_library"} & tools.keys()
        for name in INPUTS:
            assert tools[name].inputSchema == INPUTS[name] and tools[name].outputSchema == OUTPUTS[name]

        async def call(name, **args):
            result = await client.call_tool(name, args)
            assert not result.isError, result.structuredContent
            if name in OUTPUTS:
                Draft202012Validator(OUTPUTS[name]).validate(result.structuredContent)
            return result.structuredContent["data"]

        info = await call("vkl_get_library_context")
        assert info["host_capabilities"]["ui"] is False
        scope = {"library_ref": info["library_ref"]}
        first = await call("vkl_list_library_graphs", **scope, limit=1, query="日常")
        second = await call("vkl_list_library_graphs", **scope, limit=1, query="日常", cursor=first["next_cursor"])
        current, archived = first["items"][0], second["items"][0]
        assert current["graph_ref"] != archived["graph_ref"]
        assert current["graph_key"] == archived["graph_key"] == "cash"
        assert archived["source_scope"]["source_release_id"] == "previous"

        graph = {**scope, "graph_ref": archived["graph_ref"]}
        target = {**graph, "scenario_key": "normal"}
        overview = await call("vkl_read_library_graph", **graph, operation="overview")
        assert overview["scope_applied"] == "library_only" and overview["scenarios"][0]["counts"]["effects"] == 0
        steps = await call("vkl_read_library_graph", **target, operation="scene", part="steps")
        assert [row["key"] for row in steps["items"]] == ["start", "end"]
        trace = await call("vkl_trace_library_flow", **target, start_step_key="end", direction="incoming")
        assert trace["edges"][0]["from_step"] == "start" and trace["edges"][0]["to_step"] == "end"
        assert trace["edges"][0]["kind"] == "conditional" and trace["edges"][0]["traversal"] == "incoming"
        limited = await call("vkl_trace_library_flow", **target, start_step_key="start", max_depth=0)
        assert [row["key"] for row in limited["nodes"]] == ["start"] and limited["stop_reasons"] == ["depth_limit"]
        ev = await call("vkl_read_library_graph", **target, operation="evidence", evidence_key="policy", max_chars=100)
        original = graph_payload["graph_evidence_sections"][0]["content"]
        assert ev["content"] == original[:100] and ev["source_relation"] == "historical"
        assert ev["body_sha256"] == digest_text(original) != ev["origin"]["revision_fingerprint"]
        assert ev["link_precision"] == "graph_evidence" and "graphEvidence=" in ev["file_url"]
        more = await call("vkl_read_library_graph", **target, operation="evidence", evidence_key="policy",
                          cursor=ev["next_cursor"], max_chars=100)
        assert more["content"] == original[100:200] and more["reference_source"] == "辅助定义"

        current_source = graph_payload["documents"][0]["sections"][0]["content"]
        current_request = dict(scope, graph_ref=current["graph_ref"], scenario_key="normal",
                               operation="evidence", evidence_key="policy", max_chars=100)
        rebuilt = []
        while True:
            segment = await call("vkl_read_library_graph", **current_request)
            assert segment["source_relation"] == "current"
            assert segment["body_sha256"] == digest_text(current_source)
            assert segment["total_chars"] == len(current_source)
            assert segment["offset"] == sum(map(len, rebuilt))
            assert segment["reference_source"] == CURRENT_DEFINITIONS
            assert segment["reference_source_truncated"] is False
            rebuilt.append(segment["content"])
            if segment["next_cursor"] is None:
                break
            current_request["cursor"] = segment["next_cursor"]
        assert "".join(rebuilt) == current_source

        text = await call("vkl_read_library_document", **scope, operation="read", document_revision_id="doc", max_chars=100)
        assert text["content"] == graph_payload["documents"][0]["markdown"][:100] and text["next_offset"] == 100
        for name, args, code in (
            ("vkl_read_library_graph", {**graph, "operation": "overview", "evidence_key": "policy"}, "VKS_INVALID_INPUT"),
            ("vkl_read_library_graph", {**target, "operation": "scene", "limit": 2}, "VKS_INVALID_INPUT"),
            ("vkl_read_library_graph", {**target, "operation": "evidence", "evidence_key": "policy",
                                        "dependency_scope": "within_view"}, "VKS_INVALID_INPUT"),
            ("vkl_list_library_graphs", {**scope, "query": "其他", "cursor": first["next_cursor"]}, "VKS_CURSOR_STALE"),
            ("vkl_read_library_document", {**scope, "operation": "read", "document_revision_id": "partial"},
             "VKS_LIBRARY_DOCUMENT_PARTIAL"),
        ):
            result = await client.call_tool(name, args)
            assert result.isError and result.structuredContent["error"]["code"] == code


def test_view_scope_integrity_and_legacy_evidence(tmp_path, graph_payload, monkeypatch):
    path = tmp_path / "export.html"
    fixed = library.read_library(write_payload(path, graph_payload))[0]
    current, previous = fixed.graphs.graphs
    view = {"view_id": "rules-only", "view_row_version": 1, "dependency_scope": "within_view"}
    fixed.workbench.views = {("rules-only", 1): {"definition": {"object_kind": "section"}}}
    monkeypatch.setattr(fixed.workbench, "selection", lambda **_: ({"doc"}, {"rules"}))
    scoped = fixed.graphs.read_graph(current, "evidence", "normal", evidence_key="policy", **view)
    assert scoped["origin_exact"] and "reference_source" not in scoped
    assert scoped["reference_source_truncated"] is True
    with pytest.raises(library.LibraryError) as old:
        fixed.graphs.read_graph(previous, "evidence", "normal", evidence_key="policy", **view)
    assert old.value.code == "VKS_LIBRARY_SCOPE_UNSUPPORTED"
    toc = fixed.graphs.read_document("doc", "toc", **view)
    assert [row["section_id"] for row in toc["items"]] == ["rules"] and toc["file_url"] is None
    with pytest.raises(library.LibraryError) as outside:
        fixed.graphs.read_document("doc", "read", **view)
    assert outside.value.code == "VKS_LIBRARY_OUTSIDE_SCOPE"

    invalid_payload = deepcopy(graph_payload)
    invalid_payload["graph_evidence_sections"][0]["content"] = "另一段正文"
    invalid = library.read_library(write_payload(path, invalid_payload))[0]
    with pytest.raises(library.LibraryError) as bad_hash:
        invalid.graphs.read_graph(list(invalid.graphs.graphs)[1], "evidence", "normal", evidence_key="policy")
    assert bad_hash.value.code == "VKS_LIBRARY_GRAPH_INTEGRITY"
    legacy = deepcopy(graph_payload)
    del legacy["capabilities"]
    for row in legacy["business_graphs"]:
        del row["source_release_id"]
        del row["scenarios"][0]["evidence"][0]["origin"]
    del legacy["graph_evidence_sections"][0]["body_sha256"]
    old_library = library.read_library(write_payload(path, legacy))[0]
    old_ref = list(old_library.graphs.graphs)[1]
    reply = old_library.graphs.read_graph(old_ref, "evidence", "normal", evidence_key="policy")
    assert reply["origin"] is None and not reply["origin_exact"] and reply["file_url"] is None
    assert reply["content"] == graph_payload["graph_evidence_sections"][0]["content"]
    assert "previous-section" not in old_library.sections
    assert not old_library.search("archive_only_fixture", 20)


def test_evidence_definitions_stay_with_the_exact_packed_revision(tmp_path, graph_payload):
    document = graph_payload["documents"][0]
    document["partial"] = True
    document["markdown"] += f"\n\n{CURRENT_DEFINITIONS}"
    document["sections"].pop()
    equivalent = graph_payload["business_graphs"][1]["scenarios"][0]["evidence"][0]
    current_body = document["sections"][0]["content"]
    equivalent.update(document_revision_id="doc", section_revision_id="rules")
    equivalent["origin"].update(
        section_revision_id="rules", body_sha256=digest_text(current_body), relation_to_readable="verified_equivalent",
    )
    path = tmp_path / "library.html"
    fixed = library.read_library(write_payload(path, graph_payload))[0]
    current, previous = fixed.graphs.graphs
    scoped = fixed.graphs.read_graph(current, "evidence", "normal", evidence_key="policy")
    assert "reference_source" not in scoped and scoped["reference_source_truncated"]

    document["sections"].append({
        "id": "outside", "title": "Definitions",
        "content": f"[^limit]: {'甲' * 4100}\n\n[rules]: https://example.com/rules",
    })
    fixed = library.read_library(write_payload(path, graph_payload))[0]
    current, previous = fixed.graphs.graphs
    current_result = fixed.graphs.read_graph(current, "evidence", "normal", evidence_key="policy")
    assert current_result["reference_source"] == "[rules]: https://example.com/rules"
    assert current_result["reference_source_truncated"]
    equivalent_result = fixed.graphs.read_graph(previous, "evidence", "normal", evidence_key="policy")
    assert equivalent_result["content"] == current_body
    assert equivalent_result["source_relation"] == "verified_equivalent"
    assert "reference_source" not in equivalent_result


def test_evidence_pages_reuse_definitions_within_the_same_scope(tmp_path, graph_payload, monkeypatch):
    index = Mock(wraps=library_graphs.chapter_definitions)
    context = Mock(wraps=library_graphs.definition_context)
    monkeypatch.setattr(library_graphs, "chapter_definitions", index)
    monkeypatch.setattr(library_graphs, "definition_context", context)
    path = write_payload(tmp_path / "library.html", graph_payload)
    fixed = library.read_library(path)[0]
    graph = next(iter(fixed.graphs.graphs))
    original = graph_payload["documents"][0]["sections"][0]["content"]

    def read(**options):
        return fixed.graphs.read_graph(graph, "evidence", "normal", evidence_key="policy", max_chars=100, **options)

    pages = []
    cursor = None
    for offset in (0, 100, 200):
        result = read(cursor=cursor)
        assert result["offset"] == offset
        assert result["content"] == original[offset:offset + 100]
        assert result["body_sha256"] == digest_text(original)
        assert result["total_chars"] == len(original)
        assert result["reference_source"] == CURRENT_DEFINITIONS
        assert result["reference_source_truncated"] is False
        pages.append(result)
        cursor = result["next_cursor"]
    assert (index.call_count, context.call_count) == (1, 1)
    assert read() == pages[0]

    scopes = {1: {"rules"}, 2: {"rules", "outside"}}
    monkeypatch.setattr(
        fixed.workbench, "selection", lambda *, view_id, view_row_version: ({"doc"}, scopes[view_row_version]),
    )
    view = {"view_id": "pinned", "view_row_version": 1}
    wide = read(**view)
    narrow = read(**view, dependency_scope="within_view")
    expanded = read(view_id="pinned", view_row_version=2, dependency_scope="within_view")
    assert wide["reference_source"] == expanded["reference_source"] == CURRENT_DEFINITIONS
    assert "reference_source" not in narrow and narrow["reference_source_truncated"] is True
    assert read(**view, dependency_scope="within_view") == narrow
    assert read(**view) == wide
    assert (index.call_count, context.call_count) == (1, 4)

    reopened = library.read_library(path)[0]
    assert reopened.graphs.read_graph(
        graph, "evidence", "normal", evidence_key="policy", max_chars=100, cursor=pages[0]["next_cursor"],
    ) == pages[1]
    assert (index.call_count, context.call_count) == (2, 5)


def test_evidence_definition_caches_evict_entries_and_skip_large_indexes(tmp_path, graph_payload, monkeypatch):
    index = Mock(wraps=library_graphs.chapter_definitions)
    monkeypatch.setattr(library_graphs, "chapter_definitions", index)
    monkeypatch.setattr(library_graphs, "DEFINITION_DOCUMENT_CACHE_SIZE", 2)
    monkeypatch.setattr(library_graphs, "EVIDENCE_CONTEXT_CACHE_SIZE", 2)
    monkeypatch.setattr(library_graphs, "DEFINITION_INDEX_CHAR_LIMIT", 200)
    document = graph_payload["documents"][0]
    graph = graph_payload["business_graphs"][0]
    graph_payload["documents"] = []
    graph_payload["business_graphs"] = []
    for ordinal in range(4):
        doc, record = deepcopy((document, graph))
        doc["id"] = f"doc-{ordinal}"
        record["graph_key"] = f"graph-{ordinal}"
        for item in doc["sections"]:
            item["id"] += f"-{ordinal}"
        if ordinal == 3:
            doc["sections"][1]["content"] += "\n\n[^oversized]: " + "甲" * 300
        evidence = record["scenarios"][0]["evidence"][0]
        evidence.update(document_revision_id=doc["id"], section_revision_id=doc["sections"][0]["id"])
        evidence["origin"].update(document_revision_id=doc["id"], section_revision_id=doc["sections"][0]["id"])
        graph_payload["documents"].append(doc)
        graph_payload["business_graphs"].append(record)

    fixed = library.read_library(write_payload(tmp_path / "library.html", graph_payload))[0]
    refs = list(fixed.graphs.graphs)

    def read(ref):
        return fixed.graphs.read_graph(ref, "evidence", "normal", evidence_key="policy")

    first = read(refs[0])
    for ref in refs[1:3]:
        assert read(ref)["reference_source"] == CURRENT_DEFINITIONS
    assert list(fixed.graphs._document_definitions) == ["doc-1", "doc-2"]
    assert len(fixed.graphs._evidence_contexts) == 2
    assert read(refs[0]) == first and index.call_count == 4

    oversized = read(refs[3])
    assert oversized["reference_source"] == CURRENT_DEFINITIONS
    assert read(refs[3]) == oversized and index.call_count == 5
    assert "doc-3" not in fixed.graphs._document_definitions
    assert len(fixed.graphs._evidence_contexts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_two_byte_checks_and_cross_process_selection_generation(tmp_path, graph_payload, monkeypatch, parallel):
    from vks_connect import library_integrity

    if parallel:
        monkeypatch.setattr(library_integrity, "PARALLEL_MIN_BYTES", 1)
        monkeypatch.setattr(library_integrity.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(library, "CTIME_TRACKS_CHANGES", False)
    path = write_payload(tmp_path / "first.html", graph_payload)
    relocated = tmp_path / "relocated.html"
    shutil.copyfile(path, relocated)
    preference = tmp_path / "profile.json"
    store = library.LibraryStore(preference)
    external = library.LibraryStore(preference)
    first = store.select(path)
    checks = []
    verifier = "matches_segments" if parallel else "verify_digest"
    verify = getattr(library, verifier)

    def counted(*args):
        checks.append(args[0])
        return verify(*args)

    monkeypatch.setattr(library, verifier, counted)
    server = library_mcp.create_library_server(store, "test", host="generic")
    async with create_connected_server_and_client_session(server, raise_exceptions=True) as client:
        params = {"library_ref": first.ref, "query": "现行正文"}
        result = await client.call_tool("vkl_search_library", params)
        assert not result.isError and checks == [path, path]
        checks.clear()
        graph = next(iter(first.graphs.graphs))
        evidence_params = {"library_ref": first.ref, "graph_ref": graph, "operation": "evidence",
                           "scenario_key": "normal", "evidence_key": "policy", "max_chars": 100}
        for _ in range(2):
            page = await client.call_tool("vkl_read_library_graph", evidence_params)
            assert not page.isError and page.structuredContent["data"]["reference_source"] == CURRENT_DEFINITIONS
            evidence_params["cursor"] = page.structuredContent["data"]["next_cursor"]
        assert checks == [path] * 4
        captured = store.begin(first.ref)
        assert external.select(relocated).ref == first.ref
        with pytest.raises(library.LibraryError) as error:
            store.finish(captured)
        assert error.value.code == "VKS_LIBRARY_CHANGED"
        again = await client.call_tool("vkl_search_library", params)
        assert not again.isError and again.structuredContent["data"][0]["file_url"].startswith(relocated.as_uri())


def test_frozen_library_tool_catalog():
    from scripts.freeze_library_contracts import CATALOG, render

    assert CATALOG.read_text(encoding="utf-8") == render()
    assert set(INPUTS) == set(OUTPUTS)
    for value in (*INPUTS.values(), *OUTPUTS.values()):
        Draft202012Validator.check_schema(value)


def test_lexical_postings_keep_old_substrings_scores_and_offsets(tmp_path, graph_payload, monkeypatch):
    rows = graph_payload["documents"][0]["sections"]
    rows.extend({"id": f"section-{index}", "title": "业务条款",
                 "content": f"编号 {index}。\n" + "长文前部没有结论。" * 80 + (
                     "月底按原规则计费；prepayments 成功才算办理。" if index % 31 == 0 else "后置要求。"
                 )} for index in range(103))
    fixed = library.read_library(write_payload(tmp_path / "index.html", graph_payload))[0]
    eligible = set(fixed.sections) - {"section-0"}
    queries = ("费", "pay", "原规则计费；prepay", "没有这个命中", "编号 后置要求")
    expected = [fixed.search(query, 20, eligible=eligible) for query in queries]
    assert any(row["section_id"] == "section-31" for row in expected[1])

    monkeypatch.setattr(fixed._lexical, "select", lambda sections, *_: (
        sid for sid in sections if sid in eligible
    ))
    assert [fixed.search(query, 20, eligible=eligible) for query in queries] == expected


def test_browser_opens_pinned_historical_graph_evidence(tmp_path, graph_payload):
    from playwright.sync_api import expect, sync_playwright
    from vks_api.readonly_export import html_library

    from tests.ui.test_frontend_browser import chromium_path

    # Production exports contain at most one projection per business key.
    graph_payload["business_graphs"][1]["graph_key"] = "archive"
    path = tmp_path / "只读 原文.html"
    path.write_bytes(html_library(graph_payload))
    fixed = library.read_library(path)[0]
    archived = list(fixed.graphs.graphs)[1]
    result = fixed.graphs.read_graph(archived, "evidence", "normal", evidence_key="policy")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        page = browser.new_page(viewport={"width": 430, "height": 780}, offline=True)
        page.goto(result["file_url"])
        dialog = page.get_by_role("dialog", name="关联文档预览")
        expect(dialog).to_contain_text("历史原文 🏷️")
        expect(dialog).to_contain_text("图谱依据版本 v1")
        expect(dialog).not_to_contain_text("现行正文")
        page.get_by_role("button", name="关闭原文", exact=True).click()
        expect(dialog).not_to_be_visible()
        page.goto(result["file_url"].replace("sectionRevision=previous-section", "sectionRevision=rules"))
        expect(dialog).not_to_be_visible()
        browser.close()


def test_library_installer_only_manages_its_own_entry(tmp_path):
    from vks_connect.library_install import OWNER_FIELD, update_config

    config = tmp_path / "mcp.json"
    other = {"command": "another-mcp", "args": ["start"], "env": {"KEEP": "synthetic"}}
    settings = {"mcpServers": {"other": other}, "theme": "dark"}
    config.write_text(json.dumps(settings), encoding="utf-8")
    initial = {"command": "/VKS/old/vks-connect", "args": ["mcp", "--library", "--host", "trae"]}
    assert update_config(config, "trae", initial) == "added"
    assert update_config(config, "trae", initial) == "unchanged"
    upgraded = {**initial, "command": "/VKS/new/vks-connect"}
    assert update_config(config, "trae", upgraded) == "updated"
    assert json.loads(config.read_text())["mcpServers"]["vkl"] == {
        **upgraded, "env": {OWNER_FIELD: "vks-connect:trae"},
    }
    assert update_config(config, "trae", initial) == "updated"
    assert update_config(config, "trae", remove=True) == "removed"
    assert json.loads(config.read_text()) == settings

    settings["mcpServers"]["vkl"] = other
    config.write_text(json.dumps(settings), encoding="utf-8")
    with pytest.raises(ValueError, match="已有同名 MCP"):
        update_config(config, "trae", upgraded)
    assert json.loads(config.read_text()) == settings


def test_term_cache_reuses_content_across_profiles_and_recovers(tmp_path, graph_payload, monkeypatch):
    import vks_connect.library as reader

    monkeypatch.setattr(reader, "MIN_SECTIONS", 1)
    monkeypatch.setenv("VKS_CONNECT_LIBRARY_CACHE", "on")
    path = write_payload(tmp_path / "source.html", graph_payload)
    profile = tmp_path / "profiles"
    first_store = library.LibraryStore(profile / "codex.library.json")
    first = first_store.select(path)
    saved = list(first_store.cache_root.glob("*.terms"))
    assert len(saved) == 1
    cache_file = saved[0]
    relocated = tmp_path / "renamed library.html"
    shutil.copyfile(path, relocated)
    other = library.LibraryStore(profile / "qoder.library.json")

    def expect_no_rebuild(_):
        pytest.fail("cached term statistics should be reused")

    with monkeypatch.context() as patch:
        patch.setattr(reader, "terms", expect_no_rebuild)
        second = other.select(relocated)
    assert second.ref == first.ref
    assert second.path == relocated
    assert list(other.cache_root.glob("*.terms")) == saved
    old = first.search("现行正文", 10)
    new = second.search("现行正文", 10)
    assert new[0]["file_url"] == relocated.as_uri() + "#section=rules"
    assert [(row["section_id"], row["excerpt"]) for row in new] == [
        (row["section_id"], row["excerpt"]) for row in old
    ]

    valid = cache_file.read_bytes()
    cache_file.write_bytes(valid[:-4] + b"garbage")
    rebuilt = library.LibraryStore(other.preference_path).current(second.ref)
    assert rebuilt.search("现行正文", 10) == new
    assert cache_file.read_bytes() == valid

    # Source validation precedes cache access, even if the old entry still exists.
    relocated.write_bytes(b"corrupt HTML")
    with pytest.raises(library.LibraryError) as invalid:
        library.LibraryStore(other.preference_path).current(second.ref)
    assert invalid.value.code == "VKS_LIBRARY_INVALID"


def test_term_cache_write_failure_falls_back_and_never_removes_unowned_files(tmp_path, graph_payload, monkeypatch):
    from vks_connect import library_cache

    monkeypatch.setattr(library, "MIN_SECTIONS", 1)
    monkeypatch.setenv("VKS_CONNECT_LIBRARY_CACHE", "on")
    path = write_payload(tmp_path / "source.html", graph_payload)
    store = library.LibraryStore(tmp_path / "default.library.json")
    store.cache_root.mkdir()
    unrelated = store.cache_root / "unrelated.terms"
    unrelated.write_bytes(b"keep")
    monkeypatch.setattr(library_cache, "DISK_BYTES", 1)
    assert store.select(path).search("现行正文", 10)
    assert list(store.cache_root.iterdir()) == [unrelated]
    with monkeypatch.context() as patch:
        def cannot_write(*_args, **_kwargs):
            raise PermissionError("read-only disk")

        patch.setattr(library_cache, "DISK_BYTES", 512 * 1024 * 1024)
        patch.setattr(library_cache.tempfile, "NamedTemporaryFile", cannot_write)
        assert library.LibraryStore(store.preference_path).current().search("现行正文", 10)


@pytest.mark.asyncio
async def test_qoder_mcp_app_opens_only_after_host_advertises_the_app_protocol(tmp_path, graph_payload):
    from vks_connect.library_tool_contract import SIDEBAR_TOOL
    from vks_connect.sidebar import MIME_TYPE, SIDEBAR_URI

    from scripts.smoke_vks_connector import initialize_mcp_app

    store = library.LibraryStore(tmp_path / "qoder.library.json")
    selected = store.select(write_payload(tmp_path / "saved.html", graph_payload))
    root = ROOT / "packages/vks-connect/src"
    code = "from vks_connect.cli import main; raise SystemExit(main())"
    params = StdioServerParameters(
        command=sys.executable, args=["-c", code, "--config-dir", str(tmp_path), "mcp", "--library", "--host", "qoder"],
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(root), str(ROOT)))},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        assert not (await client.list_resources()).resources
        result = await client.call_tool(SIDEBAR_TOOL, {})
        assert result.isError and result.structuredContent["error"]["code"] == "VKS_READONLY_PROFILE"
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await initialize_mcp_app(client)
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert tools[SIDEBAR_TOOL].meta["qoder/ui"]["entrypoints"] == [{"type": "global"}]
        assert "openai/ui" not in tools[SIDEBAR_TOOL].meta
        assert tools[SIDEBAR_TOOL].annotations.readOnlyHint
        assert tools[SIDEBAR_TOOL].meta["ui"]["resourceUri"] == SIDEBAR_URI
        assert "vkl_library_chatgpt_plan" not in tools
        [content] = (await client.read_resource(SIDEBAR_URI)).contents
        assert content.mimeType == MIME_TYPE and content.meta["qoder/ui"]["preferredDisplayMode"] == "fullscreen"
        assert len(content.text.encode("utf-8")) < 5_000_000
        result = await client.call_tool(SIDEBAR_TOOL, {})
        assert not result.isError
        data = result.structuredContent["data"]
        assert data["view"] == "library" and data["host"] == "qoder"
        assert data["library"]["library_ref"] == selected.ref
        assert data["library"]["host_capabilities"]["ui"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_sdk_cancel_stops_file_verification_without_publishing_old_result(tmp_path, graph_payload, monkeypatch,
                                                                               parallel):
    from threading import Event

    from mcp import types
    from vks_connect import library_integrity

    monkeypatch.setattr(library, "CTIME_TRACKS_CHANGES", False)
    if parallel:
        monkeypatch.setattr(library_integrity, "PARALLEL_MIN_BYTES", 1)
        monkeypatch.setattr(library_integrity.os, "cpu_count", lambda: 4)
    path = write_payload(tmp_path / "cancel.html", graph_payload)
    with path.open("ab") as stream:
        stream.write(b" " * (4 * 1024 * 1024))
    store = library.LibraryStore(tmp_path / "selection.json")
    fixed = store.select(path)
    reached, stopped = asyncio.Event(), asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    verifier = "matches_segments" if parallel else "verify_digest"
    verify = getattr(library, verifier)

    def watch(*args):
        checkpoint = args[-1]

        def visit():
            if not release.is_set():
                loop.call_soon_threadsafe(reached.set)
                release.wait(timeout=2.0)
            checkpoint()

        try:
            return verify(*args[:-1], visit)
        except asyncio.CancelledError:
            loop.call_soon_threadsafe(stopped.set)
            raise

    monkeypatch.setattr(library, verifier, watch)
    server = library_mcp.create_library_server(store, "test", host="generic")

    async with create_connected_server_and_client_session(server, raise_exceptions=True) as client:
        request_id = client._request_id
        request = asyncio.create_task(client.call_tool(library_mcp.SEARCH, {
            "library_ref": fixed.ref, "query": "现行正文",
        }))
        try:
            await asyncio.wait_for(reached.wait(), timeout=2.0)
            await client.send_notification(types.ClientNotification(types.CancelledNotification(
                params=types.CancelledNotificationParams(requestId=request_id, reason="read cancelled by host"),
            )))
            # A subsequent ping confirms that the session processed cancellation.
            await client.send_ping()
            release.set()
            await asyncio.wait_for(stopped.wait(), timeout=2.0)
        finally:
            release.set()
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        next_request = await client.call_tool(library_mcp.CONTEXT, {})
        assert not next_request.isError and next_request.structuredContent["data"]["library_ref"] == fixed.ref


@pytest.fixture
def projected_library(tmp_path, graph_payload, monkeypatch):
    from vks_connect.library_cache import MIN_SECTIONS

    if os.name != "posix":
        pytest.skip("Authenticated query projections require POSIX owner checks")
    monkeypatch.setenv("VKS_CONNECT_LIBRARY_CACHE", "on")
    graph_payload["documents"][0]["sections"].extend(
        {"id": f"rules-{index}", "title": f"支付规则 {index}", "content": "核对续费条款与 PRE123 单据。"}
        for index in range(MIN_SECTIONS)
    )
    source = write_payload(tmp_path / "中库 合同.html", graph_payload)
    with source.open("ab") as stream:
        stream.write(b" ")
    preference = tmp_path / "profile/default.library.json"
    store = library.LibraryStore(preference)
    selected = store.select(source)
    entry = store.query_root / (selected.ref + ".query")
    assert entry.is_file() and entry.stat().st_mode & 0o077 == 0
    return preference, selected, entry


def projected_stdio(preference, enabled, prelude="", *, host="codex"):
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-c", prelude + "\nfrom vks_connect.cli import main; raise SystemExit(main())",
            "--config-dir", str(preference.parent), "mcp", "--library", "--host", host,
            "--library-profile", preference.name.removesuffix(".library.json"),
        ],
        env={
            "PYTHONPATH": os.pathsep.join((str(ROOT / "packages/vks-connect/src"), str(ROOT))),
            "VKS_CONNECT_LIBRARY_CACHE": "on" if enabled else "off",
        },
    )


@pytest.mark.asyncio
async def test_query_projection_preserves_sdk_discovery_results_and_handoff(projected_library):
    preference, selected, _ = projected_library
    queries = [
        {"query": "续费条款", "retrieval_mode": "keyword"},
        {"query": "费", "retrieval_mode": "keyword"},
        {"query": "RE12", "retrieval_mode": "keyword"},
        {"query": "没有命中", "retrieval_mode": "keyword"},
        {"query": "支付有哪些规则以及如何核对单据", "retrieval_mode": "auto"},
        {"query": "核对和续费", "retrieval_mode": "auto", "subqueries": ["核对", "续费"]},
    ]

    async def read_session(enabled):
        from mcp import types
        from mcp.shared.message import SessionMessage

        sdk_ready = preference.parent / "allow-full-sdk"
        guard = f"""
import sys
from pathlib import Path
class FullServerGuard:
    def find_spec(self, name, *args):
        if name == "mcp" and not Path({str(sdk_ready)!r}).exists():
            raise RuntimeError("Fast discovery/search unexpectedly loaded the full SDK")
sys.meta_path.insert(0, FullServerGuard())
"""
        async with stdio_client(projected_stdio(preference, enabled, guard if enabled else "")) as (read, write):
            if enabled:
                # Cover the real Codex probe before its legacy initialize handshake.
                discover = types.JSONRPCMessage(types.JSONRPCRequest(
                    jsonrpc="2.0", id="discover", method="server/discover",
                    params={"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}},
                ))
                await write.send(SessionMessage(discover))
                async with asyncio.timeout(3):
                    message = (await read.receive()).message.root
                assert message.id == "discover" and message.error.code == -32602

            async def progress(*_):
                pass

            async with ClientSession(read, write) as client:
                initialize = await client.initialize()
                tools = await client.list_tools()
                resources = await client.list_resources()
                [entry] = resources.resources
                assert initialize.serverInfo.name == "vkl"
                assert all(t.name.startswith("vkl_") for t in tools.tools)
                assert entry.title == "VKL"
                version = initialize.serverInfo.version
                assert str(entry.uri) == f"ui://vks/workspace-{version}.html"
                sidebar = next(tool for tool in tools.tools if tool.name == "vkl_open_workspace")
                assert sidebar.meta["ui"]["resourceUri"] == str(entry.uri)
                resource = await client.read_resource(entry.uri)
                [current_ui] = resource.contents
                assert f'const pluginVersion = "{version}";' in current_ui.text
                for legacy_uri in ("ui://vks/workspace.html", "ui://vks/workspace-5.2.0.html"):
                    [legacy_ui] = (await client.read_resource(legacy_uri)).contents
                    assert str(legacy_ui.uri) == legacy_uri and legacy_ui.text == current_ui.text
                context = await client.call_tool(
                    library_mcp.CONTEXT, {}, progress_callback=progress, meta={"threadId": "codex-fixture"},
                )
                results = [
                    await client.call_tool(
                        library_mcp.SEARCH, {"library_ref": selected.ref, **query},
                        progress_callback=progress, meta={"threadId": "codex-fixture"},
                    )
                    for query in queries
                ]
                section = await client.call_tool(
                    library_mcp.SECTION, {"library_ref": selected.ref, "section_id": "rules"},
                )
                assert not section.isError
                sdk_ready.touch()
                bindings = await client.call_tool(
                    library_mcp.BINDINGS, {"library_ref": selected.ref, "section_id": "rules"},
                )
                assert not bindings.isError
                assert await client.list_tools() == tools
                assert await client.call_tool(library_mcp.CONTEXT, {}) == context
        assert all(not reply.isError for reply in [context, *results])
        return initialize, tools, resources, resource, context, results, section

    assert await read_session(True) == await read_session(False)


@pytest.mark.asyncio
async def test_query_projection_rejects_changes_and_rebuilds_tampered_cache(projected_library):
    preference, selected, entry = projected_library
    with entry.open("r+b") as stream:
        stream.seek(-1, os.SEEK_END)
        last = stream.read(1)
        stream.seek(-1, os.SEEK_END)
        stream.write(bytes([last[0] ^ 1]))
    broken = entry.stat().st_ino
    async with stdio_client(projected_stdio(preference, True)) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        context = await client.call_tool(library_mcp.CONTEXT, {})
        assert not context.isError
    assert entry.stat().st_ino != broken
    async with stdio_client(projected_stdio(preference, True)) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        context = await client.call_tool(library_mcp.CONTEXT, {})
        assert context.structuredContent["data"]["library_ref"] == selected.ref
        details = selected.path.stat()
        with selected.path.open("r+b") as stream:
            stream.seek(-1, os.SEEK_END)
            stream.write(b"\n")
        os.utime(selected.path, ns=(details.st_atime_ns, details.st_mtime_ns))
        response = await client.call_tool(library_mcp.SEARCH, {
            "library_ref": selected.ref, "query": "续费", "retrieval_mode": "keyword",
        })
        assert response.isError
        assert response.structuredContent["error"]["code"] == "VKS_LIBRARY_CHANGED"


@pytest.mark.asyncio
async def test_cancelled_projected_sdk_query_keeps_session_usable(tmp_path, projected_library):
    from mcp import types
    from mcp.shared.exceptions import McpError

    preference, selected, _ = projected_library
    ready = tmp_path / "checking-original"
    prelude = f"""
from pathlib import Path
import time
from vks_connect.library_query_route import QueryRoute
verify = QueryRoute._verified
def pause_once(self, path, signature, checkpoint):
    ready = Path({str(ready)!r})
    if not ready.exists():
        ready.touch()
        end = time.monotonic() + 3
        while time.monotonic() < end:
            checkpoint()
            time.sleep(0.005)
    return verify(self, path, signature, checkpoint)
QueryRoute._verified = pause_once
"""
    async with stdio_client(projected_stdio(preference, True, prelude)) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        assert not (await client.call_tool(library_mcp.CONTEXT, {})).isError
        ident = client._request_id
        query = {"library_ref": selected.ref, "query": "续费条款", "retrieval_mode": "keyword"}
        request = asyncio.create_task(client.call_tool(library_mcp.SEARCH, query))
        try:
            async with asyncio.timeout(2):
                while not ready.exists():
                    await asyncio.sleep(0.005)
                await client.send_notification(types.ClientNotification(types.CancelledNotification(
                    params=types.CancelledNotificationParams(requestId=ident, reason="cancel first query"),
                )))
                with pytest.raises(McpError, match="Request cancelled"):
                    await request
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        assert not (await client.call_tool(library_mcp.SEARCH, query)).isError


@pytest.mark.asyncio
async def test_projected_qoder_app_preserves_sidebar_reply(projected_library):
    from scripts.smoke_vks_connector import initialize_mcp_app

    preference, selected, _ = projected_library
    params = projected_stdio(preference, True, host="qoder")
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await initialize_mcp_app(client)
        sidebar = await client.call_tool("vkl_open_workspace", {})
        assert not sidebar.isError
        data = sidebar.structuredContent["data"]
        assert data["library"]["library_ref"] == selected.ref
        assert data["host"] == "qoder" and data["library"]["host_capabilities"]["ui"]
        readback = await client.call_tool(library_mcp.SECTION, {
            "library_ref": selected.ref, "section_id": "rules",
        })
        assert not readback.isError
        assert await client.call_tool("vkl_open_workspace", {}) == sidebar


def test_parallel_evidence_shares_work_cancels_waiters_and_retries(tmp_path, graph_payload, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    fixed = library.read_library(write_payload(tmp_path / "library.html", graph_payload))[0]
    graphs = fixed.graphs
    graph = next(iter(graphs.graphs))
    paused, resume, waiting = Event(), Event(), Event()
    original = library_graphs.chapter_definitions

    def slow(*args):
        paused.set()
        assert resume.wait(5)
        return original(*args)

    def read(checkpoint=lambda: None):
        return graphs.read_graph(graph, "evidence", "normal", evidence_key="policy", checkpoint=checkpoint)

    def cancel():
        raise InterruptedError

    index = Mock(side_effect=[ValueError("retry")])
    monkeypatch.setattr(library_graphs, "chapter_definitions", index)
    with pytest.raises(ValueError, match="retry"):
        read()
    assert not graphs._pending_definitions
    index.reset_mock()
    index.side_effect = slow
    contexts = Mock(wraps=library_graphs.definition_context)
    monkeypatch.setattr(library_graphs, "definition_context", contexts)
    with ThreadPoolExecutor(max_workers=4) as pool:
        leader = pool.submit(read)
        assert paused.wait(5)
        try:
            follower = pool.submit(read, waiting.set)
            assert waiting.wait(5)
            with pytest.raises(InterruptedError):
                pool.submit(read, cancel).result(timeout=3)
            last = pool.submit(read)
        finally:
            resume.set()
        assert leader.result() == follower.result() == last.result()
    assert index.call_count == contexts.call_count == 1
    assert not graphs._pending_definitions


def test_document_toc_renders_only_page_within_scope_and_budget(projected_library, monkeypatch):
    _, fixed, _ = projected_library
    url = Mock(wraps=fixed.url)
    monkeypatch.setattr(fixed, "url", url)
    toc = fixed.graphs.read_document
    middle = toc("doc", "toc", offset=200, limit=20)
    assert middle["total_items"] == len(fixed.documents["doc"].section_ids)
    assert middle["next_offset"] == 220
    assert [call.args[0] for call in url.call_args_list if call.args] == fixed.documents["doc"].section_ids[200:220]
    view = "only", 1
    allowed = {f"rules-{i}" for i in range(0, 100, 2)}
    monkeypatch.setattr(fixed.workbench, "selection", lambda **kwargs: ({"doc"}, allowed))
    monkeypatch.setattr(fixed.workbench, "views", {view: {"definition": {"object_kind": "section"}}})
    url.reset_mock()
    url.side_effect = lambda sid: "file:///" + "a" * 1500 + sid
    page = toc("doc", "toc", offset=2, limit=20, view_id=view[0], view_row_version=1, dependency_scope="within_view")
    assert page["total_items"] == 50 and page["file_url"] is None
    assert page["next_offset"] == 2 + len(page["items"]) < 22
    assert "response_budget" in page["stop_reasons"] and library_graphs.size(page) <= 16 * 1024
    assert url.call_count == len(page["items"]) + 1
    assert all(call.args[0] in allowed for call in url.call_args_list)


def test_projection_remembers_only_deterministic_overflow(projected_library, monkeypatch):
    import fcntl

    from vks_connect import library_query_cache as cache

    _, fixed, entry = projected_library
    root, raw = entry.parent, fixed.path.read_bytes()
    entry.unlink()
    budget = cache.MAX_DB_BYTES
    build = Mock(wraps=cache._write_index)
    monkeypatch.setattr(cache, "_write_index", build)

    def save():
        cache.save_projection(fixed, raw, root, lambda: None)

    with (root / "write.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        save()
    assert not build.called and not entry.exists()
    with monkeypatch.context() as patch:
        patch.setattr(cache, "_private_opener", Mock(side_effect=OSError(28, "no space")))
        save()
    assert not entry.exists() and not (root / "oversize.json").exists()
    assert build.call_count == 1
    monkeypatch.setattr(cache, "MAX_DB_BYTES", cache.PAGE_BYTES * 4)
    save()
    save()
    assert (root / "oversize.json").is_file() and build.call_count == 2 and not entry.exists()
    with monkeypatch.context() as patch:
        patch.setattr(cache, "FORMAT", (*cache.FORMAT, "next"))
        save()
    assert build.call_count == 3
    monkeypatch.setattr(cache, "MAX_DB_BYTES", budget)
    save()
    assert entry.is_file() and build.call_count == 4


def test_projected_read_checks_offsets_fingerprint_and_source(projected_library, monkeypatch):
    from vks_connect.library_query_route import ProjectionFallback, QueryRoute

    preference, fixed, entry = projected_library
    route = QueryRoute(preference, entry.parent)
    args = {"library_ref": fixed.ref, "section_id": "rules", "max_chars": 100}
    length = len(fixed.sections["rules"].content)

    def read(**extra):
        return route.call(library_mcp.SECTION, {**args, **extra}, "codex", False, lambda: None)["data"]

    try:
        for offset in (0, 1, length - 1, length):
            assert read(offset=offset) == fixed.read("rules", offset, 100)
        for invalid in ({"offset": length + 1}, {"max_chars": 99}, {"offset": True}, {"offset": -1},
                        {"library_ref": "0" * 64}, {"view_id": "private"}, {"section_id": "absent"}):
            with pytest.raises(ProjectionFallback):
                read(**invalid)
        original = route.projection.read

        def change(*args):
            result = original(*args)
            with fixed.path.open("ab") as stream:
                stream.write(b" ")
            return result

        monkeypatch.setattr(route.projection, "read", change)
        with pytest.raises(ProjectionFallback):
            read()
    finally:
        route.close()


def test_projected_local_vectors_keep_hybrid_order_and_unicode(projected_library, graph_payload, monkeypatch):
    import base64
    import struct

    from vks_connect import library_query_cache, local_embeddings
    from vks_connect.library_query_route import ProjectionFallback, QueryRoute
    from vks_connect.library_retrieval import local_search

    preference, _, entry = projected_library
    vector = [1.0] + [0.0] * 511
    graph_payload["local_rag"] = {
        "encoding": "float32-le-base64", "profile": local_embeddings.PROFILE, "model": local_embeddings.MODEL,
        "dimensions": 512, "chunks": [
            {"section_id": sid, "vector": base64.b64encode(struct.pack("<512f", a, b, *vector[2:])).decode()}
            for sid, a, b in (("rules", 0.5, 0.6), ("rules-2", 0.1, 0.3), ("rules-2", 1, 0))
        ],
    }
    graph_payload["documents"][0]["sections"][-1]["content"] = "🧾中" * 102
    source = write_payload(preference.parent / "local.html", graph_payload)
    fixed = library.LibraryStore(preference).select(source)
    embed = Mock(return_value=vector)
    monkeypatch.setattr(local_embeddings, "local_query", embed)
    route = QueryRoute(preference, entry.parent)
    args = {"library_ref": fixed.ref, "query": "核对续费"}
    try:
        result = route.call(library_mcp.SEARCH, args, "codex", False, lambda: None)
        assert result["retrieval"]["vector_source"] == "local"
        assert route.call(library_mcp.SEARCH, args, "codex", False, lambda: None) == result
        assert embed.call_count == 1
        route.call(library_mcp.SEARCH, {**args, "limit": 2}, "codex", False, lambda: None)
        assert embed.call_count == 2
        assert result["data"] == local_search(fixed, args["query"])
        sid = graph_payload["documents"][0]["sections"][-1]["id"]
        page = route.call(library_mcp.SECTION, {
            "library_ref": fixed.ref, "section_id": sid, "offset": 1, "max_chars": 101,
        }, "codex", False, lambda: None)
        assert page["data"] == fixed.read(sid, 1, 101)
        assert page["data"]["content"].startswith("中🧾") and page["data"]["next_offset"] == 102
        route.close()
        (entry.parent / (fixed.ref + ".query")).unlink()
        monkeypatch.setattr(library_query_cache, "MAX_VECTOR_BYTES", 1)
        library.LibraryStore(preference).select(source)
        with pytest.raises(ProjectionFallback):
            route.call(library_mcp.SEARCH, args, "codex", False, lambda: None)
    finally:
        route.close()


def test_cold_read_does_not_wait_for_projection_build(projected_library, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from vks_connect import library_query_cache as cache

    preference, fixed, entry = projected_library
    entry.unlink()
    started, resume, done = Event(), Event(), Event()
    publish = cache._publish

    def paused(*args):
        started.set()
        try:
            if resume.wait(10):
                publish(*args)
        finally:
            done.set()

    monkeypatch.setattr(cache, "_publish", paused)
    with ThreadPoolExecutor(max_workers=1) as worker:
        request = worker.submit(library.LibraryStore(preference).current)
        try:
            assert started.wait(5)
            assert request.result(timeout=2).ref == fixed.ref
            assert not entry.exists()
        finally:
            resume.set()
            assert done.wait(5)
    assert entry.exists()


def test_projection_hint_never_selects_a_different_same_size_library(projected_library):
    from vks_connect.library_query_route import ProjectionFallback, QueryRoute

    preference, first, entry = projected_library
    other = first.path.with_name("same-size.html")
    other.write_bytes(first.path.read_bytes()[:-1] + b"\n")
    store = library.LibraryStore(preference)
    second = store.select(other)
    assert second.ref != first.ref and first.path.stat().st_size == other.stat().st_size
    hint = entry.parent / "latest.json"
    stale = hint.read_bytes()
    assert json.loads(stale)["ref"] == second.ref
    route = QueryRoute(preference, entry.parent)

    def context():
        return route.call(library_mcp.CONTEXT, {}, "codex", False, lambda: None)["data"]

    try:
        assert context()["library_ref"] == second.ref
        store.select(first.path)
        hint.write_bytes(stale)
        assert context()["library_ref"] == first.ref
        with pytest.raises(ProjectionFallback):
            route.call(library_mcp.SECTION, {"library_ref": second.ref, "section_id": "rules"},
                       "codex", False, lambda: None)
        route.close()
        hint.write_text('{"ref":"../untrusted","size":1}')
        assert context()["library_ref"] == first.ref
    finally:
        route.close()
