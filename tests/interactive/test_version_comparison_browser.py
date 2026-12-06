"""Check classified comparisons against the real Studio and version API."""

import re
from io import BytesIO
from urllib.parse import parse_qs, urlencode
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright
from vks_api.materials import MaterialService
from vks_api.versioning import comparison_jobs
from vks_api.versioning.service import VersionService

from tests.interactive import test_business_graphs, test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory


def _with_route(url, **changes):
    base, hash_route = url.split("#", 1)
    route = {key: values[0] for key, values in parse_qs(hash_route).items()}
    return base + "#" + urlencode({**route, **changes})


def _site(text):
    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("index.html", f"<title>对比原型</title><h1>{text}</h1>")
        archive.writestr("style.css", "h1 { margin: 1rem; }")
    return raw.getvalue()


def test_comparison_filters_complete_domain_counts_and_keeps_each_side(pilot, tmp_path, monkeypatch):
    service, owner, web = pilot["service"], pilot["owner"], pilot["web"]
    pid, aid = pilot["raw"]["project_id"], pilot["aid"]
    manager = MaterialService(service)
    versions = VersionService(service)

    # Start with two supported material types and add a real frozen graph to
    # only the second version.
    pilot["path"].unlink()
    service.catalogue_writes = True
    document = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        "# 比较文档\n\n保留的段落。\n\n## 可核对章节\n\n旧规则。", filename="workflow-compare.md",
    )
    prototype = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", _site("旧原型工作区"),
        name="对比原型", filename="workflow-compare.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [document, prototype])
    named = versions.save_named(
        owner, pid, {"name": "旧版归档"}, versions.context(owner, pid)["workspace_generation"], "compare-old",
    )
    active = next(row for row in test_materials.selected(service, owner, pid, aid)["documents"]
                  if row["name"] == "比较文档")
    versions.save_document(
        owner, pid, active["id"], {
            "analysis_set_id": aid, "base_revision_id": active["revision_id"],
            "markdown": "# 比较文档\n\n保留的段落。\n\n## 可核对章节\n\n新规则。",
        },
        "1", versions.context(owner, pid)["workspace_generation"], "compare-edit",
    )
    updated = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", _site("新原型工作区"),
        package_id=prototype["package_id"], name="对比原型", filename="workflow-compare.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [updated])
    test_business_graphs.private_json(pilot["path"], pilot["raw"])
    newer = versions.save_named(
        owner, pid, {"name": "新版归档"}, versions.context(owner, pid)["workspace_generation"], "compare-new",
    )

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=versions&version_tab=compare"
                      f"&from_release={named['release_id']}&to_release={newer['release_id']}")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            body = page.get_by_role("region", name="差异详情")
            expect(page.get_by_role("table", name="变化对象", exact=True)).to_be_visible(timeout=12000)
            page.get_by_text("分类统计", exact=True).click()
            filters = page.get_by_role("group", name="比较对象类型")
            documents = filters.get_by_role("button", name="文档 1", exact=True)
            prototypes = filters.get_by_role("button", name="原型 1", exact=True)
            graphs = filters.get_by_role("button", name="业务图谱 1", exact=True)
            expect(documents).to_be_visible(timeout=12000)
            expect(prototypes).to_be_visible()
            expect(graphs).to_be_visible()

            documents.click()
            expect(documents).to_have_attribute("aria-pressed", "true")
            expect(body.locator("code[data-change='removed']", has_text="旧规则。")).to_be_visible()
            expect(body.locator("code[data-change='added']", has_text="新规则。")).to_be_visible()
            body.get_by_role("combobox", name="比较章节", exact=True).select_option(label="可核对章节", timeout=6000)
            body.get_by_role("button", name="统一差异", exact=True).click()
            expect(body.locator(".version-diff")).to_have_attribute("data-layout", "unified")
            body.get_by_role("button", name="原文预览", exact=True).click()
            expect(body.get_by_text("旧规则。", exact=True)).to_be_visible()
            expect(body.get_by_text("新规则。", exact=True)).to_be_visible()

            prototypes.click()
            expect(body.get_by_text("index.html", exact=True)).to_be_visible()
            expect(body.get_by_role("link", name="下载基准文件").first).to_have_attribute(
                "href", re.compile("release_id=" + named["release_id"]),
            )
            expect(body.get_by_role("link", name="下载比较文件").first).to_have_attribute(
                "href", re.compile("release_id=" + newer["release_id"]),
            )
            body.get_by_role("button", name="原型预览", exact=True).click()
            expect(body.get_by_role("heading", name="旧版归档", exact=True)).to_be_visible()
            expect(body.get_by_role("heading", name="新版归档", exact=True)).to_be_visible()

            graphs.click()
            expect(body.get_by_text("节点变化 · 5 项", exact=True)).to_be_visible()
            expect(documents).to_be_visible()
            expect(prototypes).to_be_visible()

            index = page.get_by_role("region", name="变化对象", exact=True)
            assert abs(index.bounding_box()["y"] - body.bounding_box()["y"]) <= 1
            page.set_viewport_size({"width": 390, "height": 844})
            page.get_by_role("combobox", name="筛选变化对象类型", exact=True).select_option("documents")
            expect(body.get_by_role("heading", name="比较文档", exact=True)).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
            selected = index.get_by_role("button", name="比较文档 文档", exact=True)
            assert selected.locator("small").bounding_box()["y"] > selected.locator("strong").bounding_box()["y"]

            page.goto(_with_route(page.url, history_domain="graphs", history_object=pilot["scope"]["release_id"] + "_example"))
            expect(body.get_by_text("节点变化 · 5 项", exact=True)).to_be_visible()
            page.goto(_with_route(page.url, history_object=pilot["other_release"]["id"] + "_example"))
            expect(body.get_by_text(re.compile("^未在本页找到指定对象的变化"))).to_be_visible()
            expect(body.get_by_text("节点变化 · 5 项", exact=True)).to_have_count(0)


def test_recent_changes_opens_exact_object_on_later_page(materials, tmp_path, monkeypatch):
    monkeypatch.setattr(comparison_jobs, "FOREGROUND_SECONDS", float("inf"))
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    original = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# 保持不变\n\n基准正文。", filename="unchanged.md",
    )
    test_materials.activate(service, owner, manager, pid, aid, [original])
    unchanged = test_materials.selected(service, owner, pid, aid)["documents"][0]["id"]
    versions = VersionService(service)
    saved = versions.save_named(
        owner, pid, {"name": "分页基准"}, versions.context(owner, pid)["workspace_generation"], "many-older",
    )
    long_heading = "用于窄屏测试的长章节名称" * 8
    added = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        zip_docs([
            (f"record-{index:02d}.md", f"# 新增资料 {index:02d}\n\n## {long_heading}\n\n第 {index:02d} 篇的新正文。")
            for index in range(57)
        ]),
        filename="many-records.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [added])
    current = versions.context(owner, pid)["commit_id"]
    complete = versions.compare(owner, pid, saved["commit_id"], current, limit=500, statistics=True)
    absolute_index, target = next(
        (index, item) for index, item in enumerate(complete["items"])
        if index >= 50 and item["domain"] == "documents"
    )
    summary_page, detail_offset = absolute_index // 10, absolute_index // 50 * 50

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page()
            page.goto(url + f"/#project={pid}&analysis={aid}&view=versions&version_tab=changes")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            overview = page.get_by_role("region", name="变化概览")
            for index in range(summary_page):
                overview.get_by_role("button", name="下一批", exact=True).click(timeout=12000)
                expect(overview.get_by_text(re.compile(f"^{(index + 1) * 10 + 1}–"))).to_be_visible()
            row = overview.get_by_role("row", name=re.compile("^" + re.escape(target["title"]) + " 文档 "))
            original_url = page.url
            row.get_by_role("cell", name="新增", exact=True).click()
            assert page.url == original_url
            expect(page.get_by_role("dialog")).to_have_count(0)
            opener = row.get_by_role("button", name="查看差异 · " + target["title"], exact=True)
            opener.click()
            dialog = page.get_by_role("dialog", name=target["title"], exact=True)
            expect(dialog.get_by_role("button", name="原文预览", exact=True)).to_be_visible()
            assert dialog.bounding_box()["width"] >= 1200
            assert dialog.bounding_box()["height"] >= 480
            assert page.url == original_url
            page.set_viewport_size({"width": 390, "height": 844})
            expect(dialog.get_by_role("combobox", name="比较章节", exact=True)).to_be_visible()
            assert dialog.evaluate("dialog => dialog.scrollWidth <= dialog.clientWidth + 1")
            page.set_viewport_size({"width": 1280, "height": 720})
            dialog.get_by_role("button", name="关闭预览", exact=True).click()
            expect(opener).to_be_focused()
            opener.click()
            dialog.get_by_role("button", name="打开完整对比", exact=True).click()

            query = parse_qs(page.url.split("#", 1)[1])
            assert query["compare_offset"] == [str(detail_offset)]
            assert query["history_object"] == [target["stable_id"]]
            assert "history_domain" not in query
            body = page.get_by_role("region", name="差异详情")
            expect(body.get_by_role("heading", name=target["title"], exact=True)).to_be_visible()
            page.reload()
            expect(body.get_by_role("heading", name=target["title"], exact=True)).to_be_visible()

            page.goto(_with_route(page.url, history_object=unchanged))
            expect(body.get_by_text(re.compile("^未在本页找到指定对象的变化"))).to_be_visible()
            expect(body.get_by_role("heading")).to_have_count(0)
            objects = page.get_by_role("table", name="变化对象", exact=True)
            objects.get_by_role("button", name=target["title"] + " 文档", exact=True).click()
            expect(body.get_by_role("heading", name=target["title"], exact=True)).to_be_visible()
            assert parse_qs(page.url.split("#", 1)[1])["history_object"] == [target["stable_id"]]
            page.go_back()
            expect(body.get_by_text(re.compile("^未在本页找到指定对象的变化"))).to_be_visible()
            page.go_forward()
            expect(body.get_by_role("heading", name=target["title"], exact=True)).to_be_visible()

            monkeypatch.setattr(comparison_jobs, "FOREGROUND_SECONDS", -1)
            page.get_by_role("button", name="交换比较两端", exact=True).click()
            page.get_by_role("button", name="取消比较", exact=True).click()
            expect(page.get_by_role("alert").filter(has_text=re.compile("取消|已结束"))).to_be_visible()
            assert versions.context(owner, pid)["commit_id"] == current


def test_history_graph_difference_previews_fixed_canvases_and_keeps_record(pilot, tmp_path, monkeypatch):
    from copy import deepcopy

    from tests.interactive import test_business_graph_authoring as authoring
    from tests.versioning.test_fixed_library_export import data, login

    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    raw, aid = pilot["raw"], pilot["aid"]
    pid, source = raw["project_id"], raw["release_id"]
    service.catalogue_writes = True
    versions = VersionService(service)
    pilot["path"].unlink()
    versions.save_workspace(owner, pid, {"name": "接入前", "analysis_set_id": aid}, "preview-before-adoption")
    test_business_graphs.private_json(pilot["path"], raw)
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": raw["menu"], "source_release_id": source}],
    })
    csrf = login(web)
    endpoint = f"/api/v5/projects/{pid}/graphs/adoption"
    plan = data(web.get(endpoint))
    adopted = data(web.post(endpoint, json={"fingerprint": plan["fingerprint"]},
                            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "preview-adopt"}))

    writer = authoring.writer(pilot)
    editable = authoring.authoring(pilot, writer, source)
    changed = deepcopy(editable["graph"])
    changed["title"] = "新版图谱用于历史预览"
    step = next(step for step in changed["steps"] if step["key"] == "after")
    original_label = step["label"]
    step["label"] = "新节点名称用于比较"
    assert authoring.save(pilot, writer, editable, changed).is_success
    head = versions.context(owner, pid)["commit_id"]

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 940})
            requests = []
            page.on("request", lambda request: requests.append(request.url) if "/graphs?" in request.url else None)
            page.goto(url + f"/#project={pid}&analysis={aid}&view=versions&version_tab=history&selected_commit={head}")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            overview = page.get_by_role("region", name="本次记录的变化")
            opener = overview.get_by_role("button", name="查看差异 · 新版图谱用于历史预览", exact=True)
            expect(opener).to_be_visible()
            assert not requests
            original_url = page.url
            overview.get_by_role("cell", name="修改", exact=True).click()
            assert page.url == original_url
            expect(page.get_by_role("dialog")).to_have_count(0)
            opener.click()
            dialog = page.get_by_role("dialog", name="新版图谱用于历史预览")
            expect(dialog.get_by_role("region", name="业务流程节点画布")).to_have_count(2)
            assert page.url == original_url
            assert {parse_qs(request.split("?", 1)[1])["commit_id"][0] for request in requests} == {
                adopted["commit_id"], head,
            }
            assert all(parse_qs(request.split("?", 1)[1])["graph_id"] == ["example"] for request in requests)
            dialog.get_by_role("button", name="结构差异").click()
            dialog.get_by_text("节点变化 · 1 项", exact=True).click()
            expect(dialog.get_by_role("region", name="图谱结构变化")).to_contain_text(original_label)
            expect(dialog.get_by_role("region", name="图谱结构变化")).to_contain_text("新节点名称用于比较")

            page.set_viewport_size({"width": 390, "height": 844})
            dialog.get_by_role("button", name="图谱预览").click()
            expect(dialog.get_by_role("article", name="变更前图谱")).to_be_visible()
            assert 370 <= dialog.bounding_box()["width"] <= 390
            assert dialog.evaluate("dialog => dialog.scrollWidth <= dialog.clientWidth + 1")
            page.keyboard.press("Escape")
            expect(dialog).to_have_count(0)
            expect(opener).to_be_focused()
            assert page.url == original_url

            opener.click()
            dialog.get_by_role("button", name="打开完整对比").click()
            expect(page.get_by_role("region", name="差异详情")).to_contain_text("新版图谱用于历史预览")
            query = parse_qs(page.url.split("#", 1)[1])
            assert query["from_commit"] == [adopted["commit_id"]] and query["to_commit"] == [head]
            assert query["history_object"] == ["example"]
            assert versions.context(owner, pid)["commit_id"] == head
