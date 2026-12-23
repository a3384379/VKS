from io import BytesIO
from zipfile import ZipFile

import pytest
from sqlalchemy import select
from vks_api.material_sync import MaterialSync, SyncCommand, SyncDelta, SyncManifest, SyncUpdate
from vks_api.models import Artifact, Entity, Revision, Selection
from vks_api.service import DomainError, sha

from tests.interactive import test_materials
from tests.prototype.test_v3_workflow import _upload

materials = test_materials.materials


def file(path, body):
    return dict(path=path, size=len(body), digest=sha(body))


def test_partial_sync_and_paired_device(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        for n in range(251):
            archive.writestr(f"docs/{n}.md", f"# Title {n}\n\nOriginal")
        archive.writestr("image.png", b"picture")
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", data.getvalue(), filename="docs.zip")
    test_materials.activate(service, owner, manager, pid, aid, [item])

    def read():
        with service.db() as s:
            return {r.entity_id: r.id for r in s.scalars(select(Revision).join(
                Selection, Selection.entity_revision_id == Revision.id).join(Entity, Entity.id == Revision.entity_id)
                .where(Selection.analysis_set_id == aid, Entity.type == "document"))}

    original = read()
    assert len(original) == 251
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        row = sync.save(SyncUpdate(analysis_set_id=aid, package_id=item["package_id"],
                                   settings={"name": "Office", "automatic": True, "schedule": "interval"}))
        scope = dict(analysis_set_id=aid, source_id=row["id"])
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        connect = SyncCommand(**scope, action="connect", label="Device", code=code, device="a"*32)
        sync.command(connect)
        with pytest.raises(DomainError):
            sync.command(connect)
        existing = sync.source(row["id"])
        existing.state = {**existing.state, "_handoff": {"digest": "expired"}}
        before = (existing.device, existing.settings.copy(), existing.baseline.copy(), list(existing.history))
        assert "_handoff" not in sync.listing()["sources"][0]["state"]
        reply = sync.command(SyncCommand(**scope, action="heartbeat", device=connect.device))
        assert "_handoff" not in reply["state"] and "_handoff" not in existing.state
        assert before == (existing.device, existing.settings, existing.baseline, existing.history)
    scope["device"] = connect.device
    path = "docs/2.md"
    raw = b"# Title 2\n\nModified"
    manifest = dict(**scope, files=[file(path, raw), file("docs/1.md", b"# Title 1\n\nOriginal")])
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        source = sync.source(row["id"])
        plan = sync.preview(source, SyncManifest(**manifest))
        assert [c["path"] for c in plan["changes"]] == [path]
        assert len(plan["retained"]) == 250
        for bad in ("../file.md", "build/a.md", ".env.md"):
            with pytest.raises(DomainError):
                sync.preview(source, SyncManifest(**scope, files=[file(bad, raw)]))
    upload = _upload(service, owner, pid, raw, "2.md")
    delta = SyncDelta(**manifest, uploads={path: upload}, version=plan["version"])
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        source = sync.source(row["id"])
        with pytest.raises(DomainError):
            sync.apply(source, delta.model_copy(update={"automatic": True}))
        assert sync.apply(source, delta)["bytes"] == len(raw)
    updated = read()
    assert original.keys() == updated.keys()
    assert len(original.items() - updated.items()) == 1
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        source = sync.source(row["id"])
        assert not sync.preview(source, SyncManifest(**manifest))["changes"]
        with pytest.raises(DomainError):
            sync.apply(source, delta)
        sync.command(SyncCommand(**scope, action="pause"))
        with pytest.raises(DomainError):
            sync.preview(source, SyncManifest(**manifest))
        sync.command(SyncCommand(**scope, action="disconnect"))
        with pytest.raises(DomainError):
            sync.command(SyncCommand(**scope, action="heartbeat"))


def test_two_sources_stale_preview_replay_and_keep_other_editor(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Test")
    test_materials.activate(service, owner, manager, pid, aid, [item])
    path = "guide.md"
    raw = b"# Other"
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        a, b = [sync.save(SyncUpdate(analysis_set_id=aid, package_id=item["package_id"],
                                    settings={"name": name}))["id"] for name in ("A", "B")]
        scope = dict(analysis_set_id=aid, source_id=a)
        same = dict(**scope, files=[file(path, b"# Test")])
        v = sync.preview(sync.source(a), SyncManifest(**same))
        sync.apply(sync.source(a), SyncDelta(**same, uploads={}, version=v["version"]))
        proposal = dict(**scope, files=[file(path, b"# Mine")])
        stale = sync.preview(sync.source(a), SyncManifest(**proposal))
        other = dict(analysis_set_id=aid, source_id=b, files=[file(path, raw), file("new.md", b"# New")])
        before = sync.preview(sync.source(b), SyncManifest(**other))
        other_pid, other_aid = projects[1]
        with pytest.raises(DomainError):
            MaterialSync(service, s, owner, other_pid, other_aid).source(a)
    art = _upload(service, owner, pid, raw, path)
    extra = _upload(service, owner, pid, b"# New", "new.md")
    for _ in range(2):
        with service.db() as s:
            sync = MaterialSync(service, s, owner, pid, aid)
            source = sync.source(b)
            delta = SyncDelta(**other, uploads={path: art, "new.md": extra}, version=before["version"])
            service.idem(s, owner, pid, "material.sync."+b, "repeat", delta.model_dump(), lambda: sync.apply(source, delta))
            assert len(source.history) == 1
            assert (source.history[0]["added"], source.history[0]["modified"]) == (1, 1)
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        row = sync.source(a)
        with pytest.raises(DomainError):
            sync.apply(row, SyncDelta(**proposal, uploads={}, version=stale["version"]))
        new = sync.preview(row, SyncManifest(**proposal))
        assert new["changes"][0]["action"] == "conflict"
        sync.apply(row, SyncDelta(**proposal, uploads={}, keep=[path], version=new["version"]))
        assert not sync.preview(row, SyncManifest(**proposal))["changes"]
        files, _, _ = sync.snapshot(sync.packages[item["package_id"]])
        assert files[path] == raw


def test_paired_source_wins_without_overwriting_draft_only_edits(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Guide\n\nOriginal")
    test_materials.activate(service, owner, manager, pid, aid, [item])
    path = "guide.md"

    def edit(text):
        doc = test_materials.selected(service, owner, pid, aid)["documents"][0]
        service.save_document(owner, doc["id"], dict(analysis_set_id=aid, base_revision_id=doc["revision_id"],
                                                     markdown=text, locked_section_ids=[]), "1")

    def session(db):
        return MaterialSync(service, db, owner, pid, aid)

    edit("# Guide\n\nEdited A")
    with service.db() as db:
        sync = session(db)
        sid = sync.save(SyncUpdate(analysis_set_id=aid, package_id=item["package_id"], settings={"name": "A"}))["id"]
        scope = dict(analysis_set_id=aid, source_id=sid)
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        scope["device"] = "d" * 32
        sync.command(SyncCommand(**scope, action="connect", label="Office", code=code, source_wins=True))

    for raw in [b"# Guide\n\nOriginal", b"# Guide\n\nSource B"]:
        upload = _upload(service, owner, pid, raw, path)
        manifest = SyncManifest(**scope, files=[file(path, raw)])
        with service.db() as db:
            sync = session(db)
            row = sync.source(sid)
            preview = sync.preview(row, manifest)
            assert [c["action"] for c in preview["changes"]] == ["conflict"]
            sync.command(SyncCommand(**scope, action="schedule", timing=dict(schedule="daily", daily="17:42", minutes=10)))
            delta = SyncDelta(**manifest.model_dump(), uploads={path: upload}, version=preview["version"], automatic=True)
            with pytest.raises(DomainError):
                sync.apply(row, delta.model_copy(update={"device": ""}))
            result = sync.apply(row, delta)
            assert result["count"] == result["resolved"] == 1
        with service.db() as db:
            sync = session(db)
            row = sync.source(sid)
            assert sync.snapshot(sync.packages[row.package_id])[0][path] == raw
            assert row.settings["daily"] == "17:42"
            assert not sync.preview(row, manifest)["changes"]
        if raw.endswith(b"Original"):
            edit("# Guide\n\nEdited B")
            with service.db() as db:
                sync = session(db)
                assert not sync.preview(sync.source(sid), manifest)["changes"]


def test_switch_directory_to_single_handbook_and_resume_upload(materials):
    from tests.interactive.test_native_documents import source_handbook

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    original = source_handbook()
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", original, filename="book.html")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    device = "h" * 32
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        sid = sync.save(SyncUpdate(analysis_set_id=aid, package_id=package["package_id"], settings={"name": "Book"}))["id"]
        scope = dict(analysis_set_id=aid, source_id=sid)

        def connect(key, label, handbook):
            code = sync.command(SyncCommand(**scope, action="pair"))["code"]
            sync.command(SyncCommand(**scope, action="connect", label=label, code=code, device=key,
                                     handbook=handbook, source_wins=True))

        connect("d" * 32, "Docs", False)
        sync.command(SyncCommand(**scope, action="pause"))
        connect(device, "book.html", True)
        assert not sync.source(sid).state["paused"]
    raw = original + b"\n<!-- new reader -->"
    upload = _upload(service, owner, pid, raw, "book.html")

    def manifest(content):
        return SyncManifest(**scope, device=device, files=[file("book.html", content)])

    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        row = sync.source(sid)
        for invalid in [manifest(raw).model_copy(update={"device": "d"*32}),
                        SyncManifest(**scope, device=device, files=[file("a.md", raw)]),
                        SyncManifest(**scope, device=device, files=[file("book.html", raw),file("x.html", raw)])]:
            with pytest.raises(DomainError):
                sync.preview(row, invalid)
        assert sync.preview(row, manifest(original))["changes"] == []
        preview = sync.preview(row, manifest(raw))
        assert preview["uploads"] == {"book.html": upload}
        request = SyncDelta(**manifest(raw).model_dump(), uploads=preview["uploads"],
                            version=preview["version"], automatic=True)
        receipt = sync.apply(row, request)
        assert receipt["count"] == 1
        assert (receipt["added"], receipt["modified"]) == (0, 0)
    from vks_api.material_workspace import MaterialWorkspace
    current = MaterialWorkspace(service).current(owner, pid, aid, 50, "", "active", "", "documents")
    active = next(p for p in current["packages"] if p["id"] == package["package_id"])
    assert active["sync"]["source_id"] == sid
    assert active["revision"]["sha256"] == sha(raw)
    assert active["sync"]["applied_revision"] == receipt["revision_id"] == active["active_revision_id"]
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        assert not sync.preview(sync.source(sid), manifest(raw))["changes"]
        assert len(sync.snapshot(sync.packages[package["package_id"]])[0]) == 2
        sync.command(SyncCommand(**scope, action="disconnect", device=device))
        with pytest.raises(DomainError):
            sync.preview(sync.source(sid), manifest(raw))


def test_prototype_sync_keeps_document_and_binding_and_rejects_handbook(materials):
    from vks_api.interactive import InteractiveKnowledgeService
    from tests.interactive.test_native_documents import source_handbook

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    proto, docs = test_materials.install(service, owner, manager, pid, aid)
    test_materials.bind(service, owner, pid, aid, proto)
    original = test_materials.selected(service, owner, pid, aid)["documents"]
    name = "controls.html"
    raw = '<title>新版</title><button id="add">新增收费项</button>'.encode()
    device = "p" * 32
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        assert {p["id"]: p["kind"] for p in sync.listing()["packages"]} == {
            proto["package_id"]: "prototype", docs["package_id"]: "documents"
        }
        sid = sync.save(SyncUpdate(analysis_set_id=aid, package_id=proto["package_id"],
                                   settings={"name": "Demo", "batch_mb": 1, "html_mb": 48}))["id"]
        scope = dict(analysis_set_id=aid, source_id=sid)
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        connect = SyncCommand(**scope, action="connect", label=name, code=code, device=device, source_wins=True)
        with pytest.raises(DomainError):
            sync.command(connect.model_copy(update={"handbook": True}))
        sync.command(connect.model_copy(update={"prototype": True}))
        row = sync.source(sid)
        with pytest.raises(DomainError):
            sync.preview(row, SyncManifest(**scope, files=[file("a.md", raw)]))
        scope["device"] = device
        for size in (33, 48, 49):
            manifest = SyncManifest(**scope, files=[{**file(name, raw), "size": size * 1048576}])
            if size <= 48:
                assert len(sync.preview(row, manifest)["changes"]) == 1
            else:
                with pytest.raises(DomainError) as exc:
                    sync.preview(row, manifest)
                assert exc.value.status == 413

    def apply(content):
        artifact = _upload(service, owner, pid, content, name)
        with service.db() as db:
            sync = MaterialSync(service, db, owner, pid, aid)
            row = sync.source(sid)
            manifest = SyncManifest(**scope, files=[file(name, content)])
            plan = sync.preview(row, manifest)
            return sync.apply(row, SyncDelta(**manifest.model_dump(), uploads={name: artifact},
                                             version=plan["version"], automatic=True))

    with pytest.raises(DomainError, match="类型与目标不符"):
        apply(source_handbook())
    assert apply(raw)["count"] == 1
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        assert sync.packages[proto["package_id"]].id != proto["revision_id"]
        assert sync.packages[docs["package_id"]].id == docs["revision_id"]
        assert not sync.preview(sync.source(sid), SyncManifest(**scope, files=[file(name, raw)]))["changes"]
    assert test_materials.selected(service, owner, pid, aid)["documents"] == original
    bindings = InteractiveKnowledgeService(service).bindings(owner, pid, aid)
    assert len(bindings) == 1 and bindings[0]["summary"] == "必须保留的人工说明"
    assert bindings[0]["target"]["selector"] == "#add"


def test_single_html_document_uses_original_path_with_legacy_settings(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    doc = test_materials.stage(service, owner, manager, pid, aid, "documents",
                               "<article><h1>Guide</h1>Before</article>", filename="a.html")
    test_materials.activate(service, owner, manager, pid, aid, [doc])
    content = b"<article><h1>Guide</h1>After</article>"
    artifact = _upload(service, owner, pid, content, "b.html")
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        sid = sync.save(SyncUpdate(analysis_set_id=aid, package_id=doc["package_id"],
                                   settings={"name": "Single"}))["id"]
        row = sync.source(sid)
        row.settings = {k: v for k, v in row.settings.items() if k != "html_mb"}
        assert sync.listing()["sources"][0]["settings"]["html_mb"] == 80
        scope = dict(analysis_set_id=aid, source_id=sid)
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        scope["device"] = "x" * 32
        sync.command(SyncCommand(**scope, action="connect", label="b.html", code=code,
                                 handbook=True, source_wins=True))
        manifest = SyncManifest(**scope, files=[file("b.html", content)])
        plan = sync.preview(row, manifest)
        assert sync.apply(row, SyncDelta(**manifest.model_dump(), uploads={"b.html": artifact},
                          version=plan["version"], automatic=True))["count"] == 1
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        files = sync.snapshot(sync.packages[doc["package_id"]])[0]
        assert list(files) == ["a.html"] and b"After" in files["a.html"]


def test_sync_only_reuses_identical_portal_pages_and_shared_resources(monkeypatch):
    from base64 import b64encode
    from gzip import compress
    from json import dumps

    from packages.analyzers import offline_prototype
    from vks_api.material_sync import unchanged_portal_routes

    def portal(second="Search", dependency="v1"):
        data = {"pages": {"one.html": {"title": "One", "html": "<main>One</main>"},
                          "two.html": {"title": "Two", "html": f"<main>{second}</main>"}},
                "resources": [], "repoAssets": {}, "routeMap": {"/one": "one.html", "/two": "two.html"}}
        block = b64encode(compress(dumps(data).encode()))
        return (b'<html><script id="prototypePackPayload" type="application/octet-stream">' + block
                + b'</script><script>' + dependency.encode() + b'</script></html>')

    raw = portal()
    assert unchanged_portal_routes(raw, raw + b"\n<!-- new export -->") == {None}
    assert unchanged_portal_routes(raw, portal("Changed")) == {"/one.html"}
    assert not unchanged_portal_routes(raw, portal(dependency="v2"))
    # The compressed package isn't a single extracted member. The generic
    # importer must still enforce its own limit on original.html.
    monkeypatch.setattr(offline_prototype, "MAX_FILE_BYTES", 32)
    assert unchanged_portal_routes(raw, portal("Another")) == {"/one.html"}
    with pytest.raises(offline_prototype.BundleError):
        offline_prototype.offline_bundle(raw, "test", "test")


def test_resumable_transfer_scoped_replay_and_digest(materials):
    from gzip import compress
    from tests.interactive.test_material_workspace import token
    from vks_api.upload_parts import PART_LIMIT

    web, service, owner, _, projects = materials
    pid, _ = projects[0]
    other, _ = projects[1]
    headers = token(service, owner, pid)
    uploader = service.authenticate(headers["Authorization"].split()[-1], "token")
    prefix = f"/api/v1/projects/{pid}/upload-sessions?resumable=true"
    raw = b"# Handbook" + b" " * PART_LIMIT + b"last"
    payload = dict(filename="manual.html", size_bytes=len(raw), sha256=sha(raw), media_type="text/html")

    def start():
        response = web.post(prefix, json=payload, headers=headers)
        assert response.status_code == 201
        return response.json()["data"]

    first = start()
    url = first["upload_url"]
    assert first["part_limit"] == PART_LIMIT and first["received_bytes"] == 0
    chunk = compress(raw[:PART_LIMIT])
    assert web.put(url + "?offset=1", content=b"a", headers=headers).status_code == 409
    assert web.put(url + "?offset=0&compressed=true", content=compress(raw), headers=headers).status_code == 422
    assert web.put(url + "?offset=0", content=raw, headers=headers).status_code == 413
    wrong = url.replace(pid, other)
    assert web.put(wrong + "?offset=0", content=b"x", headers=token(service, owner, other)).status_code == 404
    for _ in range(2):
        result = web.put(url + "?offset=0&compressed=true", content=chunk, headers=headers)
        assert result.json()["data"] == {"received_bytes": PART_LIMIT, "complete": False}
    assert web.put(url + "?offset=0", content=b"x", headers=headers).status_code == 409
    with service.db() as db, pytest.raises(DomainError):
        service._upload_data(db, uploader, pid, first["artifact_id"])
    resumed = start()
    assert resumed["upload_url"] == url and resumed["received_bytes"] == PART_LIMIT
    final = raw[PART_LIMIT:]
    for _ in range(2):
        result = web.put(url + f"?offset={PART_LIMIT}", content=final, headers=headers)
        assert result.json()["data"]["complete"]
    with service.db() as db:
        assert service._upload_data(db, uploader, pid, first["artifact_id"])[0] == raw
    next_url = start()["upload_url"]
    assert web.put(next_url + "?offset=0", content=raw[:PART_LIMIT], headers=headers).is_success
    assert web.put(next_url + f"?offset={PART_LIMIT}", content=b"x"*len(final), headers=headers).status_code == 422
    assert not list((service.data_dir / "upload-parts").glob("*.part"))


def test_site_two_parts_arriving_out_of_order_keep_contiguous_resume(materials, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from tests.interactive.test_material_workspace import token
    from vks_api import upload_parts

    web, service, owner, _, projects = materials
    pid, _ = projects[0]
    headers = token(service, owner, pid)
    raw = b"head" + b"middle" + b"last"
    payload = dict(filename="manual.html", sha256=sha(raw), size_bytes=len(raw), media_type="text/html")

    def start():
        return web.post(f"/api/v1/projects/{pid}/upload-sessions?resumable=true",
                        json=payload, headers=headers).json()["data"]

    session = start()
    assert session["part_window"] == 2
    url = session["upload_url"]
    assert web.put(url + "?offset=4&previous_offset=4", content=b"middle", headers=headers).status_code == 422
    waiting = threading.Event()
    original = upload_parts.put_part

    def observe(*args):
        try:
            return original(*args)
        except upload_parts._PendingPrefix:
            waiting.set()
            raise

    monkeypatch.setattr(upload_parts, "put_part", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        second = pool.submit(web.put, url + "?offset=4&previous_offset=0", content=b"middle", headers=headers)
        assert waiting.wait(2)
        # No gap on disk, no write lock held, no unverified advancement.
        assert not list((service.data_dir / "upload-parts").glob("*.part"))
        assert web.put(url + "?offset=0", content=b"head", headers=headers).json()["data"]["received_bytes"] == 4
        assert second.result(timeout=3).json()["data"] == {"complete": False, "received_bytes": 10}
    resumed = start()
    assert resumed["received_bytes"] == 10 and resumed["upload_url"] == url
    assert web.put(url + "?offset=10", content=b"last", headers=headers).json()["data"]["complete"]


def test_handbook_delta_preserves_reader_rejects_stale_or_bad_members(materials):
    from tests.interactive.test_native_documents import source_handbook

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    original = source_handbook()
    pkg = test_materials.stage(service, owner, manager, pid, aid, "documents", original, filename="manual.html")
    test_materials.activate(service, owner, manager, pid, aid, [pkg])
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        sid = sync.save(SyncUpdate(analysis_set_id=aid, package_id=pkg["package_id"], settings={"name": "doc"}))["id"]
        scope = dict(analysis_set_id=aid, source_id=sid)
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        scope.update(device="A"*32)
        sync.command(SyncCommand(**scope, action="connect", code=code, label="manual.html", handbook=True, source_wins=True))
        row = sync.source(sid)
        initial = SyncManifest(**scope, files=[file("manual.html", original)])
        version = sync.preview(row, initial)["version"]
        sync.apply(row, SyncDelta(**initial.model_dump(), automatic=True, version=version, uploads={}))
        before = sync.snapshot(sync.packages[pkg["package_id"]])[0]
    a, b = sorted(before)
    new = b"# Changed\n\nOne new rule."
    outer = file("manual.html", original+b"<!--fresh-->")
    request = SyncManifest(**scope, files=[outer], members=[file(a, new), file(b, before[b])])
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        row = sync.source(sid)
        plan = sync.preview(row, request)
        assert [change["path"] for change in plan["changes"]] == [a]
        for invalid in (dict(device=""), dict(device="b"*32), dict(members=request.members * 2),
                        dict(members=[request.members[0].model_copy(update={"path":"handbook/../odd.md"})])):
            with pytest.raises(DomainError):
                sync.preview(row, request.model_copy(update=invalid))
    for bad in (b"VKS1" + new[:-1], b"VKS1" + new + b"extra", b"VKS1" + b"X"*len(new)):
        upload = _upload(service, owner, pid, bad, "handbook-changes.bin")
        with pytest.raises(DomainError), service.db() as db:
            sync = MaterialSync(service, db, owner, pid, aid)
            sync.apply(sync.source(sid), SyncDelta(**request.model_dump(), automatic=True, version=plan["version"],
                                                  uploads={}, member_upload=upload))
    upload = _upload(service, owner, pid, b"VKS1" + new, "handbook-changes.bin")
    delta = SyncDelta(**request.model_dump(), automatic=True, version=plan["version"], uploads={}, member_upload=upload)
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        row = sync.source(sid)
        sync.command(SyncCommand(**scope, action="pause"))
        with pytest.raises(DomainError):
            sync.apply(row, delta)
        sync.command(SyncCommand(**scope, action="resume"))
        receipt = sync.apply(row, delta)
        assert (row.history[0]["added"], row.history[0]["modified"]) == (0, 1)
        assert receipt["mode"] == "documents" and receipt["bytes"] == len(new) and row.state["original_pending"]
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        row = sync.source(sid)
        package = sync.packages[pkg["package_id"]]
        assert sync.snapshot(package)[0] == {a:new, b:before[b]}
        assert service.read_artifact(db.get(Artifact, package.artifact_id), session=db) == original
        assert not sync.preview(row, SyncManifest(**scope, files=[outer]))["changes"]
        assert sync.preview(row, initial)["changes"]  # A revert to the old reader still needs a comparison.
        with pytest.raises(DomainError):
            sync.apply(row, delta)
        sync.command(SyncCommand(**scope, action="original"))
        assert not sync.preview(row, SyncManifest(**scope, files=[outer]))["compare_members"]


def test_handbook_capacity_keeps_legacy_grant_and_schedule(materials):
    from tests.interactive.test_native_documents import source_handbook

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    raw = source_handbook()
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", raw, filename="book.html")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        target = {"analysis_set_id": aid, "package_id": package["package_id"]}
        settings = {"name": "Book", "schedule": "daily", "daily": "11:30", "automatic": True}
        sid = sync.save(SyncUpdate(**target, settings=settings))["id"]
        scope = {"analysis_set_id": aid, "source_id": sid}
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        device = "h" * 32
        sync.command(SyncCommand(**scope, action="connect", code=code, device=device,
                                 label="book.html", handbook=True, source_wins=True))
        row = sync.source(sid)
        grant = row.device
        initial = SyncManifest(**scope, device=device, files=[file("book.html", raw)])
        version = sync.preview(row, initial)["version"]
        sync.apply(row, SyncDelta(**initial.model_dump(), automatic=True, version=version, uploads={}))
        previous = (row.baseline.copy(), row.history.copy())
        manifest = SyncManifest(**scope, device=device,
                                files=[{**file("book.html", raw+b" "), "size": 81 * 1048576}])
        for limit in (None, 80, 48):
            row.settings = {**settings, **({"html_mb": limit} if limit else {})}
            if limit == 48:
                with pytest.raises(DomainError, match="48 MiB"):
                    sync.preview(row, manifest)
                sync.save(SyncUpdate(**target, source_id=sid, settings=settings))
            reply = sync.command(SyncCommand(**scope, action="heartbeat", device=device))
            assert reply["timing"]["daily"] == "11:30" and reply["html_mb"] == 80
            assert sync.preview(row, manifest)["compare_members"]
            assert row.device == grant and (row.baseline, row.history) == previous
        sync.save(SyncUpdate(**target, source_id=sid, settings={**settings, "recursive": False}))
        assert not row.device


def test_directory_only_sync_and_path_move(materials):
    from tests.interactive.test_native_documents import source_handbook
    from vks_api.material_sync import ROOT

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    original = source_handbook()
    pkg = test_materials.stage(service, owner, manager, pid, aid, "documents", original, filename="manual.html")
    test_materials.activate(service, owner, manager, pid, aid, [pkg])
    key = pkg["package_id"]
    with service.db() as db:
        sync = MaterialSync(service, db, owner, pid, aid)
        sid = sync.save(SyncUpdate(analysis_set_id=aid, package_id=key, settings={"name": "manual"}))["id"]
        scope = dict(analysis_set_id=aid, source_id=sid)
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        scope.update(device="X"*32)
        sync.command(SyncCommand(**scope, action="connect", code=code, label="manual.html", handbook=True, source_wins=True))
        row = sync.source(sid)
        initial = SyncManifest(**scope, files=[file("manual.html", original)])
        sync.apply(row, SyncDelta(**initial.model_dump(), automatic=True,
                                  version=sync.preview(row, initial)["version"], uploads={}))
        files = sync.snapshot(sync.packages[key])[0]
        a, b = sorted(files)

    def apply(n, entries, body=None):
        request = SyncManifest(**scope, files=[file("manual.html", original+bytes([n]))], members=entries)
        upload = _upload(service, owner, pid, b"VKS1"+body, "changes.bin") if body else None
        with service.db() as db:
            sync = MaterialSync(service, db, owner, pid, aid)
            row = sync.source(sid)
            plan = sync.preview(row, request)
            assert len(plan["changes"]) == int(body is not None)
            result = sync.apply(row, SyncDelta(**request.model_dump(), automatic=True,
                                version=plan["version"], uploads={}, member_upload=upload))
            assert result["navigation_updated"]
            current = db.get(Revision, result["revision_id"]).metadata_json[ROOT]
            return current["document_navigation"]["categories"], {
                db.get(Revision, rid).entity_id: rid for rid in current["members"]
            }

    def entry(path, raw, category, group=1):
        return dict(**file(path, raw), group=group, category=category)

    body = b"# New topic\n\nExample."
    _, ids = apply(1, [entry(a, body, "First"), entry(b, files[b], "Other", 2)], body)
    cats, updated = apply(2, [entry(b, files[b], "Combined"), entry(a, body, "Combined")])
    assert cats == [dict(name="Combined", paths=[b, a], flat=True)] and updated == ids
    cats, same = apply(3, [entry(b, files[b], "Combined"), entry(a, body, "", 0)])
    assert cats == [dict(name="Combined", paths=[b], flat=True)] and same == ids
    cats, same = apply(4, [entry(b, files[b], "", 0), entry(a, body, "", 0)])
    assert cats == [] and same == ids
    moved = "handbook/other/renamed.md"
    cats, final = apply(5, [entry(moved, body, "Moved"), entry(b, files[b], "Other", 2)], body)
    assert cats[0]["paths"] == [moved] and final.keys() == ids.keys()


def test_directory_fallback_is_conservative():
    from vks_api.handbook_navigation import merge_directory, moved_members

    a, b, c = ["book/docs/" + path for path in ("a.md", "b.md", "c.md")]
    prior = dict(order=[a, b], categories=[dict(name="A", paths=[a]), dict(name="B", paths=[b])])
    assert merge_directory(prior, [a,b,c])["categories"] == prior["categories"]
    assert merge_directory(prior, [a,c])["categories"][0]["paths"] == [a,c]
    digest = sha(b"same")
    assert not moved_members({a:digest, b:digest}, {a:b"same", b:b"same"}, {c:digest})
    assert not moved_members({a:digest}, {a:b"edited"}, {c:digest})


def test_retired_device_requires_browser_grant_and_preserves_plan(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    routes = {r.path for r in web.app.routes}
    assert not any(path.startswith("/api/v3/collector") or path.endswith(("/sync/pair-code", "/sync/resident"))
                   for path in routes)
    item = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Test")
    test_materials.activate(service, owner, manager, pid, aid, [item])
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        source = sync.save(SyncUpdate(analysis_set_id=aid, package_id=item["package_id"],
                                     settings={"name": "Office", "schedule": "daily", "daily": "09:00"}))
        scope = dict(analysis_set_id=aid, source_id=source["id"])
        row = sync.source(source["id"])
        row.state = {"resident": True, "_resident": {"digest": "private"}, "source_wins": True}
        row.device = sha("a"*32)
        row.history = [{"count": 3}]
        row.baseline = {"guide.md": "baseline"}
        before = (row.settings.copy(), row.history.copy(), row.baseline.copy())
        listing = sync.listing()
        assert "installer" not in listing
        assert not listing["sources"][0]["paired"]
        assert listing["sources"][0]["state"] == {"source_wins": True}
        with pytest.raises(DomainError):
            sync.command(SyncCommand(**scope, action="heartbeat", device="a"*32))
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        sync.command(SyncCommand(**scope, action="connect", code=code, label="Browser", device="b"*32,
                                 source_wins=True))
        assert row.device == sha("b"*32)
        assert before == (row.settings, row.history, row.baseline)
        assert not {"resident", "_resident", "_handoff"}.intersection(row.state)
