"""An exported, single-file Studio graph works without an application server."""

import base64
import gzip
import json
import re
from copy import deepcopy
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api import readonly_export
from vks_api.models import uid
from vks_connect.library import read_library
from vks_connect.local_embeddings import DIMENSIONS

from tests.interactive import test_business_graphs as graph_fixtures
from tests.ui.test_frontend_browser import chromium_path

impact_sidecar = graph_fixtures.impact_sidecar
materials = graph_fixtures.materials
pilot = graph_fixtures.pilot


@pytest.mark.parametrize(("document_mode", "linked", "width", "engine"), [
    ("project", True, 1280, "chromium"),
    ("original", False, 390, "chromium"),
    ("original", False, 390, "webkit"),
])
def test_exported_graph_opens_flow_impact_data_and_exact_evidence(
    pilot, impact_sidecar, document_mode, linked, width, engine, tmp_path, monkeypatch,
):
    monkeypatch.delenv("VKS_BUSINESS_GRAPH_DIR", raising=False)
    source, target, target_path, sidecar, sidecar_path = impact_sidecar
    from vks_api.business_graph_contracts import BusinessGraphInput
    from vks_api.business_graphs import graph_source_sha256

    start = next(step for step in source["steps"] if step["key"] == "start")
    start["action"] += "。**完整说明**"
    start["knowledge"] = [{
        "kind": "purpose", "evidence_key": start["evidence_keys"][0], "text": "flowchart LR\n A[查询] --> B[确认]",
    }, {
        "kind": "rule", "evidence_key": start["evidence_keys"][0],
        "text": '| 栏目 | 用途 |\n|---|---|\n| <a id="field-test"></a>金额 | **核对** |',
    }, {"kind": "input", "evidence_key": start["evidence_keys"][0], "text": "| 单行 | `单号` |"}]
    source["effects"].extend([
        {**source["effects"][0], "key": "read-effect", "operation": "read", "field": "读状态"},
        {**source["effects"][0], "key": "pending-effect", "field": "待测字段",
         "before": "原文未说明此前状态", "after": "原文未说明具体状态值"},
    ])
    graph_fixtures.private_json(pilot["path"], source)
    sidecar["source_graph_sha256"] = graph_source_sha256(BusinessGraphInput.model_validate(source))
    graph_fixtures.private_json(sidecar_path, sidecar)
    project = source["project_id"]
    fixed_release = pilot["other_release"]["id"] if linked else source["release_id"]
    target["title"] = "Downstream report graph"
    graph_fixtures.private_json(target_path, target)
    graph_fixtures.private_json(pilot["path"].parent / "projects" / f"{project}.json", {
        "schema_version": 1,
        "project_id": project,
        "menus": [
            {"graph_key": graph["graph_key"], "menu": graph["menu"], "source_release_id": graph["release_id"]}
            for graph in (source, target)
        ],
    })

    class LocalIndexModel:
        def passage_chunks(self, title, content):
            return [[1]]

        def run(self, rows):
            return np.ones((len(rows), DIMENSIONS), dtype=np.float32)

    monkeypatch.setattr(readonly_export, "encoder", lambda _: LocalIndexModel())
    service = pilot["service"]
    actor = pilot["owner"]
    job = service.export(actor, project, {
        "release_id": fixed_release,
        "format": "readonly_html",
        "include_source": True,
        "local_vectors": True,
        "document_mode": document_mode,
        "include_linked_graphs": linked,
    }, uid())
    service.process_job(job["id"])
    result = service.get_job(actor, job["id"])
    assert result["state"] == "succeeded", result
    raw, _ = service.download_export(actor, project, job["id"])
    file = tmp_path / "export.html"
    file.write_bytes(raw)
    library, _ = read_library(file)
    assert library.snapshot_id == fixed_release
    assert source["evidence"][0]["section_revision_id"] in library.sections

    with sync_playwright() as playwright:
        if engine == "webkit" and not Path(playwright.webkit.executable_path).is_file():
            pytest.skip("Optional Playwright WebKit browser is not installed")
        browser = getattr(playwright, engine).launch(
            executable_path=chromium_path(playwright) if engine == "chromium" else None,
            headless=True,
        )
        page = browser.new_page(viewport={"width": width, "height": 890}, offline=True)
        online_requests = []
        browser_errors = []
        page.on("request", lambda request: online_requests.append(request.url)
                if request.url.startswith(("https:", "http:")) else None)
        page.on("pageerror", lambda error: browser_errors.append(str(error)))
        try:
            page.goto(file.as_uri())
            page.get_by_role("navigation", name="知识库视图").get_by_role("button", name="关联图谱", exact=True).click()
            graph = page.get_by_role("region", name="关联图谱", exact=True)
            sidebar = graph.get_by_role("complementary", name="图谱模块")
            expect(sidebar.get_by_role("button", name="收起图谱模块")).to_be_visible()
            expect(sidebar.locator(".offline-graph-menu-group")).to_have_count(0)
            sidebar.get_by_role("button", name=source["menu"]["label"], exact=True).click()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="scene normal", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="step start", exact=False).first).to_be_visible()
            graph.get_by_role("button", name="详情", exact=True).click()
            node_preview = page.get_by_role("dialog", name="节点详情 · step start")
            expect(node_preview).to_contain_text("action start")
            expect(node_preview.locator("strong").first).to_have_text("完整说明")
            expect(node_preview.get_by_role("table")).to_have_count(0)
            node_preview.locator(".graph-reading > details > summary").first.click()
            for summary in node_preview.locator(".reading-archive summary").all():
                summary.click()
            expect(node_preview.locator("th")).to_have_text(["栏目", "用途"])
            expect(node_preview.get_by_role("img", name="Mermaid 图表")).to_be_visible(timeout=15000)
            expect(node_preview.locator("td")).to_have_text(["金额", "核对", "单行", "单号"])
            expect(node_preview.locator("td strong")).to_have_text("核对")
            expect(node_preview.locator("td code")).to_have_text("单号")
            expect(node_preview.locator("td strong")).to_have_css("color", "rgb(0, 105, 88)")
            expect(node_preview.locator("td code")).to_have_css("color", "rgb(136, 53, 92)")
            expect(node_preview).not_to_contain_text("field-test")
            ink = node_preview.locator(".rich-markdown").first.evaluate("el => getComputedStyle(el).color")
            node_preview.get_by_role("button", name="关联资料", exact=True).click()
            expect(node_preview.get_by_role("region", name="关联文档")).to_be_visible()
            node_preview.get_by_role("button", name="分支与影响").click()
            expect(node_preview.get_by_role("button", name="step secret_step")).to_be_visible()
            page.keyboard.press("Escape")
            expect(node_preview).to_have_count(0)
            page.get_by_role("button", name="scene private_scenario", exact=True).click()
            expect(page.get_by_role("button", name="step wait", exact=False).first).to_be_visible()
            page.get_by_role("button", name="scene normal", exact=True).click()
            page.get_by_role("button", name="影响范围", exact=True).click()
            controls = graph.locator(".offline-graph-panel-actions button:visible")
            assert controls.count() >= 3
            assert controls.evaluate_all("buttons => buttons.every(b => b.offsetHeight === 34 && getComputedStyle(b).fontSize === '13px')")
            influence = graph.get_by_role("region", name="影响范围")
            influence.get_by_role("button", name=re.compile("Projected metric")).click()
            details = graph.get_by_role("complementary", name="选中项详情")
            for title, region in [("图谱模块", sidebar), ("节点详情", details)]:
                graph.get_by_role("button", name="收起" + title, exact=True).click()
                expect(region).not_to_be_visible()
                graph.get_by_role("button", name="展开" + title, exact=True).click()
                expect(region).to_be_visible()
            expect(details.get_by_text("Per account period", exact=True)).to_be_visible()
            details.get_by_role("button", name="查看下游图谱", exact=True).click()
            expect(graph.get_by_role("heading", name="Downstream report graph", exact=True)).to_be_visible()
            page.go_back()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            page.get_by_role("button", name="查看全部数据变化", exact=True).click()
            changes = graph.get_by_role("region", name="数据变化", exact=True)
            table = changes.get_by_role("region", name="数据变化表", exact=True)
            expect(table.get_by_role("columnheader", name="核对依据", exact=True)).to_be_visible()
            row = table.get_by_role("row").filter(has_text="变化后 · known")
            row.get_by_role("button", name="Example amount", exact=True).click()
            expect(details.get_by_text("unknown", exact=True)).to_be_visible()
            expect(changes.get_by_role("region", name="读取资料表", exact=True)).not_to_be_visible()
            changes.get_by_text("读取资料（1）", exact=True).click()
            expect(changes.get_by_role("region", name="读取资料表", exact=True)).to_contain_text("读状态")
            page.keyboard.press("Escape")
            changes.get_by_text("待核对的数据变化（1）", exact=True).click()
            pending = changes.get_by_role("region", name="待核对的数据变化表", exact=True)
            expect(pending).to_contain_text("具体结果待补")
            expect(pending).not_to_contain_text("原文未说明此前状态")
            page.keyboard.press("Escape")
            table_link = row.get_by_role("button", name=re.compile("Public sample")).first
            table_link.click()
            preview_from_table = page.get_by_role("dialog", name="关联文档预览", exact=True)
            expect(preview_from_table.get_by_text("The example.", exact=True)).to_be_visible()
            page.keyboard.press("Escape")
            expect(table_link).to_be_focused()
            assert "panel=data" in page.url
            page.reload()
            expect(changes.get_by_role("region", name="数据变化表", exact=True)).to_be_visible()
            expect(details.get_by_text("unknown", exact=True)).to_be_visible()
            page.get_by_role("button", name="返回业务流程", exact=True).click()
            graph.get_by_role("button", name=re.compile(r"^step start")).first.click()
            if width <= 650:
                graph.get_by_role("button", name="切换为画布", exact=True).click()
            fullscreen = page.get_by_role("dialog", name=re.compile("图谱全屏"))
            maximize = graph.get_by_role("button", name="全屏查看", exact=True)
            maximize.click()
            expect(fullscreen.get_by_role("button", name="退出全屏", exact=True)).to_be_visible()
            assert fullscreen.evaluate("frame => frame.clientWidth === innerWidth && frame.clientHeight === innerHeight")
            expect(fullscreen.get_by_role("button", name=re.compile(r"^step start")).first).to_have_attribute("aria-pressed", "true")
            floating = fullscreen.get_by_role("region", name="节点详情浮窗", exact=True)
            expect(floating).not_to_be_visible()
            launcher = fullscreen.get_by_role("button", name="打开节点详情", exact=True)
            expect(launcher).to_have_attribute("aria-expanded", "false")
            launcher.click()
            expect(floating.get_by_role("complementary", name="选中项详情")).to_be_visible()
            original = floating.bounding_box()
            assert original and original["x"] + original["width"] >= width - 20
            grip = floating.get_by_role("button", name=re.compile("移动节点详情"))
            grip.press("ArrowLeft")
            moved = floating.bounding_box()
            assert moved and moved["x"] < original["x"]
            resize = floating.get_by_role("button", name=re.compile("调整节点详情大小.*右下"))
            resize.press("ArrowDown")
            larger = floating.bounding_box()
            assert larger and larger["height"] > original["height"]
            fullscreen_evidence = floating.get_by_role("button", name=re.compile("Public sample")).first
            fullscreen_evidence.click()
            expect(page.get_by_role("dialog", name="关联文档预览", exact=True)).to_be_visible()
            page.keyboard.press("Escape")
            expect(fullscreen_evidence).to_be_focused()
            page.keyboard.press("Escape")
            expect(fullscreen).to_have_count(0)
            expect(maximize).to_be_focused()
            if width <= 650:
                graph.get_by_role("button", name="切换为列表", exact=True).click()
            if width > 650:
                graph.get_by_role("button", name="定位选中项", exact=True).click()
                viewport = graph.locator(".react-flow__viewport")
                page.wait_for_function(
                    "new DOMMatrixReadOnly(getComputedStyle(document.querySelector('.react-flow__viewport')).transform).a >= 1",
                )
                transform = viewport.evaluate("node => node.style.transform")
            graph_location = page.url
            evidence = details.get_by_role("button", name=re.compile("Public sample")).first
            evidence.click()
            document_preview = page.get_by_role("dialog", name="关联文档预览", exact=True)
            expect(document_preview.get_by_text("The example.", exact=True)).to_be_visible()
            expect(document_preview.locator(".rich-markdown")).to_have_css("color", ink)
            assert page.url == graph_location
            page.keyboard.press("Escape")
            expect(document_preview).to_have_count(0)
            expect(evidence).to_be_focused()

            evidence.click()
            document_preview.get_by_role("button", name="打开文档原文", exact=True).click()
            section_id = source["evidence"][0]["section_revision_id"]
            assert parse_qs(urlsplit(page.url).fragment)["section"] == [section_id]
            expect(page.get_by_text("The example.", exact=True).first).to_be_visible()
            page.get_by_role("button", name="返回关联图谱", exact=True).click()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            assert page.url == graph_location
            page.go_forward()
            expect(page.get_by_text("The example.", exact=True).first).to_be_visible()
            assert parse_qs(urlsplit(page.url).fragment)["section"] == [section_id]
            page.go_back()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            expect(details.get_by_role("heading", name="step start", exact=True)).to_be_visible()
            if width > 650:
                assert viewport.evaluate("node => node.style.transform") == transform

            prototype = details.get_by_role("button", name=source["menu"]["label"], exact=True)
            prototype.click()
            prototype_preview = page.get_by_role("dialog", name="关联原型预览", exact=True)
            expect(prototype_preview).to_be_visible()
            expect(prototype_preview.locator("iframe")).to_have_class("reader-graph-preview-frame is-ready")
            frame = prototype_preview.locator("iframe")
            assert frame.evaluate("node => node.inert && node.tabIndex === -1 && getComputedStyle(node).pointerEvents === 'none'")
            expect(frame.content_frame.get_by_text("Menu screen preview", exact=True)).to_be_visible()
            assert page.url == graph_location
            page.go_back()
            expect(prototype_preview).to_have_count(0)
            expect(prototype).to_be_focused()

            prototype.click()
            prototype_preview.get_by_role("button", name="打开原型", exact=True).click()
            assert "graphPrototype" in parse_qs(urlsplit(page.url).fragment)
            expect(page.locator("iframe.prototype-frame")).to_be_visible()
            page.go_back()
            expect(details.get_by_role("heading", name="step start", exact=True)).to_be_visible()
            assert page.url == graph_location
            if width > 650:
                assert viewport.evaluate("node => node.style.transform") == transform
            graph.get_by_role("button", name="打开模块原型", exact=True).click()
            expect(page.locator("iframe.prototype-frame")).to_be_visible()
            entry = page.get_by_role("button", name="预览图谱", exact=True)
            expect(entry).to_be_visible()
            prototype_url = page.url
            frame = page.locator("iframe.prototype-frame").element_handle()
            entry.click()
            quick = page.get_by_role("dialog", name="关联图谱预览")
            expect(quick.locator(".react-flow__node").first).to_be_visible()
            quick.get_by_role("button", name="打开节点详情").click()
            expect(quick.get_by_role("heading", name="step start", exact=True)).to_be_visible()
            quick.get_by_role("button", name="关闭预览").click()
            expect(quick).to_have_count(0)
            assert page.url == prototype_url and frame.evaluate("node => node.isConnected")
            page.go_back()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            assert not online_requests
            assert not browser_errors

            payload = re.search(rb'id="vks-payload"[^>]*>\s*([A-Za-z0-9+/=]+)\s*</script>', raw)
            assert payload is not None
            library_data = json.loads(gzip.decompress(base64.b64decode(payload.group(1))))
            example = next(item for item in library_data["business_graphs"] if item["graph_key"] == "example")
            group_a = {"key": "prepaid", "label": "预存管理", "order": 1}
            group_b = {"key": "payment", "label": "收费管理", "order": 2}
            ledger, later, legacy = (deepcopy(example) for _ in range(3))
            example.update(menu_group=group_b, menu_order=0)
            example["scenarios"][0]["label"] = "核对流水"
            ledger.update(graph_key="prepaid-ledger", menu_group=group_a, menu_order=0, title="预存台账图谱")
            ledger["menu"]["label"] = "预存台账"
            ledger["scenarios"][0]["label"] = "页面办理流程"
            ledger["scenarios"][1]["label"] = "预存台账导出与行数核对"
            ledger["release_no"] = "graph-source-12345678-1234-1234-1234-123456789abc"
            later.update(graph_key="prepaid-history", menu_group=group_a, menu_order=1)
            later["menu"]["label"] = "预存流水"
            legacy.update(graph_key="legacy-example")
            legacy["menu"]["label"] = "旧目录模块"
            library_data["business_graphs"] = [example, later, legacy, ledger]
            encoded = base64.b64encode(gzip.compress(json.dumps(library_data).encode()))
            grouped_file = tmp_path / "grouped-export.html"
            grouped_file.write_bytes(raw[:payload.start(1)] + encoded + raw[payload.end(1):])

            page.goto(grouped_file.as_uri())
            page.get_by_role("navigation", name="知识库视图").get_by_role("button", name="关联图谱", exact=True).click()
            expect(graph.get_by_role("heading", name="预存台账图谱", exact=True)).to_be_visible()
            assert sidebar.locator(".offline-graph-menu-group-toggle span").all_text_contents() == ["预存管理", "收费管理"]
            short = graph.get_by_role("button", name="页面办理流程", exact=True).bounding_box()
            long = graph.get_by_role("button", name="预存台账导出与行数核对", exact=True).bounding_box()
            assert short["height"] == long["height"] == 38
            assert short["width"] < long["width"]
            module = sidebar.get_by_role("button", name="预存台账", exact=True)
            expect(module).to_have_text("预存台账")
            assert module.evaluate("el => el.parentElement.parentElement.scrollWidth <= el.parentElement.parentElement.clientWidth")
            expect(graph.locator(".offline-graph-version")).to_have_text("知识版本 12345678")
            first_group = sidebar.get_by_role("button", name="预存管理", exact=True)
            second_group = sidebar.get_by_role("button", name="收费管理", exact=True)
            expect(first_group).to_have_attribute("aria-expanded", "true")
            expect(second_group).to_have_attribute("aria-expanded", "false")
            assert first_group.locator(".offline-graph-menu-group-count").text_content() == "2"
            assert sidebar.get_by_role("list", name="预存管理", exact=True).get_by_role("button").all_text_contents()[0].startswith("预存台账")
            expect(sidebar.get_by_role("button", name="旧目录模块", exact=True)).to_be_visible()
            first_group.press("Enter")
            expect(first_group).to_have_attribute("aria-expanded", "false")
            expect(sidebar.get_by_role("button", name="预存台账", exact=True)).to_have_count(0)
            search = sidebar.get_by_role("searchbox", name="搜索菜单、模块或场景")
            search.fill("预存管理")
            expect(first_group).to_have_attribute("aria-expanded", "true")
            expect(sidebar.get_by_role("button", name="预存流水", exact=True)).to_be_visible()
            search.fill("")
            expect(first_group).to_have_attribute("aria-expanded", "false")
            search.fill("核对流水")
            expect(second_group).to_have_attribute("aria-expanded", "true")
            sidebar.get_by_role("button", name=example["menu"]["label"], exact=True).click()
            expect(graph.get_by_role("heading", name="Example graph", exact=True)).to_be_visible()
            page.go_back()
            search.fill("")
            expect(first_group).to_have_attribute("aria-expanded", "true")
            expect(sidebar.get_by_role("button", name="预存台账", exact=True)).to_have_attribute("aria-current", "page")
            assert not online_requests
            assert not browser_errors

            if linked:
                # Keep the real exported reader and graph while varying its frozen
                # content. Displaying a remote Markdown image is not a preview action.
                library_data = json.loads(gzip.decompress(base64.b64decode(payload.group(1))))
                document = next(
                    item for item in library_data["documents"]
                    if item["id"] == source["evidence"][0]["document_revision_id"]
                )
                section = next(item for item in document["sections"] if item["id"] == section_id)
                external_image = "\n\n![Remote test image](https://example.invalid/graph-preview.png)\n"
                section["content"] += external_image
                document["markdown"] = (document.get("markdown") or "# Public sample\n\nThe example.") + external_image
                encoded = base64.b64encode(gzip.compress(json.dumps(library_data).encode()))
                remote_file = tmp_path / "remote-image-export.html"
                remote_file.write_bytes(raw[:payload.start(1)] + encoded + raw[payload.end(1):])
                page.goto(remote_file.as_uri() + "#" + urlsplit(graph_location).fragment)
                details.get_by_role("region", name="关联文档", exact=True).get_by_role(
                    "button", name=re.compile("Public sample")
                ).click()
                expect(document_preview.get_by_text("Remote test image（图片未包含在当前资料中）")).to_be_visible()
                expect(document_preview.locator("img")).to_have_count(0)
                assert not online_requests

                library_data = json.loads(gzip.decompress(base64.b64decode(payload.group(1))))
                graph_data = next(item for item in library_data["business_graphs"] if item["graph_key"] == "example")
                scene = next(item for item in graph_data["scenarios"] if item["key"] == "normal")
                module = next(item for item in scene["modules"] if item["key"] == "entry_module")
                first_prototype = library_data["prototypes"][0]["id"]
                locator = next(item for item in module["prototype_refs"] if item["package_id"] != first_prototype)
                locator.update(
                    label="Exact nested target", route="/exact.html", frame_path=["review"],
                    selector="#probe-control", target_label="Nested exact control",
                )
                prototype_data = next(item for item in library_data["prototypes"] if item["id"] == locator["package_id"])
                prototype_data["html"] = """
<title>Prototype route startup</title><iframe id="review"></iframe>
<script>
let navigation = 0;
localStorage.setItem("shared", "ready");
window.__prototypePack = {
  async show(route) {
    const pending = ++navigation;
    await new Promise(resolve => setTimeout(resolve, 150));
    if (pending !== navigation) return;
    const boot = "<script>window.__prototypePackPage={path:" + JSON.stringify(route) + "};" +
      "if(localStorage.getItem('shared')!=='ready') throw Error('missing preview storage');<" + "/script>";
    document.getElementById("review").srcdoc = boot +
      '<img src="https://example.invalid/unavailable.png">' +
      (route === "exact.html"
        ? '<button id="probe-control">Nested exact control</button>'
        : '<button id="probe-control">Wrong default control</button>');
  },
};
setTimeout(() => window.__prototypePack.show("default.html"), 70);
</script>
"""
                encoded = base64.b64encode(gzip.compress(json.dumps(library_data).encode()))
                race_file = tmp_path / "prototype-route-race.html"
                race_file.write_bytes(raw[:payload.start(1)] + encoded + raw[payload.end(1):])
                csp_blocked = []
                page.on("requestfailed", lambda request: csp_blocked.append(request.url) if request.failure == "csp" else None)
                page.goto(race_file.as_uri() + "#" + urlsplit(graph_location).fragment)
                details.get_by_role("region", name="关联原型", exact=True).get_by_role(
                    "button", name="Exact nested target", exact=True
                ).click()
                frame = prototype_preview.locator("iframe")
                expect(frame).to_have_class("reader-graph-preview-frame is-ready")
                expect(frame.content_frame.frame_locator("#review").get_by_role(
                    "button", name="Nested exact control", exact=True,
                )).to_have_css("outline-width", "3px")
                # Chromium reports a request event even if the local CSP
                # rejected it before the network. No other requests are allowed.
                assert csp_blocked and sorted(online_requests) == sorted(csp_blocked)
                assert set(csp_blocked) == {"https://example.invalid/unavailable.png"}
                assert not browser_errors
        finally:
            browser.close()
