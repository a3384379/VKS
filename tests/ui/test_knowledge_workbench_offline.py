"""Browser and MCP exercise the same saved HTML without accessing an online service."""

import subprocess
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from playwright.sync_api import expect, sync_playwright
from vks_api.document_embeds import document_embeds
from vks_api.knowledge_views import ViewWrite, save_view
from vks_api.models import Analysis, Artifact, Revision
from vks_api.project_tools import ProjectTools
from vks_api.readonly_export import html_library, projection
from vks_connect.chatgpt_plan import PlanSession
from vks_connect.library import LibraryStore
from vks_connect.library_reader import LibraryReader, ReaderHandler, reader_page

from tests.documents.test_reference_core import documents, install, write_doc
from tests.interactive.test_materials import materials  # noqa: F401
from tests.ui.test_frontend_browser import chromium_path


@pytest.fixture
def offline_workbench(materials, tmp_path):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "host.md": (
            "---\nmodule: 开票\n---\n# 申请\n\nofflinekey。 ![[公共规则#保存期]]\n"
            "\n## 归档\n\narchivekey [流程](chain.md)。 [受限来源](hidden.md)\n"
        ),
        "rules.md": "# 公共规则\n\n## 保存期\n\n保存七日。 [下步](appendix.md#附录)\n",
        "appendix.md": "# 附录\n\n保留责任人。\n",
        "other.md": "# 其他资料\n\nofflinekey 其他内容。\n",
        "chain.md": "# 流程\n\n[转交](carrier.md#交接)。\n",
        "carrier.md": "# 交接规程\n\n## 交接\n\n![[历史手册#档案]]\n",
        "history.md": "# 历史手册\n\n## 档案\n\n原版历史摘要。\n",
    })
    install(workspace, {"hidden.md": "# 隐藏资料\n\n受限记录。\n"})
    docs = documents(workspace)
    carrier = docs["交接规程"]
    with service.db() as s:
        hidden = s.get(Revision, docs["隐藏资料"]["entity_revision_id"])
        s.get(Artifact, hidden.artifact_id).sensitivity = "confidential"
        [embed] = document_embeds(
            service, s, owner, s.get(Analysis, aid), None, carrier["entity_revision_id"],
        )["items"]
    origin = manager.checkpoint(owner, pid, aid, "归档原版", str(uuid4()))
    tools = ProjectTools(service)
    tools.save_document(owner, pid, write_doc(workspace, carrier, embed_patches=[{
        "op": "set", "mode": "pinned", "embed_id": embed["embed_id"], "reference_id": embed["reference_id"],
        "target": {
            **{name: embed["target"][name] for name in (
                "document_key", "section_key", "document_revision_id", "section_revision_id",
            )},
            "release_id": origin["id"],
        },
    }]), "pin-archive")
    tools.save_document(owner, pid, write_doc(
        workspace, docs["历史手册"], "# 历史手册\n\n## 档案\n\n现行摘要。\n",
    ), "update-archive")
    view = save_view(service, owner, pid, ViewWrite.model_validate({
        "name": "开票申请资料", "workspace": {"analysis_set_id": aid},
        "definition": {"filter": {"field": "props.module", "op": "eq", "value": "开票"}},
    }), "view-key")
    release = service.save_snapshot(owner, pid, {
        "analysis_set_id": aid, "saved_views": [{"view_id": view["view_id"], "row_version": view["row_version"]}],
    }, str(uuid4()))
    caps = {"allowed_source": False, "allowed_trace": False, "allowed_confidential": False}
    with service.db() as s:
        data, _, _ = projection(service, s, owner, pid, release["id"], caps)
    path = tmp_path / "离线 4.1 成品.html"
    path.write_bytes(html_library(data))
    return path, view


def test_frozen_html_search_filters_and_follows_references_offline(offline_workbench):
    path, _ = offline_workbench
    with sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1100, "height": 800}, offline=True)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(path.as_uri())
            toggle = page.get_by_role("button", name="搜索文档")
            toggle.focus()
            page.keyboard.press("Control+k")
            dialog = page.get_by_role("dialog", name="搜索知识库")
            search = dialog.get_by_label("搜索知识库", exact=True)
            expect(search).to_be_focused()
            for _ in range(12):
                page.keyboard.press("Tab")
                assert dialog.evaluate("el => el.contains(document.activeElement) || document.activeElement === document.body")
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()
            expect(toggle).to_be_focused()
            page.keyboard.press("Enter")
            search.fill("offlinekey")
            expect(dialog.get_by_role("button", name="直接命中 其他资料", exact=False)).to_be_visible()
            dialog.get_by_label("冻结视图").select_option(label="开票申请资料")
            expect(dialog.get_by_role("button", name="直接命中 其他资料", exact=False)).to_have_count(0)
            dialog.get_by_label("本地引用深度").select_option("3")
            appendix = dialog.get_by_role("button", name="引用补充 · 2 跳 附录", exact=False)
            expect(appendix).to_contain_text("筛选范围外")
            path_summary = page.get_by_text("附录的引用路径 · 1 条", exact=True)
            path_details = dialog.locator("details").filter(has=path_summary)
            path_details.locator("summary").press("Enter")
            expect(path_details.get_by_text("申请 → 保存期 · 内容嵌入", exact=True)).to_be_visible()
            expect(path_details.get_by_text("保存期 → 附录 · 显式引用", exact=True)).to_be_visible()
            restriction = dialog.get_by_role("checkbox", name="仅沿筛选范围内的引用")
            restriction.check()
            expect(appendix).to_have_count(0)
            restriction.uncheck()
            expect(appendix).to_be_visible()
            for width in (1440, 736, 390):
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
            appendix.press("Enter")
            expect(page.locator(".document-reader, .reader, main").get_by_text("保留责任人。").last).to_be_visible()
            expect(page.locator("[id^='section-']:focus")).to_have_count(1)
            page.get_by_role("button", name="搜索文档").click()
            search.fill("保留责任人")
            dialog.get_by_label("本地引用深度").select_option("2")
            dialog.get_by_label("引用方向").select_option("incoming")
            source = dialog.get_by_role("button", name="反查引用方 · 2 跳 申请", exact=False)
            expect(source).to_be_visible()
            expect(source).to_contain_text("offlinekey")
            details = dialog.locator("details").filter(has=page.get_by_text("申请的引用路径 · 1 条", exact=True))
            details.locator("summary").press("Enter")
            expect(details.get_by_text("保存期 → 附录 · 显式引用（反查）", exact=True)).to_be_visible()
            expect(details.get_by_text("申请 → 保存期 · 内容嵌入（反查）", exact=True)).to_be_visible()
            source.press("Enter")
            expect(page.locator("[id^='section-']:focus")).to_contain_text("offlinekey")
            page.get_by_role("button", name="搜索文档").click()
            search.fill("转交")
            dialog.get_by_label("本地引用深度").select_option("1")
            dialog.get_by_label("引用方向").select_option("incoming")
            expect(dialog.get_by_role("button", name="反查引用方 · 1 跳 归档", exact=False)).to_be_visible()
            whole = dialog.locator("details").filter(has=page.get_by_text("归档的引用路径 · 1 条", exact=True))
            whole.locator("summary").press("Enter")
            expect(whole.get_by_text("归档 → 流程 · 显式引用（反查整篇）", exact=True)).to_be_visible()
            assert not errors


def test_connector_local_reader_filters_expands_and_shows_exact_evidence(offline_workbench, tmp_path):
    path, _ = offline_workbench
    store = LibraryStore(tmp_path / "standalone.json")
    library = store.select(path)
    reader = LibraryReader(store, library.ref, PlanSession(tmp_path))
    with ThreadingHTTPServer(("127.0.0.1", 0), ReaderHandler) as server:
        server.authority = f"127.0.0.1:{server.server_port}"
        server.route, server.reader, server.page = "/fixture", reader, reader_page()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = "http://" + server.authority
        try:
            with sync_playwright() as playwright:
                with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
                    page = browser.new_page(viewport={"width": 390, "height": 800})
                    external = []
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))

                    def restrict(route):
                        if route.request.url.startswith(origin + "/"):
                            route.continue_()
                        else:
                            external.append(route.request.url)
                            route.abort()

                    page.route("**/*", restrict)
                    page.goto(origin + "/fixture/")
                    query = page.get_by_role("textbox", name="搜索成品库")
                    query.fill("offlinekey")
                    search = page.get_by_role("button", name="搜索", exact=True)
                    search.click()
                    expect(page.get_by_role("button", name="其他资料", exact=True)).to_be_visible()
                    page.get_by_label("属性筛选").select_option(label="业务模块")
                    page.get_by_label("属性值").fill("开票")
                    search.click()
                    expect(page.get_by_role("button", name="其他资料", exact=True)).to_have_count(0)
                    page.get_by_label("属性筛选").select_option("")
                    page.get_by_label("冻结视图").select_option(label="开票申请资料")
                    page.get_by_label("引用深度").select_option("3")
                    search.click()
                    expect(page.get_by_text("附录 · 正向引用 · 2 跳 · 视图外依据")).to_be_visible()
                    expect(page.get_by_role("button", name="其他资料", exact=True)).to_have_count(0)
                    page.get_by_role("button", name="申请", exact=True).click()
                    dialog = page.get_by_role("dialog")
                    dialog.get_by_text("嵌入 · 保存期", exact=True).click()
                    expect(dialog.get_by_text("保存七日。", exact=False)).to_be_visible()
                    page.keyboard.press("Escape")
                    page.get_by_role("button", name="收集本地证据").click()
                    evidence = page.get_by_role("region", name="本地证据")
                    item = evidence.get_by_role("article").filter(has_text="保留责任人。")
                    expect(item).to_be_visible()
                    expect(item.get_by_text("原文位置", exact=False)).to_be_visible()
                    item.get_by_role("button", name="查看原文", exact=False).click()
                    expect(dialog.get_by_text("保留责任人。")).to_be_visible()
                    page.keyboard.press("Escape")
                    page.get_by_label("仅沿视图内的引用").check()
                    search.click()
                    expect(page.get_by_role("status")).to_have_text("找到 1 项")

                    page.get_by_label("冻结视图").select_option("")
                    page.get_by_label("引用方向").select_option("incoming")
                    query.fill("保留责任人")
                    search.click()
                    expect(page.get_by_text("公共规则 · 反向引用 · 1 跳", exact=True)).to_be_visible()
                    expect(page.get_by_text("附录 · 直接命中", exact=True)).to_be_visible()
                    page.get_by_role("button", name="附录", exact=True).press("Enter")
                    dialog.get_by_role("button", name="被引用").press("Enter")
                    dialog.get_by_role("button", name="保存期").press("Enter")
                    expect(dialog.get_by_role("heading", name="保存期", level=2).first).to_be_focused()
                    dialog.get_by_role("button", name="返回上一处").press("Enter")
                    expect(dialog.get_by_role("heading", name="附录", level=2).first).to_be_focused()
                    page.keyboard.press("Escape")
                    page.get_by_role("button", name="收集本地证据").click()
                    expect(evidence.get_by_text("反向引用", exact=False).first).to_be_visible()
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    assert not external and not errors
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.asyncio
async def test_frozen_html_workbench_through_official_offline_sdk(offline_workbench, tmp_path):
    path, view = offline_workbench
    root = Path(__file__).resolve().parents[2]
    env = {"PYTHONPATH": str(root / "packages/vks-connect/src") + ":" + str(root)}
    options = ["-m", "vks_connect", "--config-dir", str(tmp_path / "profile")]
    from os import environ

    subprocess.run(
        [sys.executable, *options, "library", "use", str(path)], env={**environ, **env},
        cwd=root, check=True, capture_output=True, timeout=20,
    )
    spec = StdioServerParameters(command=sys.executable, args=[*options, "mcp", "--codex-library"], env=env, cwd=str(root))
    async with stdio_client(spec) as (receive, send), ClientSession(receive, send) as sdk:
        await sdk.initialize()
        names = {tool.name for tool in (await sdk.list_tools()).tools}
        assert {"get_vks_library_schema", "list_vks_library_views", "collect_vks_library_evidence"} <= names
        assert names.isdisjoint({"apply_knowledge_changes", "run_knowledge_maintenance"})

        async def call(name, args):
            result = await sdk.call_tool(name, args)
            assert not result.isError, result.structuredContent
            return result.structuredContent["data"]

        context = await call("get_vks_library_context", {})
        base = {"library_ref": context["library_ref"]}
        assert (await call("list_vks_library_views", base))["items"][0]["name"] == "开票申请资料"
        view_args = {"view_id": view["view_id"], "view_row_version": view["row_version"]}
        rows = await call("search_vks_library", {**base, **view_args, "query": "offlinekey", "reference_depth": 3})
        direct, embed, appendix = rows
        assert direct["title"] == "申请"
        assert embed["reference_path"] == {
            "seed_section_revision_id": direct["section_id"],
            "reference_id": embed["traversal"]["steps"][0]["reference_id"],
            "target_kind": "section",
            "target_document_revision_id": embed["document_revision_id"],
            "target_section_revision_id": embed["section_id"],
            "depth": 1,
        }
        assert appendix["title"] == "附录" and appendix["traversal"]["depth"] == 2
        assert "reference_path" not in appendix
        assert [step["edge_kind"] for step in appendix["traversal"]["steps"]] == ["embed", "explicit_reference"]

        archive = await call("search_vks_library", {**base, **view_args, "query": "archivekey", "reference_depth": 3})
        assert [row["title"] for row in archive] == ["归档", "流程", "交接", "档案"], [
            (row["title"], row.get("traversal", {}).get("depth")) for row in archive
        ]
        _, flow, handoff, history = archive
        assert flow["target_kind"] == "document" and flow["section_id"] is None
        assert flow["reference_path"]["target_section_revision_id"] is None
        assert handoff["title"] == "交接" and handoff["traversal"]["depth"] == 2
        assert history["title"] == "档案" and history["traversal"]["depth"] == 3
        assert history["target_scope"]["release_id"] != context["snapshot_id"]
        assert history["target_scope"] == history["traversal"]["steps"][-1]["source_scope"]
        assert "原版历史摘要" in history["excerpt"]
        assert [step["edge_kind"] for step in history["traversal"]["steps"]] == [
            "explicit_reference", "explicit_reference", "embed",
        ]
        pack = await call("collect_vks_library_evidence", {
            **base, "operation": "collect", "question": "offlinekey", "view_id": view["view_id"],
            "view_row_version": view["row_version"], "reference_depth": 3,
        })
        assert pack["scope_limited"] == "exported_current_file"
        assert [item["traversal"]["depth"] for item in pack["items"] if item["traversal"]] == [1, 2]
        assert [step["edge_kind"] for step in pack["items"][-1]["traversal"]["steps"]] == ["embed", "explicit_reference"]
        assert "保留责任人。" in pack["items"][-1]["quote"]
        restricted = await call("collect_vks_library_evidence", {
            **base, "operation": "collect", "question": "offlinekey", "view_id": view["view_id"],
            "view_row_version": view["row_version"], "reference_depth": 3, "dependency_scope": "within_view",
        })
        assert [item["retrieval_origin"] for item in restricted["items"]] == ["direct"]
