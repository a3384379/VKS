"""Measure conditional package response bytes on the real API and Mac gateway."""

import json
import os
import random
import shutil
import socket
import subprocess
import time
from base64 import b64encode
from contextlib import contextmanager
from gzip import compress, decompress
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
from vks_api import identity
from vks_api.models import Artifact, Audit

from tests.interactive import test_knowledge, test_materials
from tests.interactive.test_native_documents_browser import login, native_studio, open_prototype_package
from tests.ui.test_frontend_browser import chromium_path, live_api

ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "https://studio.example"
GATEWAY_TOKEN = "synthetic-vks-gateway-token-32-bytes"
MIB = 1024 * 1024
materials = test_materials.materials
workspace = test_knowledge.workspace
interactive = test_knowledge.interactive


@contextmanager
def live_gateway(api, tmp_path):
    if not shutil.which("node"):
        pytest.skip("Mac gateway requires Node.js")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "VKS_SITES_GATEWAY_TOKEN": GATEWAY_TOKEN,
        "VKS_SITES_ORIGINS": ORIGIN,
        "VKS_STUDIO_PORT": str(urlsplit(api).port),
        "VKS_SITES_GATEWAY_PORT": str(port),
    }
    with (tmp_path / "gateway.log").open("w+") as log:
        process = subprocess.Popen(
            ["node", str(ROOT / "deploy/sites/mac-gateway.mjs")], stdout=log, stderr=subprocess.STDOUT, env=env
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=12, trust_env=False) as client:
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if client.get("/", timeout=0.3).status_code == 403:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.05)
                else:
                    log.seek(0)
                    pytest.fail(f"Mac gateway did not start: {log.read()}")
                yield client
        finally:
            process.terminate()
            process.wait(timeout=10)


def material_bytes(size):
    prefix = b"<title>Original prototype</title><button>synthetic action</button><!--"
    return prefix + b"a" * (size - len(prefix) - 3) + b"-->"


def test_portal_derivative_revalidates_under_the_original_scope(materials, monkeypatch):
    from struct import unpack_from

    import brotli
    from vks_api import interactive as endpoint

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    raw = b"<title>Original portal</title>"
    shell = b"<title>Portal shell</title>" + b"var sample = true;\n" * 5000
    encoded = b64encode(b"page resource").decode()
    monkeypatch.setattr(
        endpoint, "split_portal",
        lambda body: (shell, {7: encoded}, frozenset(), {"/target.html": (7,)}) if body == raw else None,
    )
    pack = test_materials.stage(service, owner, manager, pid, aid, "prototype", raw)
    test_materials.activate(service, owner, manager, pid, aid, [pack])
    path = f"/api/v3/projects/{pid}/interactive/packages/{pack['artifact_id']}/content"
    owner_cookie, _ = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", owner_cookie)
    query = {"analysis_set_id": aid}
    original = web.get(path, params=query)
    assert original.content == raw and "X-Content-SHA256" not in original.headers
    tag = f'W/"{sha256(raw).hexdigest()}"'
    assert original.headers["ETag"] == tag
    for part, expected in [
        ({"portal": "shell"}, shell),
        ({"portal": "resources", "resource_ids": "7"}, f'{{"7":"{encoded}"}}'.encode()),
    ]:
        selected = {**query, **part}
        response = web.get(path, params=selected)
        assert response.content == expected and response.headers["ETag"] == tag
        digest = sha256(expected).hexdigest()
        assert response.headers["X-Content-SHA256"] == digest
        assert response.headers["Cache-Control"] == "no-store"
        unchanged = web.get(path, params=selected, headers={"If-None-Match": tag})
        assert unchanged.status_code == 304 and unchanged.content == b""
        assert unchanged.headers["X-Content-SHA256"] == digest
        other = web.get(path, params={**selected, "analysis_set_id": projects[1][1]})
        assert other.status_code == 404 and "X-Content-SHA256" not in other.headers
    assert web.get(path, params={**query, "portal": "resources", "resource_ids": "8"}).status_code == 404
    response = web.get(path, params={**query, "portal": "packet", "resource_ids": "7", "wire_br": True})
    assert response.headers["Content-Type"] == "application/vnd.vks.portal-br"
    payload = brotli.decompress(response.content)
    assert sha256(payload).hexdigest() == response.headers["X-Content-SHA256"]
    length, = unpack_from(">I", payload)
    assert json.loads(payload[4:4+length]) == [[7, 0, 13]]
    assert payload[4+length:] == b"page resource"
    entry = web.get(path, params={**query, "portal": "entry", "entry_route": "/target.html"})
    index_length, = unpack_from(">I", entry.content)
    assert json.loads(entry.content[4:4+index_length]) == [[65535, 0, len(shell)], [7, len(shell), 13]]
    assert entry.content[4+index_length:] == shell + b"page resource"
    params = {**query, "portal": "entry", "entry_route": "/target.html"}
    digest = sha256(entry.content).hexdigest()
    for encoding in ("identity", "gzip;q=0, *;q=1", "xgzip", "gzip;q=bad"):
        plain = web.get(path, params=params, headers={"Accept-Encoding": encoding})
        assert "content-encoding" not in plain.headers and plain.content == entry.content
        assert plain.headers["vary"] == "Accept-Encoding"
    zipped = web.get(path, params=params, headers={"Accept-Encoding": "br, GZip;q=0.8"})
    assert zipped.headers["content-encoding"] == "gzip" and zipped.content == entry.content
    assert int(zipped.headers["content-length"]) < len(entry.content) // 2
    assert zipped.headers["x-content-sha256"] == digest and zipped.headers["etag"] == tag
    assert zipped.headers["cache-control"] == "no-store"
    unchanged = web.get(path, params=params, headers={"If-None-Match": tag, "Accept-Encoding": "gzip"})
    assert unchanged.status_code == 304 and not unchanged.content and unchanged.headers["x-content-sha256"] == digest
    assert unchanged.headers["vary"] == "Accept-Encoding"
    wire = web.get(path, params={**params, "wire_br": True}, headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in wire.headers and brotli.decompress(wire.content) == entry.content
    assert web.get(path, params={**params, "analysis_set_id": projects[1][1]}).status_code == 404
    web.cookies.clear()
    assert web.get(path, params=params, headers={"Accept-Encoding": "gzip"}).status_code == 401
    denied = web.get(path, params={**query, "portal": "shell"}, headers={"If-None-Match": tag})
    assert denied.status_code == 401 and "X-Content-SHA256" not in denied.headers


def test_prototype_catalog_skips_the_document_projection(materials, monkeypatch):
    from vks_api.prototype_previews import PrototypePreviews

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    pack, _ = test_materials.install(service, owner, manager, pid, aid)
    page = {"page_ref": "page", "route": "/target.html", "frame_path": ["actualPage"],
            "label": "Target", "format": "charge-prototype", "package_artifact_id": pack["artifact_id"]}
    monkeypatch.setattr(PrototypePreviews, "entry_page", lambda *args: page)
    cookie, _ = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", cookie)
    path = f"/api/v3/projects/{pid}/interactive/catalog"
    query = {"analysis_set_id": aid}
    full = web.get(path, params=query).json()["data"]
    startup = web.get(path, params={**query, "prototype_entry": ""}).json()["data"]
    assert full["documents"] and startup["prototype_only"] and startup["documents"] == []
    assert startup["entry_page"]["page_ref"] == page["page_ref"]
    assert startup["selection_version"] == full["selection_version"]


def test_portal_shell_keeps_chrome_and_batches_css_dependencies(monkeypatch):
    from vks_api import prototype_portal as portal

    bootstrap = """if (!source) throw Error('缺少内嵌资源：' + id);
        let content = decode(source.textContent.trim());
        urls.set(id, result); source.remove(); metrics.loaded.push(id);
    const imageUrls = Object.fromEntries(await Promise.all(Object.entries(repoAssets).map(async ([name, id]) => [name, await url(id)])));
    try { await Promise.all(ids.map(url)); }"""
    monkeypatch.setattr(portal, "_BOOT_DIGEST", sha256(bootstrap.encode()).hexdigest())
    resources = {
        0: b"body{background:url(__PACK_DATA_1__)}",
        1: b"large image placeholder" * 25000,
        2: b"menu data",
        3: b"menu setup",
        4: portal._DEFAULT_TAB.encode(),
    }
    manifest = {
        "pages": {},
        "resources": [{"type": "text/css"} if i == 0 else {"type": "text/javascript"} for i in resources],
        "repoAssets": {"logo.png": 1},
    }
    payload = b64encode(compress(json.dumps(manifest).encode())).decode()
    chunks = {
        i: b64encode(compress(data) if i == 4 else data).decode() for i, data in resources.items()
    }
    html = "".join(
        f'<script id="prototypePackResource-{i}" type="application/octet-stream">{data}</script>'
        for i, data in chunks.items()
    )
    html += f'<script id="prototypePackPayload" type="application/octet-stream">{payload}</script>'
    html += f"<script>{bootstrap}</script>"
    raw = html.encode()
    shell, parts, _, _ = portal.split_portal(raw)
    assert parts == {0: chunks[0], 1: chunks[1]}
    assert b'const cssAssets = {"0":[1]}' in shell
    assert b"__vksPortalAssetURL" in shell
    assert b'id="prototypePackResource-2"' in shell
    assert b'id="prototypePackResource-4"' in shell
    assert b'id="prototypePackResource-1"' not in shell
    assert len(shell) < 4096
    assert portal.split_portal(raw.replace(b"metrics.loaded.push", b"metrics.loaded.unshift")) is None


@pytest.mark.parametrize("stale_catalog", [False, True])
def test_hosted_prototype_reuses_both_authorized_packages_across_reloads(materials, tmp_path, monkeypatch, stale_catalog):
    web, service, owner, manager, projects = materials
    for index, (pid, aid) in enumerate(projects):
        raw = f"<title>Example {index}</title><button>Example {index}</button>".encode()
        if index == 0:
            raw += b"<!--" + b64encode(random.Random(8040).randbytes(8 * MIB)) + b"-->"
        package = test_materials.stage(service, owner, manager, pid, aid, "prototype", raw)
        test_materials.activate(service, owner, manager, pid, aid, [package])

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        opens, downloads, catalogs = [], [], []
        try:
            page = browser.new_page()
            page.add_init_script("if (window.top === window) localStorage.setItem('vks.studio.auto-associate','off')")

            def hosted_index(route):
                response = route.fetch()
                html = response.text().replace("</head>", '<meta name="vks-hosted-studio" content="1"></head>')
                route.fulfill(response=response, body=html)

            def catalog(route):
                response = route.fetch()
                catalogs.append(response.status)
                if stale_catalog and len(catalogs) == 1:
                    body = response.json()
                    body["data"]["selection_version"] -= 1
                    route.fulfill(response=response, json=body)
                else:
                    route.fulfill(response=response)

            def package_content(route):
                response = route.fetch()
                downloads.append((response.status, bool(route.request.headers.get("if-none-match"))))
                if response.status != 200:
                    route.fulfill(response=response)
                    return
                headers = {**response.headers, "x-vks-prototype-cache": "revalidate", "x-vks-prototype-encoding": "gzip"}
                headers.pop("content-length", None)
                route.fulfill(response=response, headers=headers, body=compress(response.body()))

            page.route(url + "/", hosted_index)
            page.route("**/materials/open", lambda route: opens.append(route))
            page.route("**/interactive/catalog?*", catalog)
            page.route("**/interactive/packages/*/content?*", package_content)
            pid, aid = projects[0]
            # An authorized catalog can arrive while opening the draft, but
            # package bytes must wait for the confirmed selection.
            with page.expect_response("**/interactive/catalog?*") as received:
                login(page, url, pid, aid, "&reader=standard")
            assert received.value.ok and len(opens) == 1 and not downloads
            opening = opens.pop()
            opening.fulfill(response=opening.fetch())
            page.unroute("**/materials/open")
            open_prototype_package(page)
            source = page.frame_locator('iframe[title="原 HTML 原型"]').frame_locator("#material")
            expect(source.get_by_role("button", name="Example 0")).to_be_visible()
            assert len(catalogs) == (2 if stale_catalog else 1)
            page.wait_for_function("async () => (await (await caches.open('vks-private-prototype-v1')).keys()).length === 1")

            for index in (1, 0):
                pid, aid = projects[index]
                page.goto("about:blank")
                page.goto(url + f"/#project={pid}&analysis={aid}&view=prototype")
                expect(source.get_by_role("button", name=f"Example {index}")).to_be_visible()
                page.wait_for_function("async () => (await (await caches.open('vks-private-prototype-v1')).keys()).length === 2")
            assert downloads == [(200, False), (200, False), (304, True)]
            page.get_by_role("button", name="退出登录", exact=True).click()
            expect(page.get_by_label("密码", exact=True)).to_be_visible()
            page.wait_for_function("async () => (await (await caches.open('vks-private-prototype-v1')).keys()).length === 0")
        finally:
            for route in opens:
                route.abort()
            browser.close()


def test_real_gateway_revalidates_on_api_without_transferring_bytes(materials, tmp_path):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    owner_cookie, owner_session = service.login(service.bootstrap_token)
    password = "synthetic reader password"
    user = identity.create_user(
        service, owner, {"username": "conditional-reader", "display_name": "Reader", "password": password}
    )
    reader_cookie, _ = identity.password_login(service, user["username"], password)
    small, large = material_bytes(12 * MIB), material_bytes(24 * MIB + 1)

    def install(raw, package_id=None):
        package = test_materials.stage(service, owner, manager, pid, aid, "prototype", raw, package_id=package_id)
        test_materials.activate(service, owner, manager, pid, aid, [package])
        return package

    small_package = install(small)
    frozen = manager.checkpoint(owner, pid, aid, "Old prototype", "old-prototype")
    frozen_query = {"release_id": frozen["id"]}
    package_path = f"/api/v3/projects/{pid}/interactive/packages/"
    small_path = package_path + small_package["artifact_id"] + "/content"
    upstream = []

    async def measured(scope, receive, send):
        if scope.get("path", "").startswith(package_path):
            row = [None, 0]
            upstream.append(row)

            async def count(message):
                if message["type"] == "http.response.start":
                    row[0] = message["status"]
                if message["type"] == "http.response.body":
                    row[1] += len(message.get("body", b""))
                await send(message)

            await web.app(scope, receive, count)
        else:
            await web.app(scope, receive, send)

    access = {
        "Cookie": "vks_session=" + owner_cookie,
        "X-VKS-Sites-Gateway": GATEWAY_TOKEN,
        "X-VKS-Sites-Origin": ORIGIN,
    }
    cached = {**access, "X-VKS-Prototype-Cache": "revalidate", "X-VKS-Prototype-Encoding": "gzip"}
    small_tag = f'W/"{sha256(small).hexdigest()}"'
    with live_api(measured) as api, live_gateway(api, tmp_path) as gateway:
        query = {"analysis_set_id": aid}
        initial = gateway.get(small_path, params=query, headers=cached)
        assert initial.status_code == 200, initial.text[:500]
        assert upstream[-1] == [200, len(small)]
        assert initial.headers["etag"] == small_tag
        assert initial.headers["x-vks-prototype-cache"] == "revalidate"
        assert initial.headers["x-vks-prototype-encoding"] == "gzip"
        assert initial.headers["content-type"] == "application/gzip"
        assert "content-encoding" not in initial.headers
        assert decompress(initial.content) == small
        conditional = {**cached, "If-None-Match": small_tag}
        for _ in range(3):
            unchanged = gateway.get(small_path, params=query, headers=conditional)
            assert unchanged.status_code == 304
            assert upstream[-1] == [304, 0] and unchanged.content == b""
            assert unchanged.headers["etag"] == small_tag
            assert unchanged.headers["cache-control"] == "no-store"
            assert unchanged.headers["vary"] == "X-VKS-Prototype-Encoding"
            assert unchanged.headers["content-security-policy"] == "default-src 'none'; sandbox"
            assert unchanged.headers["x-content-type-options"] == "nosniff"
            assert {"content-length", "content-range", "set-cookie"}.isdisjoint(unchanged.headers.keys())

        blocked = gateway.get(small_path, params=query, headers={**conditional, "X-VKS-Sites-Origin": "wrong"})
        assert blocked.status_code == 403 and "etag" not in blocked.headers
        assert len(upstream) == 4
        reader_headers = {**conditional, "Cookie": "vks_session=" + reader_cookie}
        switched = gateway.get(small_path, params=frozen_query, headers=reader_headers)
        assert switched.status_code == 404 and "etag" not in switched.headers
        for membership, expected in [("active", 304), ("disabled", 401)]:
            service.set_member(
                owner,
                pid,
                {"user_id": user["id"], "role": "viewer", "status": membership},
                service.get_project(owner, pid)["row_version"],
            )
            permission = gateway.get(small_path, params=frozen_query, headers=reader_headers)
            assert permission.status_code == expected
            assert permission.headers.get("etag") == (small_tag if expected == 304 else None)

        ranged = gateway.get(small_path, params=query, headers={**cached, "Range": "bytes=0-1"})
        assert ranged.status_code == 200 and ranged.content == small
        assert {"content-range", "x-vks-prototype-cache", "x-vks-prototype-encoding"}.isdisjoint(ranged.headers.keys())
        ranged_same = gateway.get(small_path, params=query, headers={**conditional, "Range": "bytes=0-1"})
        assert ranged_same.status_code == 304 and not ranged_same.content
        assert upstream[-1] == [304, 0]

        large_package = install(large, package_id=small_package["package_id"])
        large_path = package_path + large_package["artifact_id"] + "/content"
        assert gateway.get(small_path, params=query, headers=conditional).status_code == 404
        old = gateway.get(small_path, params=frozen_query, headers=conditional)
        assert old.status_code == 304 and upstream[-1] == [304, 0]
        changed = gateway.get(large_path, params=query, headers=conditional)
        assert changed.status_code == 200 and decompress(changed.content) == large
        assert upstream[-1] == [200, len(large)]
        assert "x-vks-prototype-cache" not in changed.headers
        large_tag = f'W/"{sha256(large).hexdigest()}"'
        assert changed.headers["etag"] == large_tag
        matching_large = gateway.get(large_path, params=query, headers={**cached, "If-None-Match": large_tag})
        assert matching_large.status_code == 304 and upstream[-1] == [304, 0] and not matching_large.content

        service.logout(owner_session)
        logout = gateway.get(large_path, params=query, headers={**cached, "If-None-Match": large_tag})
        assert logout.status_code == 401 and "etag" not in logout.headers


def test_only_authorized_intact_package_gets_a_validator_and_read_audit(interactive):
    web, service, owner, pid, aid, grant, package, _section, raw = interactive
    url = f"/api/v3/projects/{pid}/interactive/packages/{package}/content"
    query = {"analysis_set_id": aid}
    auth = {"Authorization": "Bearer " + grant["token"]}
    direct = web.get(url, params=query, headers=auth)
    strong = f'"{sha256(raw).hexdigest()}"'
    weak = "W/" + strong
    assert direct.status_code == 200 and direct.content == raw and direct.headers["etag"] == weak
    for value in [weak, strong, f'W/"other,one", , {strong}', "*"]:
        result = web.get(url, params=query, headers={**auth, "If-None-Match": value})
        assert result.status_code == 304 and result.content == b"" and result.headers["etag"] == weak
        assert "content-length" not in result.headers
    for value in ['W/"different"', f'"prefix,{strong[1:-1]},suffix"', f"garbage, {weak}"]:
        result = web.get(url, params=query, headers={**auth, "If-None-Match": value})
        assert result.status_code == 200 and result.content == raw

    with service.db() as db:
        artifact = db.get(Artifact, package)
        original = service.data_dir / "objects" / artifact.object_key
    conditional = {**auth, "If-None-Match": weak}
    for corrupted in [raw[:-1], b"x" + raw[1:], None]:
        if corrupted is None:
            original.unlink()
        else:
            original.write_bytes(corrupted)
        result = web.get(url, params=query, headers=conditional)
        assert result.status_code == 409 and result.json()["error"]["code"] == "VKS_INTEGRITY_ERROR"
        assert "etag" not in result.headers

    original.write_bytes(raw)
    with service.db() as db:
        private = db.scalar(
            select(Artifact).where(Artifact.project_id == pid, Artifact.relative_path == "offline/prototype.json")
        )
        private.sensitivity = "confidential"
    hidden = web.get(url, params=query, headers=conditional)
    assert hidden.status_code == 404 and "etag" not in hidden.headers
    service.revoke_token(owner, pid, grant["id"])
    denied = web.get(url, params=query, headers=conditional)
    assert denied.status_code == 401 and "etag" not in denied.headers

    with service.db() as db:
        audits = list(
            db.scalars(select(Audit).where(Audit.action == "interactive.package.read", Audit.resource_id == package))
        )
    assert len(audits) == 8 and all(audit.outcome == "succeeded" for audit in audits)
