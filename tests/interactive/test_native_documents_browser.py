"""Real Studio browser regression for native documents and their independent state."""

import asyncio
import json
import os
import re
import subprocess
import time
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api.interactive import InteractiveKnowledgeService

from apps.runtime.server import RuntimeHandler
from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.ui.test_frontend_browser import chromium_path, live_api

ROOT = Path(__file__).resolve().parents[2]
materials = test_materials.materials
DOCUMENT_KEY = "DOCUMENT_LOCAL_MARKER_KEY"
PLATFORM_KEY = "PLATFORM_CREDENTIAL_MUST_STAY_SERVER"
NATIVE_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Original handbook UI</title>
<style>body{margin:0;font:16px system-ui}#cover{padding:32px;background:rgb(17,34,51);color:white;min-height:400px}label{display:block;margin:12px 0}button{margin:4px}article{padding:32px}#first{margin-top:750px}.gap{height:800px}#tail{height:1000px}#back-to-top{position:fixed;right:22px;bottom:25px;width:38px;height:38px;margin:0}</style>
</head><body><div id="cover"><b>Original entry home</b><nav aria-label="Original directory"><a href="#first">First article</a> <a href="#exact-rule">Exact rule</a></nav>
<label>Original search<input aria-label="Original search"></label><button id="search">Search original</button><output id="search-output"></output>
<label>Original note<input aria-label="Original note"></label><button id="action">Native action</button><output id="action-output">0</output><output id="native-context"></output>
<label>Original API Key<input aria-label="Original API Key"></label><button id="save-key">Save original settings</button><output id="storage-status"></output><output id="idb-output"></output>
<form id="ai-form"><button id="ask" type="submit">Ask original AI</button></form><output id="answer"></output><output id="submit-count">0</output></div>
<article><h1 id="first">Native handbook</h1><p>Original introduction.</p><div class="gap"></div><h2 id="exact-rule">Exact rule</h2><p>Exact original rule text.</p><div class="gap"></div><h2>No ID rule</h2><p>Accurate structural location without an ID.</p><div id="tail"></div></article>
<button id="back-to-top" aria-label="返回顶部">↑</button>
<script>
document.querySelector('#back-to-top').onclick=()=>window.scrollTo({top:0,behavior:'instant'});
const keyField=document.querySelector('[aria-label="Original API Key"]');keyField.value=localStorage.getItem('native-marker-key')||'';
const opened=indexedDB.open('original-handbook',1);let db;opened.onupgradeneeded=()=>opened.result.createObjectStore('settings');
opened.onsuccess=()=>{db=opened.result;const read=db.transaction('settings').objectStore('settings').get('marker');read.onsuccess=()=>document.querySelector('#idb-output').textContent=read.result||'empty'};
document.querySelector('#save-key').onclick=()=>{localStorage.setItem('native-marker-key',keyField.value);const put=db.transaction('settings','readwrite').objectStore('settings').put(keyField.value,'marker');put.onsuccess=()=>{document.querySelector('#storage-status').textContent='Original settings saved';document.querySelector('#idb-output').textContent=keyField.value}};
document.querySelector('#search').onclick=()=>document.querySelector('#search-output').textContent='Original result: '+document.querySelector('[aria-label="Original search"]').value;
let count=0;document.querySelector('#action').onclick=()=>document.querySelector('#action-output').textContent=String(++count);
document.querySelector('#action').addEventListener('contextmenu',event=>{event.preventDefault();document.querySelector('#native-context').textContent='Original right click'});
document.querySelector('#ai-form').onsubmit=async event=>{event.preventDefault();document.querySelector('#submit-count').textContent=String(Number(document.querySelector('#submit-count').textContent)+1);try{const r=await fetch('https://api.openai.com/v1/models',{headers:{Authorization:'Bearer '+keyField.value},credentials:'omit'});const data=await r.json();document.querySelector('#answer').textContent='Original AI: '+data.data[0].id}catch(error){document.querySelector('#answer').textContent='ERROR '+error.message}};
</script></body></html>"""


@contextmanager
def native_studio(app, tmp_path, monkeypatch):
    """Separate API, Vite cache, runtime policy key, and browser origin per test."""
    monkeypatch.setenv("VKS_RUNTIME_DATA_DIR", str(tmp_path / "runtime-state"))
    runtime = ThreadingHTTPServer(("127.0.0.1", 0), RuntimeHandler)
    thread = Thread(target=runtime.serve_forever, daemon=True)
    thread.start()
    process = None
    script = """
        import { once } from 'node:events';
        import { renameSync, writeFileSync } from 'node:fs';
        import { createServer } from 'vite';

        const [, root, cacheDir, portFile, api, runtimePort] = process.argv;
        const { httpServer } = await createServer({
            root: root + '/apps/studio',
            configFile: root + '/apps/studio/vite.config.ts',
            cacheDir,
            define: { 'import.meta.env.VITE_RUNTIME_PORT': JSON.stringify(runtimePort) },
            server: { host: '127.0.0.1', proxy: { '/api': { target: api, changeOrigin: false } } },
        });
        // Bind the HTTP server directly so the OS can choose an available port.
        const listening = once(httpServer, 'listening');
        httpServer.listen(0, '127.0.0.1');
        await listening;
        writeFileSync(portFile + '.tmp', String(httpServer.address().port));
        renameSync(portFile + '.tmp', portFile);
    """
    port_file = tmp_path / "vite-port"
    log_file = tmp_path / "vite.log"
    try:
        with live_api(app) as api, log_file.open("wb") as log:
            process = subprocess.Popen(
                [
                    "node",
                    "--input-type=module",
                    "-e",
                    script,
                    str(ROOT),
                    str(tmp_path / "cache"),
                    str(port_file),
                    api,
                    str(runtime.server_port),
                ],
                cwd=ROOT,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=os.environ.copy(),
            )
            for _ in range(180):
                assert process.poll() is None, log_file.read_text()
                try:
                    url = f"http://127.0.0.1:{int(port_file.read_text())}"
                    if httpx.get(url, timeout=0.4).status_code == 200:
                        break
                except (FileNotFoundError, httpx.HTTPError):
                    pass
                time.sleep(0.05)
            else:
                raise AssertionError(f"Studio did not start\n{log_file.read_text()}")
            monkeypatch.setenv("VKS_STUDIO_ALLOWED_ORIGINS", url)
            yield url
    finally:
        if process:
            process.terminate()
            process.wait(timeout=10)
        runtime.shutdown()
        runtime.server_close()
        thread.join(timeout=5)


def login(page, url, pid, aid, extra=""):
    page.goto(url + f"/#project={pid}&analysis={aid}&view=documents" + extra)
    page.get_by_label("密码", exact=True).fill("owner")
    page.get_by_role("button", name="打开交互工作台", exact=True).click()


def studio_primary_action(page, destination):
    navigation = page.get_by_role("navigation", name="项目工作区", exact=True)
    destination = {"原型": "交互原型", "文档": "知识文档", "图谱": "业务图谱"}.get(destination, destination)
    return navigation.locator(".studio-project-primary").get_by_role("button", name=destination, exact=True)


def open_prototype_package(page):
    studio_primary_action(page, "原型").click()


def studio_menu_action(page, destination):
    menu = "项目管理"
    navigation = page.get_by_role("navigation", name="项目工作区", exact=True)
    navigation.get_by_label(menu, exact=True).click()
    return navigation.get_by_role("button", name=destination, exact=True)


def source_frame(page):
    return page.frame_locator('iframe[title="原 HTML 手册"]').frame_locator("#material")


def test_native_handbook_home_controls_fake_ai_storage_reader_switch_and_exact_links(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    monkeypatch.setenv("VKS_MODEL_API_KEY", PLATFORM_KEY)
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents", NATIVE_HTML, filename="handbook.html"
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    shared = InteractiveKnowledgeService(service)
    entry = shared.catalog(owner, pid, aid)["documents"][0]
    document = shared.document(owner, pid, entry["revision_id"], aid)
    exact = next(section for section in document["sections"] if section["name"] == "Exact rule")
    no_id = next(section for section in document["sections"] if section["name"] == "No ID rule")
    no_id_location = next(
        location for location in document["native"]["sections"] if location["revision_id"] == no_id["revision_id"]
    )
    assert no_id_location["anchor"] == "" and no_id_location["selector"]
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        context = browser.new_context(viewport={"width": 1600, "height": 1000})
        model_requests, errors = [], []
        context.route("https://**/*", lambda route: route.abort("blockedbyclient"))

        def fake_models(route):
            if route.request.method != "OPTIONS":
                model_requests.append(route.request.headers)
            route.fulfill(
                status=200,
                content_type="application/json",
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Headers": "Authorization",
                    "Access-Control-Allow-Methods": "GET, OPTIONS",
                },
                body=json.dumps({"data": [{"id": "synthetic-original-model"}]}),
            )

        context.route("https://api.openai.com/v1/models", fake_models)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            login(page, url, pid, aid, "&reader=auto")
            source = source_frame(page)
            expect(source.get_by_text("Original entry home", exact=True)).to_be_in_viewport(timeout=30000)
            expect(source.locator("#first")).not_to_be_in_viewport()
            expect(page.locator(".document-reader")).to_have_count(0)
            expect(page.locator(".document-library .markdown")).to_have_count(0)
            assert (
                source.locator("#cover").evaluate("node=>getComputedStyle(node).backgroundColor") == "rgb(17, 34, 51)"
            )
            expect(page.locator(".doc-sidebar")).not_to_be_visible()
            assert "doc=" not in page.url
            source.get_by_role("navigation", name="Original directory").get_by_role(
                "link", name="Exact rule", exact=True
            ).click()
            expect(page).to_have_url(re.compile(r"(?:[#&])doc=" + re.escape(document["revision_id"]) + r"(?:&|$)"))
            expect(page).to_have_url(re.compile(r"(?:[#&])section=" + re.escape(exact["revision_id"]) + r"(?:&|$)"))
            expect(page.locator(".document-reader")).to_have_count(0)
            expect(page.locator(".document-library .markdown")).to_have_count(0)
            refs_toggle = page.get_by_role("button", name="文档引用", exact=True)
            refs_toggle.click()
            panel = page.get_by_role("complementary", name="文档引用")
            panel.get_by_role("button", name="被引用", exact=True).click()
            expect(panel.get_by_role("row").filter(has_text="Original entry home")).to_be_visible()
            page.keyboard.press("Escape")
            expect(refs_toggle).to_be_focused()
            expect(source.locator("#exact-rule")).to_be_in_viewport()
            page.get_by_role("button", name="返回文档", exact=True).click()
            expect(page.locator(".document-reader .chapter-selected")).to_have_attribute(
                "id", "section-" + exact["revision_id"]
            )
            expect(page.locator(".document-reader .markdown")).to_be_visible()
            page.locator(".document-advanced-tools summary").click()
            page.get_by_role("button", name="查看原文", exact=True).click()
            expect(source.get_by_role("heading", name="Exact rule", exact=True)).to_be_in_viewport()
            expect(page.locator(".document-reader")).to_have_count(0)
            expect(page.locator(".document-library .markdown")).to_have_count(0)
            expect(page.locator(".navigation-feedback")).to_contain_text("已定位到原文章节")
            page.evaluate("window.scrollTo(0, 0)")
            back_to_top = source.get_by_role("button", name="返回顶部", exact=True)
            expect(back_to_top).to_be_in_viewport(ratio=1)
            assert page.evaluate("document.documentElement.scrollHeight === innerHeight")
            back_to_top.click()
            expect(source.get_by_text("Original entry home", exact=True)).to_be_in_viewport()
            source.get_by_label("Original search", exact=True).fill("Own directory search")
            source.get_by_role("button", name="Search original", exact=True).click()
            expect(source.locator("#search-output")).to_have_text("Original result: Own directory search")
            source.get_by_role("button", name="Native action", exact=True).click()
            expect(source.locator("#action-output")).to_have_text("1")
            source.get_by_role("button", name="Native action", exact=True).click(button="right")
            expect(source.locator("#native-context")).to_have_text("Original right click")
            expect(page.get_by_role("menu", name="控件知识菜单")).not_to_be_visible()
            source.get_by_label("Original API Key", exact=True).fill(DOCUMENT_KEY)
            source.get_by_role("button", name="Save original settings", exact=True).click()
            expect(source.locator("#idb-output")).to_have_text(DOCUMENT_KEY)
            source.get_by_role("button", name="Ask original AI", exact=True).click()
            expect(source.locator("#answer")).to_have_text("Original AI: synthetic-original-model")
            expect(source.locator("#submit-count")).to_have_text("1")
            assert len(model_requests) == 1 and model_requests[0]["authorization"] == "Bearer " + DOCUMENT_KEY
            source.get_by_label("Original note", exact=True).fill("Keep native form state")
            original_frame = source.locator("body").evaluate(
                "()=>{window.instanceMarker=crypto.randomUUID();return window.instanceMarker}"
            )
            page.get_by_role("button", name="返回文档", exact=True).click()
            expect(page.locator(".document-reader")).to_be_visible()
            page.locator(".document-advanced-tools summary").click()
            page.get_by_role("button", name="查看原文", exact=True).click()
            expect(source.get_by_label("Original note", exact=True)).to_have_value("Keep native form state")
            assert source.locator("body").evaluate("()=>window.instanceMarker") == original_frame
            page.reload()
            expect(source.get_by_label("Original API Key", exact=True)).to_have_value(DOCUMENT_KEY, timeout=30000)
            expect(source.locator("#idb-output")).to_have_text(DOCUMENT_KEY)
            runtime_storage = source.locator("body").evaluate(
                "()=>({local:Object.entries(localStorage),session:Object.entries(sessionStorage),html:document.documentElement.outerHTML})"
            )
            assert PLATFORM_KEY not in json.dumps(runtime_storage)
            page.get_by_role("button", name="返回文档", exact=True).click()
            toc = page.locator(".article-toc")
            if toc.get_attribute("open") is None:
                toc.locator("summary").click()
            toc.get_by_role("link", name="Exact rule", exact=True).click()
            expect(page.locator(".document-reader .chapter-selected")).to_contain_text("Exact rule")
            page.locator(".document-advanced-tools summary").click()
            page.get_by_role("button", name="查看原文", exact=True).click()
            expect(source.get_by_role("heading", name="Exact rule", exact=True)).to_be_in_viewport()
            external = f"project={pid}&analysis={aid}&view=documents&doc={document['revision_id']}&section={no_id['revision_id']}"
            page.evaluate("hash=>{location.hash=hash}", external)
            expect(source.get_by_role("heading", name="No ID rule", exact=True)).to_be_in_viewport()
            assert source.get_by_role("heading", name="No ID rule", exact=True).evaluate(
                "node=>Math.abs(node.getBoundingClientRect().top)<80"
            )
            assert "reader=" not in page.url
            external = f"project={pid}&analysis={aid}&view=documents&doc={document['revision_id']}&section={exact['revision_id']}"
            page.goto(url + "/#" + external)
            expect(source.get_by_role("heading", name="Exact rule", exact=True)).to_be_in_viewport(timeout=30000)
            assert not errors, errors
        finally:
            context.close()
            browser.close()


def test_modified_index_defaults_standard_with_source_notice_and_markdown_stays_standard(
    materials, tmp_path, monkeypatch
):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents", NATIVE_HTML, filename="handbook.html"
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    shared = InteractiveKnowledgeService(service)
    entry = shared.catalog(owner, pid, aid)["documents"][0]
    document = shared.document(owner, pid, entry["revision_id"], aid)
    service.save_document(
        owner,
        entry["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": entry["revision_id"],
            "markdown": document["content"].replace("Exact original rule text.", "Latest authored rule text."),
            "locked_section_ids": [],
        },
        "1",
    )
    modified = shared.catalog(owner, pid, aid)["documents"][0]
    other_pid, other_aid = projects[1]
    markdown = test_materials.stage(
        service,
        owner,
        manager,
        other_pid,
        other_aid,
        "documents",
        "# Plain Markdown guide\n\nOnly the standard reader is appropriate.",
    )
    test_materials.activate(service, owner, manager, other_pid, other_aid, [markdown])
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        context = browser.new_context(viewport={"width": 1600, "height": 1000})
        context.route("https://**/*", lambda route: route.abort("blockedbyclient"))
        page = context.new_page()
        try:
            login(page, url, pid, aid, "&reader=auto")
            expect(page).to_have_url(re.compile(r"(?:[#&])doc=" + re.escape(modified["revision_id"]) + r"(?:&|$)"))
            expect(page.locator(".document-reader")).to_contain_text("Latest authored rule text.")
            expect(page.locator(".native-document-space")).not_to_be_visible()
            expect(page.locator(".native-source-notice")).to_contain_text("工作区正文已有修改")
            page.locator(".document-advanced-tools summary").click()
            page.get_by_role("button", name="查看导入原件", exact=True).click()
            source = source_frame(page)
            expect(source.locator("body")).to_contain_text("Exact original rule text.", timeout=30000)
            expect(source.locator("body")).not_to_contain_text("Latest authored rule text.")
            expect(page.locator(".native-source-notice")).to_contain_text("正在查看导入原件")
            page.goto(url + f"/#project={other_pid}&analysis={other_aid}&view=documents&reader=standard")
            expect(page.locator(".document-reader")).to_contain_text("Plain Markdown guide")
            expect(page.locator(".native-document-space")).not_to_be_visible()
            expect(page.get_by_role("button", name="查看原文", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="外部资源访问", exact=True)).to_have_count(0)
            page.locator(".document-advanced-tools summary").click()
            expect(page.get_by_role("button", name="外部资源访问", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="查看原文", exact=True)).to_have_count(0)
        finally:
            context.close()
            browser.close()


def test_native_site_links_preserve_cross_page_and_same_page_hash_routes(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    index = '<!doctype html><h1>Start</h1><a href="nested/other.html#rule">Cross page rule</a>'
    other = """<!doctype html><h1>Other</h1><p id="active">unrouted</p><output id="count">0</output>
<label>Keep site state<input aria-label="Keep site state"></label>
<a href="other.html#second">Same page second</a><a href="other.html#rule">Same page rule</a>
<section id="rule" hidden><h2>Rule</h2></section><section id="second" hidden><h2>Second rule</h2></section>
<script>let count=0;function route(){document.getElementById('active').textContent=location.hash;document.getElementById('rule').hidden=location.hash!=='#rule';document.getElementById('second').hidden=location.hash!=='#second';document.getElementById('count').textContent=String(++count)}window.addEventListener('hashchange',route);route()</script>"""
    package = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        zip_docs([("index.html", index), ("nested/other.html", other)]),
        filename="routed-site.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        context = browser.new_context(viewport={"width": 1600, "height": 1000})
        context.route("https://**/*", lambda route: route.abort("blockedbyclient"))
        page = context.new_page()
        try:
            login(page, url, pid, aid, "&reader=auto")
            site = source_frame(page).frame_locator("#actualPage")
            site.get_by_role("link", name="Cross page rule", exact=True).click()
            expect(site.locator("#active")).to_have_text("#rule")
            expect(site.locator("#rule")).to_be_visible()
            assert site.locator("body").evaluate("()=>location.hash") == "#rule"
            site.get_by_label("Keep site state", exact=True).fill("Same frame state survives route")
            site.get_by_role("link", name="Same page second", exact=True).click()
            expect(site.locator("#active")).to_have_text("#second")
            expect(site.locator("#second")).to_be_visible()
            expect(site.locator("#rule")).not_to_be_visible()
            expect(site.get_by_label("Keep site state", exact=True)).to_have_value("Same frame state survives route")
            site.get_by_role("link", name="Same page rule", exact=True).click()
            expect(site.locator("#active")).to_have_text("#rule")
            expect(site.locator("#rule")).to_be_visible()
            count = int(site.locator("#count").inner_text())
            site.get_by_role("link", name="Same page rule", exact=True).click()
            expect(site.locator("#count")).to_have_text(str(count + 1))
            expect(site.get_by_label("Keep site state", exact=True)).to_have_value("Same frame state survives route")
        finally:
            context.close()
            browser.close()


def test_native_location_failure_cannot_replace_a_new_pending_document_request(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        zip_docs(
            [
                ("index.html", '<!doctype html><h1 id="start">Start</h1><h2 id="bad">Folded rule</h2>'),
                ("next.html", '<!doctype html><h1 id="next">Next</h1><h2 id="good">Next rule</h2>'),
            ]
        ),
        filename="pending-navigation.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    shared = InteractiveKnowledgeService(service)
    documents = {
        row["name"]: shared.document(owner, pid, row["revision_id"], aid)
        for row in shared.catalog(owner, pid, aid)["documents"]
    }
    first, second = documents["Start"], documents["Next"]
    first_section = next(section for section in first["sections"] if section["name"] == "Folded rule")
    second_section = next(section for section in second["sections"] if section["name"] == "Next rule")
    details_started, release_details = Event(), Event()
    delayed_path = f"/api/v3/projects/{pid}/interactive/documents/{second['revision_id']}"

    async def delayed_app(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == delayed_path:
            details_started.set()
            await asyncio.to_thread(release_details.wait, 15)
        await web.app(scope, receive, send)

    with native_studio(delayed_app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p), headless=True)
        context = browser.new_context(viewport={"width": 1600, "height": 1000})
        context.route("https://**/*", lambda route: route.abort("blockedbyclient"))
        page = context.new_page()
        try:
            login(page, url, pid, aid, "&reader=auto")
            runtime = page.frame_locator('iframe[title="原 HTML 手册"]')
            source = source_frame(page).frame_locator("#actualPage")
            expect(source.get_by_role("heading", name="Start", exact=True)).to_be_visible(timeout=30000)
            # Observe the result protocol while an old navigation is cancelled
            # and the newer document response is still pending.
            runtime.locator("body").evaluate(
                """() => {
                  const send = MessagePort.prototype.postMessage;
                  document.body.dataset.auditFailures = '0';
                  MessagePort.prototype.postMessage = function(message, ...transfer) {
                    if (message?.type === 'command.result' && message.payload?.ok === false)
                      document.body.dataset.auditFailures = String(Number(document.body.dataset.auditFailures) + 1);
                    return send.call(this, message, ...transfer);
                  };
                }"""
            )
            # A folded original chapter fails after its own two animation
            # frames. Hold those frames to reproduce a slower native page.
            source.locator("body").evaluate(
                """() => {
                  document.getElementById('bad').hidden = true;
                  window.auditFrames = [];
                  window.requestAnimationFrame = callback => window.auditFrames.push(callback);
                }"""
            )
            base = f"project={pid}&analysis={aid}&view=documents"
            page.evaluate(
                "hash => { location.hash = hash; }",
                base + f"&doc={first['revision_id']}&section={first_section['revision_id']}",
            )
            source.locator("body").evaluate(
                """() => new Promise((resolve, reject) => {
                  const deadline = setTimeout(() => reject(Error('Original reveal did not start')), 5000);
                  const check = () => {
                    if (window.auditFrames.length) { clearTimeout(deadline); resolve(); }
                    else setTimeout(check, 10);
                  };
                  check();
                })"""
            )
            page.evaluate(
                "hash => { location.hash = hash; }",
                base + f"&doc={second['revision_id']}&section={second_section['revision_id']}",
            )
            assert details_started.wait(timeout=5), "The new exact document was not requested"
            source.locator("body").evaluate(
                """() => {
                  for (let frame = 0; frame < 2; frame++) {
                    const callback = window.auditFrames.shift();
                    if (!callback) throw Error('Missing pending original animation frame');
                    callback(performance.now());
                  }
                }"""
            )
            expect(runtime.locator("body")).to_have_attribute("data-audit-failures", "0")
            assert page.evaluate("new URLSearchParams(location.hash.slice(1)).get('reader')") != "standard"
            expect(page.locator(".native-document-space")).to_be_visible()
            expect(page.locator(".toast")).not_to_be_visible()
            release_details.set()
            expect(source.get_by_role("heading", name="Next rule", exact=True)).to_be_in_viewport(timeout=30000)
            expect(runtime.locator("body")).to_have_attribute("data-audit-failures", "0")
            expect(page).to_have_url(
                re.compile(r"(?:[#&])section=" + re.escape(second_section["revision_id"]) + r"(?:&|$)")
            )
            assert page.evaluate("new URLSearchParams(location.hash.slice(1)).get('reader')") != "standard"
        finally:
            release_details.set()
            context.close()
            browser.close()


def test_document_advanced_menu_aligns_actions_and_native_package_picker(materials, tmp_path, monkeypatch):
    web, service, owner, manager, [(pid, aid), _] = materials
    files = [
        ("first.html", "<!doctype html><title>First handbook</title><h1>First handbook</h1>"),
        ("second.html", "<!doctype html><title>Second handbook</title><h1>Second handbook</h1>"),
    ]
    packages = [
        test_materials.stage(service, owner, manager, pid, aid, "documents", html, filename=name)
        for name, html in files
    ]
    test_materials.activate(service, owner, manager, pid, aid, packages)
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as p,
        p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login(page, url, pid, aid, f"&book={packages[0]['artifact_id']}&reader=source")
        expect(source_frame(page).get_by_role("heading", name="First handbook", exact=True)).to_be_visible()
        more = page.locator(".document-advanced-tools summary")
        group = page.get_by_role("group", name="文档高级操作")
        picker = group.get_by_role("combobox", name="原始文档包", exact=True)
        expect(more).to_be_visible()
        for width in (1440, 390, 320):
            page.set_viewport_size({"width": width, "height": 900})
            more.press("Enter")
            expect(picker).to_be_visible()
            expect(group.get_by_role("button", name="批量编辑", exact=True)).to_have_count(0)
            for action in ("关联知识", "外部资源访问"):
                expect(group.get_by_role("button", name=action, exact=True)).to_be_visible()
            geometry = group.evaluate("""panel => {
                const actions = [...panel.querySelectorAll(':scope > button, :scope > .native-settings > button')];
                const label = panel.querySelector('.document-advanced-choice > span');
                const field = panel.querySelector('select');
                return {
                    icons: [...actions.map(row => row.querySelector('svg')), label.previousElementSibling]
                        .map(node => node.getBoundingClientRect().left),
                    labels: [...actions.map(row => row.querySelector('span')), label, field]
                        .map(node => node.getBoundingClientRect().left),
                    heights: actions.map(row => row.getBoundingClientRect().height),
                    right: panel.getBoundingClientRect().right,
                    left: panel.getBoundingClientRect().left,
                };
            }""")
            assert len(geometry["heights"]) == 2
            for axis in ("icons", "labels", "heights"):
                assert max(geometry[axis]) - min(geometry[axis]) < 1, geometry
            assert 0 <= geometry["left"] < geometry["right"] <= width, geometry
            if width < 700:
                assert min(geometry["heights"]) >= 44, geometry
            if width != 320:
                more.press("Escape")
        second = packages[1]["artifact_id"]
        picker.select_option(second)
        expect(source_frame(page).get_by_role("heading", name="Second handbook", exact=True)).to_be_visible()
        assert f"book={second}" in page.url
        expect(group).to_be_hidden()


@pytest.mark.parametrize("complete_access", [False, True])
def test_version_five_default_opens_for_an_authorized_reader(materials, tmp_path, monkeypatch, complete_access):
    from vks_api import identity
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    old = "固定版中核对的收费条款。"
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 默认收费规则\n\n" + old)
    test_materials.activate(service, owner, manager, pid, aid, [package])
    doc = test_materials.selected(service, owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    release = versions.save_named(owner, pid, {"name": "固定规则"}, 0, "default-fixture")
    versions.set_default(owner, pid, release["release_id"], "set-default")
    versions.save_document(
        owner, pid, doc["id"],
        {"analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": "# 默认收费规则\n\n草稿里的修订。"},
        "1", versions.context(owner, pid)["workspace_generation"], "newer-workspace",
    )

    reader = identity.create_user(
        service, owner, {"username": "version-reader", "display_name": "历史阅读者", "password": "Synthetic-reader-14"},
    )
    service.set_member(
        owner, pid, {"user_id": reader["id"], "role": "viewer", "status": "active"},
        service.get_project(owner, pid)["row_version"],
    )
    if complete_access:
        identity.set_member_permissions(
            service, owner, pid, {"user_id": reader["id"], "permissions": ["source:read", "trace:read"]},
            service.get_project(owner, pid)["row_version"],
        )
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        with p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser:
            page = browser.new_page()
            opening = url + f"/#project={pid}&view=documents"
            page.goto(opening)
            page.get_by_label("登录名", exact=True).fill(reader["username"])
            page.get_by_label("密码", exact=True).fill("Synthetic-reader-14")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            expect(page.get_by_text("历史只读 · 固定规则", exact=True)).to_be_visible(timeout=12000)
            expect(page.get_by_text(old, exact=True)).to_be_visible()
            expect(page.get_by_text("草稿里的修订。", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="返回当前工作区", exact=True)).to_have_count(0)
            expect(page.get_by_text("需要 knowledge:edit 权限", exact=True)).to_have_count(0)
            expect(page.get_by_text("需要 source:read 权限", exact=True)).to_have_count(0)

            old_link = opening + f"&release={release['release_id']}&doc={doc['revision_id']}"
            page.goto(old_link)
            expect(page.get_by_text(old, exact=True)).to_be_visible(timeout=12000)
            expect(page).to_have_url(re.compile("selected_release=" + release["release_id"]))


def test_recent_changes_uses_named_version_outside_the_first_history_page(materials, tmp_path, monkeypatch):
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 收费规则\n\n命名版规则。")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    document = test_materials.selected(service, owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    generation = versions.context(owner, pid)["workspace_generation"]
    named = versions.save_named(owner, pid, {"name": "基准规则"}, generation, "named-baseline")
    current_revision = document["revision_id"]
    for index in range(51):
        result = versions.save_document(
            owner, pid, document["id"],
            {"analysis_set_id": aid, "base_revision_id": current_revision, "markdown": f"# 收费规则\n\n修改 {index + 1}。"},
            str(index + 1), generation, f"recent-change-{index}",
        )
        current_revision = result["revision_id"]
        generation = result["commit"]["workspace_generation"]
    history = versions.history(owner, pid)["items"]
    assert len(history) == 50 and all(item["item_kind"] == "commit" for item in history)

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        with p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser:
            page = browser.new_page()
            page.goto(url + f"/#project={pid}&analysis={aid}&view=versions&version_tab=changes")
            page.get_by_label("密码", exact=True).fill("owner")
            with page.expect_request(lambda request: request.url.endswith("/comparisons") and request.method == "POST") as events:
                page.get_by_role("button", name="打开交互工作台", exact=True).click()
            request = events.value.post_data_json
            assert request["from_release"] == named["release_id"]
            assert request["to_commit"] == result["commit"]["commit_id"]
            expect(page.get_by_text("自「基准规则」以来", exact=True)).to_be_visible()


def test_version_restore_progress_survives_studio_reload(materials, tmp_path, monkeypatch):
    from sqlalchemy import select
    from vks_api.models import Job
    from vks_api.versioning import restore as restore_module
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 收费规则\n\n原始条款。")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    doc = test_materials.selected(service, owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    original = versions.save_named(owner, pid, {"name": "原始规则"}, 0, "before-restore")
    versions.save_document(
        owner, pid, doc["id"],
        {"analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": "# 收费规则\n\n当前条款。"},
        "1", versions.context(owner, pid)["workspace_generation"], "edited",
    )
    monkeypatch.setattr(restore_module, "BACKGROUND_RECORDS", 1)

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        with p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser:
            page = browser.new_page()
            page.goto(url + f"/#project={pid}&analysis={aid}&view=versions&selected_release={original['release_id']}")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            page.get_by_role("button", name="恢复到工作区", exact=True).click()
            page.get_by_role("button", name="确认恢复", exact=True).click()
            progress = page.get_by_role("progressbar", name="恢复进度")
            expect(progress).to_be_visible(timeout=12000)
            page.reload()
            expect(progress).to_be_visible(timeout=12000)

            with service.db() as session:
                job = session.scalar(select(Job).where(Job.project_id == pid, Job.kind == "version_restore"))
                assert job.state == "queued"
                job_id = job.id
            service.process_job(job_id)
            expect(page.get_by_role("heading", name="恢复项目", exact=True)).to_be_visible(timeout=12000)
            expect(progress).to_have_count(0)
            expect(page.get_by_text("工作区已恢复，历史记录已保留。", exact=True)).to_be_visible()
            page.reload()
            expect(page.get_by_role("heading", name="恢复项目", exact=True)).to_be_visible(timeout=12000)
            expect(progress).to_have_count(0)


def test_studio_large_comparison_resumes_and_displays_exact_difference(materials, tmp_path, monkeypatch):
    from sqlalchemy import select
    from vks_api.models import Job
    from vks_api.versioning import comparison_jobs
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 收费规则\n\n原始条款。")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    doc = test_materials.selected(service, owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    left = versions.save_named(owner, pid, {"name": "原始规则"}, 0, "before-comparison")
    right = versions.save_document(
        owner, pid, doc["id"],
        {"analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": "# 收费规则\n\n当前条款。"},
        "1", versions.context(owner, pid)["workspace_generation"], "edited-for-comparison",
    )["commit"]
    monkeypatch.setattr(comparison_jobs, "FOREGROUND_SECONDS", -1)

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as p:
        with p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser:
            page = browser.new_page()
            page.goto(
                url + f"/#project={pid}&analysis={aid}&view=versions&version_tab=compare"
                f"&from_release={left['release_id']}&to_commit={right['commit_id']}"
            )
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            waiting = page.get_by_text("正在后台计算版本差异…", exact=True)
            expect(waiting).to_be_visible(timeout=12000)
            page.reload()
            expect(waiting).to_be_visible(timeout=12000)
            with service.db() as session:
                [job] = session.scalars(select(Job).where(Job.project_id == pid, Job.kind == "version_compare"))
            service.process_job(job.id)
            expect(page.locator(".version-diff-row code[data-change='removed']", has_text="原始条款。")).to_be_visible()
            expect(page.locator(".version-diff-row code[data-change='added']", has_text="当前条款。")).to_be_visible()
            expect(waiting).to_have_count(0)
