from io import BytesIO
from zipfile import ZipFile

from vks_api import material_site
from vks_api.object_store import ObjectCatalog
from vks_api.versioning.object_links import dependency_edges
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials
from tests.versioning.test_version_api import data

materials = test_materials.materials


def site(text):
    content = BytesIO()
    with ZipFile(content, "w") as archive:
        archive.writestr("资源/行为.js", "document.querySelector('button').disabled = false;")
        archive.writestr("页.html", '<h1>内容</h1><a href="index.html">返回</a>')
        archive.writestr(
            "index.html",
            f'<title>{text}</title><button>{text}</button><a href="页.html">详情</a><script src="资源/行为.js"></script>',
        )
    return content.getvalue()


def test_exact_file_inventory_is_shared_and_read_by_version(materials, monkeypatch):
    web, service, actor, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    versions = VersionService(service)
    old = test_materials.stage(service, actor, manager, pid, aid, "prototype", site("旧版"), filename="验证.zip")
    test_materials.activate(service, actor, manager, pid, aid, [old])
    before = versions.context(actor, pid)
    prepare = service.objects.prepare

    def skip_unchanged(source, **options):
        position = source.tell()
        assert source.read() != b"document.querySelector('button').disabled = false;"
        source.seek(position)
        return prepare(source, **options)

    monkeypatch.setattr(service.objects, "prepare", skip_unchanged)
    render = material_site.site_html

    def render_before_publication(*args, **kwargs):
        assert service.objects.current.get() is None
        return render(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(material_site, "site_html", render_before_publication)
        newer = test_materials.stage(
            service, actor, manager, pid, aid, "prototype", site("新版"), old["package_id"], filename="验证.zip"
        )
    test_materials.activate(service, actor, manager, pid, aid, [newer])
    after = versions.context(actor, pid)
    base = f"/api/v5/projects/{pid}/prototypes"

    def token(scopes):
        return {
            "Authorization": "Bearer "
            + service.create_token(actor, pid, {"name": "合成原型验收", "scopes": scopes})["token"],
        }

    headers = token(["knowledge:read", "source:read", "trace:read"])
    content_url = f"{base}/{old['artifact_id']}/content?commit_id={before['commit_id']}"
    content = web.get(content_url, headers=headers)
    assert content.status_code == 200
    conditional = web.get(content_url, headers={**headers, "If-None-Match": content.headers["etag"]})
    assert conditional.status_code == 304 and conditional.content == b""
    assert web.get(content_url, headers={"If-None-Match": content.headers["etag"]}).status_code == 401

    def inventory(package, revision, then=headers):
        url = f"{base}/{package['artifact_id']}/files?commit_id={revision['commit_id']}"
        return web.get(url, headers=then)

    left = data(inventory(old, before))
    right = data(inventory(newer, after))
    assert left["availability"] == right["availability"] == "available"
    assert left["entry"] == "index.html"
    originals = {item["path"]: item for item in left["items"]}
    current = {item["path"]: item for item in right["items"]}
    assert originals["index.html"]["dependencies"] == ["资源/行为.js", "页.html"]
    assert [path for path in originals if originals[path]["sha256"] != current[path]["sha256"]] == ["index.html"]
    shared = originals["资源/行为.js"]["sha256"]
    with service.db() as session:
        assert session.get(ObjectCatalog, shared).state == "available"
        assert len({parent for parent, child in dependency_edges(session) if child == shared}) == 2

    path = f"{base}/{old['artifact_id']}/file"
    params = {"commit_id": before["commit_id"], "path": "index.html"}
    original = web.get(path, headers=headers, params=params)
    assert original.status_code == 200 and b"<title>" in original.content and "旧版" in original.content.decode()
    assert original.headers["content-disposition"].startswith("attachment;")
    assert web.get(path, headers=headers, params={**params, "path": "../index.html"}).status_code == 404
    assert inventory(old, before, token(["knowledge:read"])).status_code == 403
    assert inventory(old, after).status_code == 404
    runtime = web.get(
        f"{base}/{old['artifact_id']}/content", headers=headers, params={"commit_id": before["commit_id"]}
    )
    assert runtime.status_code == 200 and b"vks-site" in runtime.content
    assert runtime.headers["etag"] == f'W/"{old["sha256"]}"'

    monkeypatch.setattr(material_site, "SITE_RENDERER", "test-next-renderer")
    legacy_runtime = web.get(
        f"{base}/{old['artifact_id']}/content", headers=headers, params={"commit_id": before["commit_id"]}
    )
    assert legacy_runtime.status_code == 200 and legacy_runtime.content == runtime.content

    from vks_api.models import Artifact

    named = versions.save_named(
        actor, pid, {"name": "固定公开原型", "commit_id": before["commit_id"]},
        after["workspace_generation"], "public-prototype",
    )
    reader = token(["knowledge:read"])
    scope = {"release_id": named["release_id"], "path": "index.html"}
    assert web.get(path, headers=reader, params=scope).content == original.content
    with service.db() as session:
        artifact = session.get(Artifact, old["artifact_id"])
        artifact.metadata_json = {**artifact.metadata_json, "requires_trace_read": True}
    assert web.get(path, headers=reader, params=scope).status_code == 404


def test_recognized_offline_container_exposes_routed_files_without_changing_runtime(materials):
    import json
    from base64 import b64encode
    from gzip import compress

    web, service, actor, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    html = '<title>内嵌页面</title><link rel="stylesheet" href="/assets/样式.css">'
    css = b"body { color: #161616; }"
    packed = {
        "routeMap": {"/entry": "页面.html"},
        "pages": {"页面.html": {"title": "内嵌页面", "html": html}},
        "resources": ["data:text/css;base64," + b64encode(css).decode().replace("=", "%3D"), {"unknown": "preserve in wrapper"}],
        "repoAssets": {"assets/样式.css": 0, "other.bin": 1},
    }
    wrapper = (
        b'<title>Prototype</title><script id="prototypePackPayload" type="application/octet-stream">'
        + b64encode(compress(json.dumps(packed).encode()))
        + b"</script>"
    )
    package = test_materials.stage(service, actor, manager, pid, aid, "prototype", wrapper, filename="离线.html")
    test_materials.activate(service, actor, manager, pid, aid, [package])
    commit = VersionService(service).context(actor, pid)["commit_id"]
    token = service.create_token(
        actor,
        pid,
        {
            "name": "离线容器验收",
            "scopes": ["knowledge:read", "source:read", "trace:read"],
        },
    )["token"]
    headers = {"Authorization": f"Bearer {token}"}
    base = f"/api/v5/projects/{pid}/prototypes/{package['artifact_id']}"
    files = data(web.get(f"{base}/files", headers=headers, params={"commit_id": commit}))
    by_path = {row["path"]: row for row in files["items"]}
    embedded_css = "离线.html!/assets/样式.css"
    assert files["unresolved_assets"] == 1
    assert set(by_path) == {"离线.html", "离线.html!/页面.html", embedded_css}
    assert by_path["离线.html!/页面.html"]["dependencies"] == [embedded_css]
    response = web.get(f"{base}/file", headers=headers, params={"commit_id": commit, "path": embedded_css})
    assert response.status_code == 200 and response.content == css
    runtime = web.get(f"{base}/content", headers=headers, params={"commit_id": commit})
    assert runtime.status_code == 200 and runtime.content == wrapper
