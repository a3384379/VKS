"""Declared pages are mounted in a separate browser before AI association."""

import base64
import gzip
import json

import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api import ai_gateway
from vks_api.ai_gateway import ModelPolicy, PolicyInput
from vks_api.bulk_association import BulkAssociationService, InventoryPageInput
from vks_api.models import uid
from vks_api.prototype_scan import PrototypeScanService, ScanInput

from tests.interactive import test_bulk_association, test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_native_documents_browser import login, native_studio, studio_menu_action, open_prototype_package
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def dynamic_page(name, delay=240):
    return f"""<!doctype html><html><head><title>{name}</title></head><body><div id="app"></div><script>
window.businessClicks=0;
setTimeout(()=>{{document.querySelector('#app').innerHTML=`<h1>{name}</h1><button id="add">新增收费项</button><label for="customer">客户名称</label><input id="customer" value="DO_NOT_SEND_TYPED_VALUE"><button id="open">打开弹窗</button><section class="modal" role="dialog" hidden><button id="unopened">隐藏状态保存</button></section>`;
document.querySelector('#app').insertAdjacentHTML('beforeend','<div class="el-loading-mask el-loading-fade-leave-active" style="opacity:0">Loading...</div>');
for(const button of document.querySelectorAll('button'))button.onclick=()=>{{window.businessClicks++;top.postMessage({{type:'fixture.business-clicked'}},'*')}};
}},{delay});
</script></body></html>"""


def charge_source(pages):
    packed = {
        "pages": {path: {"title": path, "html": raw} for path, raw in pages},
        "routeMap": {"/a": "a.html", "/b": "b.html"},
        "resources": [],
        "repoAssets": {},
    }
    data = base64.b64encode(gzip.compress(json.dumps(packed, ensure_ascii=False).encode())).decode()
    return (
        """<!doctype html><html><head><title>Synthetic charge</title><style>html,body,iframe{width:100%;height:100%;margin:0;border:0}</style></head><body><iframe id="actualPage"></iframe><script id="prototypePackPayload" type="application/octet-stream">"""
        + data
        + r"""</script><script>
(async()=>{const payload=document.getElementById('prototypePackPayload');const bytes=Uint8Array.from(atob(payload.textContent),c=>c.charCodeAt(0));const data=JSON.parse(await new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'))).text());payload.remove();window.__prototypePack={show:path=>{if(!data.pages[path])return;const doc=new DOMParser().parseFromString(data.pages[path].html,'text/html');const meta=doc.createElement('script');meta.textContent='window.__prototypePackPage='+JSON.stringify({path});doc.head.prepend(meta);document.querySelector('#actualPage').srcdoc='<!doctype html>'+doc.documentElement.outerHTML}};window.__prototypePack.show('a.html')})();
</script></body></html>"""
    )


def setup(materials, monkeypatch, charge=False, partial=False):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    pages = [
        ("a.html", dynamic_page("账单 A")),
        ("b.html", '<title>Unready page</title><div id="app"></div>' if partial else dynamic_page("账单 B", 2800)),
    ]
    source = charge_source(pages) if charge else zip_docs(pages)
    prototype = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", source, filename="dynamic.html" if charge else "dynamic.zip"
    )
    docs = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        "# 收费管理\n\n新增收费项需要客户名称。默认账单页面提供查询和维护，打开弹窗后填写收费信息。",
    )
    test_materials.activate(service, owner, manager, pid, aid, [prototype, docs])
    with service.db() as db:
        db.add(
            ModelPolicy(
                id=uid(),
                project_id=pid,
                settings=PolicyInput(enabled=True, allow_external=True, model_id="synthetic").model_dump(),
            )
        )
    calls = []

    def model(_config, body):
        return test_bulk_association.synthetic_response(body, calls)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    return web, service, owner, pid, aid, calls


def start_legacy_pipeline(page, service, owner, pid, aid, *, mode="all", concurrency=3):
    """Restore an explicitly requested legacy API pipeline in the real UI.

    The current AI buttons open review and must never be used as implicit scan
    or save commands. These tests retain coverage of already-running pipelines.
    """
    status = BulkAssociationService(service).status(owner, pid, aid)
    scans = PrototypeScanService(service)
    run = scans.start(
        owner,
        pid,
        ScanInput(
            analysis_set_id=aid,
            mode=mode,
            client_id="legacy-browser-fixture",
            pipeline=True,
            concurrency=concurrency,
        ),
        str(status["selection_version"]),
        uid(),
    )
    scans.pause(owner, pid, run["id"], run["client_id"])
    # Refresh only the task panel; a browser reload would discard the native
    # form state and invalidate the isolation assertions in callers.
    studio_menu_action(page, "AI 设置").click()
    studio_menu_action(page, "关联管理").click()
    page.get_by_role("button", name="继续扫描页面", exact=True).click()


@pytest.mark.parametrize("charge", [False, True])
def test_two_dynamic_routes_discovered_before_clicks_and_ai_enqueue(materials, tmp_path, monkeypatch, charge):
    web, service, owner, pid, aid, calls = setup(materials, monkeypatch, charge=charge)
    bulk = BulkAssociationService(service)
    assert bulk.status(owner, pid, aid)["coverage"]["controls"] == 0
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        page.add_init_script(
            "window.businessClicks=0;window.addEventListener('message',e=>{if(e.data?.type==='fixture.business-clicked')window.businessClicks++});localStorage.setItem('vks.studio.auto-associate','off')"
        )
        uploads, errors = [], []
        page.on(
            "request",
            lambda request: (
                uploads.append(request.post_data_json)
                if request.method == "PUT" and request.url.endswith("/associations/inventory")
                else None
            ),
        )
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            login(page, url, pid, aid)
            open_prototype_package(page)
            original = (
                page.frame_locator('iframe[title="原 HTML 原型"]')
                .frame_locator("#material")
                .frame_locator("#actualPage")
            )
            expect(original.get_by_role("heading", name="账单 A", exact=True)).to_be_visible(timeout=15000)
            original.get_by_label("客户名称", exact=True).fill("UNSAVED_CURRENT_FORM")
            studio_menu_action(page, "关联管理").click()
            start_legacy_pipeline(page, service, owner, pid, aid)
            expect(page.get_by_label("动态原型预扫描", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="停止任务", exact=True)).to_be_visible()
            page.wait_for_function("!document.querySelector('[aria-label=\"动态原型预扫描\"]')", timeout=30000)
            expect(page.get_by_label("后台 AI 关联进度", exact=True)).to_be_visible()
            assert len(uploads) == 2
            assert {item["route"] for item in uploads} == {"/a.html", "/b.html"}
            assert all(item["status"] == "captured" and item["frame_path"] == ["actualPage"] for item in uploads)
            for item in uploads:
                assert {target["selector"] for target in item["targets"]} == {"body", "#add", "#customer", "#open"}
                assert (
                    next(target for target in item["targets"] if target["selector"] == "#customer")["label"]
                    == "客户名称"
                )
                assert all(target["open_steps"] == [] for target in item["targets"])
            assert "DO_NOT_SEND_TYPED_VALUE" not in json.dumps(uploads)
            assert "UNSAVED_CURRENT_FORM" not in json.dumps(uploads)
            assert page.evaluate("window.businessClicks") == 0
            assert not calls, "Synthetic worker is processed explicitly by this test"
            assert bulk.status(owner, pid, aid)["coverage"]["controls"] == 6
            jobs = bulk.status(owner, pid, aid)["jobs"]
            assert jobs and all(job["scan_pipeline"] for job in jobs)
            for job in jobs:
                service.process_job(job["id"])
                assert service.get_job(owner, job["id"])["state"] == "succeeded"
            assert calls
            open_prototype_package(page)
            expect(original.get_by_role("heading", name="账单 A", exact=True)).to_be_visible()
            expect(original.get_by_label("客户名称", exact=True)).to_have_value("UNSAVED_CURRENT_FORM")
            assert not errors, errors
        finally:
            browser.close()


def test_cancel_prescan_stops_queued_ai_and_next_run_reuses_captured_pages(materials, tmp_path, monkeypatch):
    web, service, owner, pid, aid, calls = setup(materials, monkeypatch)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        uploads = []
        page.on(
            "request",
            lambda request: (
                uploads.append(request.post_data_json)
                if request.method == "PUT" and request.url.endswith("/associations/inventory")
                else None
            ),
        )
        try:
            login(page, url, pid, aid)
            studio_menu_action(page, "关联管理").click()
            with page.expect_response(
                lambda response: (
                    response.request.method == "PUT"
                    and response.url.endswith("/associations/inventory")
                    and response.status == 200
                )
            ):
                start_legacy_pipeline(page, service, owner, pid, aid, mode="missing", concurrency=1)
            page.get_by_role("button", name="停止任务", exact=True).click()
            expect(page.locator('iframe[title="预扫描原型"]')).to_have_count(0)
            expect(page.get_by_role("button", name="重新扫描页面", exact=True)).to_be_enabled()
            assert all(
                job["state"] in {"cancelled", "cancelling"}
                for job in BulkAssociationService(service).status(owner, pid, aid)["jobs"]
            )
            assert not calls
            assert BulkAssociationService(service).inventory_status(owner, pid, aid)["pages_captured"] == 1
            start_legacy_pipeline(page, service, owner, pid, aid, mode="missing", concurrency=1)
            expect(page.get_by_label("已保存的预扫描进度", exact=True)).to_contain_text(
                "已采集 2 / 2 页", timeout=20000
            )
            assert len(uploads) == 2
            assert len({item["route"] for item in uploads}) == 2, "Resume must keep the already captured page"
            expect(page.locator('iframe[title="预扫描原型"]')).to_have_count(0)
        finally:
            browser.close()


def test_navigation_keeps_scan_and_does_not_restart_completed_pages(materials, tmp_path, monkeypatch):
    web, service, owner, pid, aid, calls = setup(materials, monkeypatch)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        try:
            login(page, url, pid, aid)
            studio_menu_action(page, "关联管理").click()
            with page.expect_response(
                lambda response: (
                    response.request.method == "PUT"
                    and response.url.endswith("/associations/inventory")
                    and response.status == 200
                )
            ):
                start_legacy_pipeline(page, service, owner, pid, aid, concurrency=1)
            current = page.request.get(f"{url}/api/v3/projects/{pid}/associations/scans?analysis_set_id={aid}").json()[
                "data"
            ]["run"]
            assert current["pages_completed"] == 1 and current["state"] == "running"
            first_jobs = BulkAssociationService(service).status(owner, pid, aid)["jobs"]
            assert first_jobs, "First captured page must queue AI while the next page is still mounting"
            for job in first_jobs:
                service.process_job(job["id"])
            assert calls, "Mocked AI must process captured content before the scan finishes"
            run_id = current["id"]
            page.get_by_role("button", name="知识文档", exact=True).click()
            page.get_by_role("region", name="手册阅读总览").get_by_role("button", name="开始阅读").click()
            expect(page.locator(".document-reader").get_by_role("heading", name="收费管理", level=1, exact=True)).to_be_visible()
            studio_menu_action(page, "AI 设置").click()
            studio_menu_action(page, "关联管理").click()
            expect(page.get_by_label("已保存的预扫描进度", exact=True)).to_contain_text(
                "已采集 2 / 2 页", timeout=20000
            )
            current = page.request.get(f"{url}/api/v3/projects/{pid}/associations/scans?analysis_set_id={aid}").json()[
                "data"
            ]["run"]
            assert current["id"] == run_id and current["pages_completed"] == 2
            assert BulkAssociationService(service).status(owner, pid, aid)["jobs"]
            assert calls and all(call["control"]["route"] == "/a.html" for call in calls)
        finally:
            browser.close()


def test_refresh_keeps_persisted_progress_and_requires_explicit_resume(materials, tmp_path, monkeypatch):
    web, service, owner, pid, aid, calls = setup(materials, monkeypatch)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        batches = []
        page.on(
            "request",
            lambda request: (
                batches.append(request.post_data_json)
                if request.method == "POST" and request.url.endswith("/associations/batch")
                else None
            ),
        )
        try:
            login(page, url, pid, aid)
            studio_menu_action(page, "关联管理").click()
            with page.expect_response(
                lambda response: (
                    response.request.method == "PUT"
                    and response.url.endswith("/associations/inventory")
                    and response.status == 200
                )
            ):
                start_legacy_pipeline(page, service, owner, pid, aid, concurrency=1)
            previous = page.request.get(f"{url}/api/v3/projects/{pid}/associations/scans?analysis_set_id={aid}").json()[
                "data"
            ]["run"]
            page.reload()
            progress = page.get_by_label("已保存的预扫描进度", exact=True)
            expect(progress).to_be_visible()
            expect(progress).to_contain_text("1 / 2 页")
            expect(page.locator('iframe[title="预扫描原型"]')).to_have_count(0)
            assert not batches and not calls
            page.get_by_role("button", name="恢复预扫描", exact=True).click()
            expect(page.get_by_label("已保存的预扫描进度", exact=True)).to_contain_text(
                "已采集 2 / 2 页", timeout=20000
            )
            current = page.request.get(f"{url}/api/v3/projects/{pid}/associations/scans?analysis_set_id={aid}").json()[
                "data"
            ]["run"]
            assert current["id"] == previous["id"] and current["pages_completed"] == 2
            assert not batches, "Pipeline pages enqueue fixed AI children without a second whole-run batch"
            page.reload()
            expect(page.get_by_label("后台 AI 关联进度", exact=True)).to_be_visible()
            assert not batches and not calls
        finally:
            browser.close()


def test_failed_page_preserves_partial_progress_while_captured_page_ai_runs(materials, tmp_path, monkeypatch):
    web, service, owner, pid, aid, calls = setup(materials, monkeypatch, partial=True)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        try:
            login(page, url, pid, aid)
            studio_menu_action(page, "关联管理").click()
            start_legacy_pipeline(page, service, owner, pid, aid)
            progress = page.get_by_label("已保存的预扫描进度", exact=True)
            expect(progress).to_contain_text("1 页待重试", timeout=20000)
            expect(progress).to_contain_text("预扫描部分完成")
            assert not calls
            expect(page.get_by_role("button", name="重试未完成页面", exact=True)).to_be_enabled()
            expect(page.get_by_role("button", name="仅关联已采集内容", exact=True)).to_have_count(0)
            expect(page.get_by_label("后台 AI 关联进度", exact=True)).to_be_visible()
            jobs = BulkAssociationService(service).status(owner, pid, aid)["jobs"]
            assert jobs and all(job["scan_pipeline"] for job in jobs)
            for job in jobs:
                service.process_job(job["id"])
            assert calls and all(call["control"]["route"] == "/a.html" for call in calls)
            expect(progress).to_contain_text("1 页待重试")
        finally:
            browser.close()


def test_legacy_inventory_progress_is_visible_without_inventing_a_scan_run(materials, tmp_path, monkeypatch):
    web, service, owner, pid, aid, calls = setup(materials, monkeypatch)
    bulk = BulkAssociationService(service)
    inventory = bulk.inventory_status(owner, pid, aid)
    package = inventory["packages"][0]
    page_info = package["pages"][0]
    target = {
        "route": page_info["route"],
        "frame_path": page_info["frame_path"],
        "selector": "body",
        "label": page_info["label"],
        "state": "",
        "open_steps": [],
    }
    bulk.save_inventory(
        owner,
        pid,
        InventoryPageInput(
            analysis_set_id=aid,
            package_id=package["package_id"],
            artifact_sha256=package["sha256"],
            composition=inventory["composition"],
            route=page_info["route"],
            frame_path=page_info["frame_path"],
            targets=[target, {**target, "selector": "#add", "label": "新增收费项"}],
            observed=2,
            truncated=0,
            status="captured",
        ),
        str(inventory["selection_version"]),
        uid(),
    )
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        try:
            login(page, url, pid, aid)
            studio_menu_action(page, "关联管理").click()
            progress = page.get_by_label("已保存的页面清单", exact=True)
            expect(progress).to_contain_text("已采集 1 / 2 页 · 1 控件")
            expect(page.get_by_role("button", name="补齐未关联", exact=True)).to_be_enabled()
            expect(page.locator('iframe[title="预扫描原型"]')).to_have_count(0)
            assert not bulk.status(owner, pid, aid)["jobs"] and not calls
        finally:
            browser.close()


def test_hosted_prototype_package_entry_and_exact_links_select_real_tabs(materials, tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlencode, urlsplit

    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.prototype_previews import PrototypePreviews

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    initial, first = "Original package home", "First menu"
    source = charge_source([
        ("a.html", f'<title>{initial}</title><h1>{initial}</h1><input aria-label="Draft note">'),
        ("b.html", f"<title>{first}</title><h1>{first}</h1>"),
    ]).replace(
        '<iframe id="actualPage"></iframe>',
        '<div id="portal-tab"></div><button id="choose-home">Choose home</button><iframe id="actualPage"></iframe>',
    ).replace(
        "window.__prototypePack.show('a.html')",
        """window.__prototypePack.select=path=>{
            document.querySelector('#portal-tab').textContent=path==='b.html'?'First menu':'Original package home';
            window.__prototypePack.show(path);
        };
        window.__prototypePack.open=window.__prototypePack.select;
        document.querySelector('#choose-home').onclick=()=>window.__prototypePack.open('a.html');
        window.__prototypePack.open('a.html')""",
    )
    staged = test_materials.stage(service, owner, manager, pid, aid, "prototype", source, filename="tabs.html")
    test_materials.activate(service, owner, manager, pid, aid, [staged])
    pack = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["packages"][0]
    package = pack.get("package_key") or pack["id"]
    pages = PrototypePreviews(service).studio_pages(owner, pid, aid, None, package, None, None, None, 0, 10)["items"]
    by_route = {row["route"]: row for row in pages}
    home = by_route["/a.html"]
    first_page = {**by_route["/b.html"], "menu_group": "Menu"}

    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        context = browser.new_context()

        def hosted_entry(route):
            response = route.fetch()
            html = response.text().replace("</head>", '<meta name="vks-hosted-studio" content="1"></head>')
            route.fulfill(response=response, body=html)

        def ordered_pages(route):
            if parse_qs(urlsplit(route.request.url).query).get("directory") == ["true"]:
                route.fulfill(json={"data": {"items": [first_page], "total": 1}})
            else:
                route.continue_()

        context.route(url + "/", hosted_entry)
        context.route("**/previews/pages?*", ordered_pages)
        held_material = []
        context.route("**/interactive/packages/*/content?*", lambda route: held_material.append(route))
        state = {"project": pid, "analysis": aid, "view": "prototype", "package": package}
        page = context.new_page()
        requests = []
        page.on("request", lambda request: requests.append(request.url))
        page.clock.install()
        page.goto(url + "/#" + urlencode(state))
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()

        def expect_tab(page, label):
            portal = page.frame_locator('iframe[title="原 HTML 原型"]').frame_locator("#material")
            expect(portal.locator("#portal-tab")).to_have_text(label, timeout=15000)
            expect(portal.frame_locator("#actualPage").get_by_role("heading", name=label)).to_be_visible()
            return portal

        expect(page.locator(".navigation-feedback")).to_have_attribute("data-phase", "runtime")
        assert len(held_material) == 1
        assert not any("page_ref=" in url for url in requests if "/previews/pages?" in url)
        assert not any("/interactive/bindings?" in url for url in requests)
        page.clock.fast_forward(16_000)
        expect(page.locator(".navigation-feedback")).to_have_attribute("data-phase", "runtime")
        held_material[0].continue_()
        context.unroute("**/interactive/packages/*/content?*")
        portal = expect_tab(page, first)
        expect(page.locator(".navigation-feedback")).to_have_count(0)
        portal.get_by_role("button", name="Choose home").click()
        portal = expect_tab(page, initial)
        draft = portal.frame_locator("#actualPage").get_by_label("Draft note")
        draft.fill("Keep this draft")
        nav = page.get_by_role("navigation", name="项目工作区")
        nav.get_by_role("button", name="知识文档", exact=True).click()
        expect(nav.get_by_role("button", name="知识文档", exact=True)).to_have_attribute("aria-current", "page")
        page.go_back()
        expect_tab(page, initial)
        expect(draft).to_have_value("Keep this draft")
        nav.get_by_role("button", name="知识文档", exact=True).click()
        expect(nav.get_by_role("button", name="知识文档", exact=True)).to_have_attribute("aria-current", "page")
        nav.get_by_role("button", name="交互原型", exact=True).click()
        expect_tab(page, initial)
        expect(draft).to_have_value("Keep this draft")
        nav.get_by_role("button", name="交互原型", exact=True).click()
        expect_tab(page, initial)
        expect(draft).to_have_value("Keep this draft")

        page.reload()
        expect_tab(page, first)

        new_tab = context.new_page()
        new_tab.goto(url + "/#" + urlencode({**state, "page_ref": first_page["page_ref"]}))
        expect_tab(new_tab, first)
        new_tab.goto(url + "/#" + urlencode({**state, "page_ref": home["page_ref"]}))
        expect_tab(new_tab, initial)
