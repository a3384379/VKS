import json
from datetime import UTC

import httpx
import pytest
from sqlalchemy import select
from vks_api.identity import UserIdentity
from vks_api.material_sync import MaterialSync, SyncCommand, SyncSource, SyncUpdate
from vks_api.models import KnowledgeOriginEvent, uid
from vks_api.service import future, sha

from packages.collector.resident import ResidentClient
from tests.interactive import test_materials
from tests.interactive.test_material_sync import file
from tests.interactive.test_native_documents import source_handbook

materials = test_materials.materials


def bind(materials, kind="directory"):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    if kind == "prototype":
        pkg, _ = test_materials.install(service, owner, manager, pid, aid)
    else:
        pkg = test_materials.stage(
            service,
            owner,
            manager,
            pid,
            aid,
            "documents",
            source_handbook() if kind == "handbook" else "# Before",
            filename="manual.html" if kind == "handbook" else "guide.md",
        )
        test_materials.activate(service, owner, manager, pid, aid, [pkg])
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        sid = sync.save(SyncUpdate(analysis_set_id=aid, package_id=pkg["package_id"], settings={"name": "test"}))["id"]
    session, human = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", session)
    response = web.post(
        f"/api/v3/projects/{pid}/materials/sync/resident",
        headers={"X-CSRF-Token": human.csrf_token},
        json={"analysis_set_id": aid, "source_id": sid, "label": "manual.html", "kind": kind, "source_wins": True},
    )
    assert response.status_code == 200, response.text
    service.logout(human)
    web.cookies.clear()
    return sid, response.json()["data"]["token"]


def connect(web, sid, token):
    def forward(request):
        assert "cookie" not in request.headers
        return web.post(request.url.path, headers=request.headers, content=request.content)

    return ResidentClient("https://testserver", sid, token, transport=httpx.MockTransport(forward))


def events(service):
    with service.db() as s:
        return [
            r.inputs_json for r in s.scalars(select(KnowledgeOriginEvent).order_by(KnowledgeOriginEvent.created_at))
        ]


def test_sessionless_sync_and_lost_receipt(materials):
    web, service, owner, _, projects = materials
    sid, token = bind(materials)
    device = connect(web, sid, token)
    status = device.heartbeat()
    assert device.heartbeat()["lease"] == status["lease"]
    data = b"# New rule\n\nUpdated"
    manifest = {"files": [file("guide.md", data)]}
    plan = device.preview(manifest)
    assert plan["changes"] == ["guide.md"] and "paths" not in plan and "uploads" not in plan
    artifact = device.upload(sha(data), data)
    assert artifact == device.upload(sha(data), data)
    delta = {**manifest, "uploads": {"guide.md": artifact}, "version": plan["version"]}
    before = len(events(service))
    key = uid()
    result = device.apply(delta, key)
    assert result["count"] == 1
    with service.db() as s:
        row = s.get(SyncSource, sid)
        state = row.state
        row.state = {**state, "_resident": {**state["_resident"], "until": future(-1)}}
        listing = MaterialSync(service, s, owner, *projects[0]).listing()
        assert "_resident" not in json.dumps(listing) and token not in json.dumps(row.state)
    replacement = connect(web, sid, token)
    assert replacement.heartbeat()["lease"] != status["lease"]
    assert replacement.apply(delta, key) == result
    assert replacement.preview(manifest)["changes"] == []
    after = events(service)
    assert len(after) == before + 1 and after[-1]["package_changes"] and after[-1]["revision_ids"]
    with pytest.raises(httpx.HTTPStatusError, match="409"):
        device.apply(delta, key)
    with pytest.raises(httpx.HTTPStatusError, match="409"):
        replacement.apply({**delta, "uploads": {}}, key)


def test_pairing_scope_pause_and_disconnect(materials):
    web, service, owner, _, projects = materials
    sid, token = bind(materials)
    device = connect(web, sid, token)
    device.heartbeat()
    with pytest.raises(httpx.HTTPStatusError, match="409"):
        connect(web, sid, token).heartbeat()
    with pytest.raises(httpx.HTTPStatusError, match="401"):
        connect(web, uid(), token).heartbeat()
    assert web.get("/api/v1/projects", headers={"Authorization": "Bearer " + token}).status_code == 401
    pid, aid = projects[0]

    def command(action):
        with service.db() as s:
            return MaterialSync(service, s, owner, pid, aid).command(
                SyncCommand(analysis_set_id=aid, source_id=sid, action=action)
            )

    command("pause")
    manifest = {"files": [file("guide.md", b"# New")]}
    with pytest.raises(httpx.HTTPStatusError, match="409"):
        device.preview(manifest)
    assert device.heartbeat() == {"paused": True}
    command("resume")
    device.heartbeat()
    with pytest.raises(httpx.HTTPStatusError, match="409"):
        device.upload(sha(b"# New"), b"# New")
    plan = device.preview(manifest)
    with pytest.raises(httpx.HTTPStatusError, match="409"):
        device.apply({**manifest, "uploads": {"guide.md": uid()}, "version": plan["version"]}, uid())
    command("disconnect")
    with pytest.raises(httpx.HTTPStatusError, match="401"):
        device.heartbeat()


def test_disabled_account_and_idle_expiry(materials):
    web, service, owner, _, _ = materials
    sid, token = bind(materials)
    device = connect(web, sid, token)
    device.heartbeat()
    with service.db() as s:
        s.get(UserIdentity, owner.id).status = "disabled"
    with pytest.raises(httpx.HTTPStatusError, match="403"):
        device.heartbeat()
    with service.db() as s:
        row = s.get(SyncSource, sid)
        row.state = {**row.state, "_resident": {"expires": future(-1)}}
    with pytest.raises(httpx.HTTPStatusError, match="401"):
        device.heartbeat()


@pytest.mark.parametrize("kind", ["handbook", "prototype"])
def test_html_sources(materials, kind):
    web, service, owner, _, projects = materials
    sid, token = bind(materials, kind)
    device = connect(web, sid, token)
    device.heartbeat()
    if kind == "handbook":
        original = source_handbook()
        initial = {"files": [file("manual.html", original)]}
        first = device.preview(initial)
        device.apply({**initial, "version": first["version"], "uploads": {}}, uid())
        with service.db() as s:
            sync = MaterialSync(service, s, owner, *projects[0])
            files = sync.snapshot(sync.packages[sync.source(sid).package_id])[0]
        a, b = sorted(files)
        new = b"# Changed\n\nNew rule"
        body = {"files": [file("manual.html", original + b"<!--fresh-->")]}
        assert device.preview(body)["compare_members"]
        body["members"] = [file(a, new), file(b, files[b])]
        plan = device.preview(body)
        assert plan["changes"] == [a]
        body.update(uploads={}, member_upload=device.upload("members", b"VKS1" + new))
    else:
        raw = b'<title>New</title><button id="add">Add</button>'
        body = {"files": [file("manual.html", raw)]}
        plan = device.preview(body)
        body.update(uploads={"manual.html": device.upload(sha(raw), raw)})
    n = len(events(service))
    receipt = device.apply({**body, "version": plan["version"]}, uid())
    assert receipt["count"] == 1
    assert len(events(service)) == n + 1 and events(service)[-1]["package_changes"]


def test_journal_survives_ambiguous_delivery(materials, tmp_path, monkeypatch):
    web, service, _, _, _ = materials
    sid, token = bind(materials)
    client = connect(web, sid, token)
    client.heartbeat()
    data = b"# Updated"
    body = {"files": [file("guide.md", data)]}
    plan = client.preview(body)
    body.update(version=plan["version"], uploads={"guide.md": client.upload(sha(data), data)})
    journal = tmp_path / "journal"
    original = client.apply
    n = len(events(service))

    def lost(delta, key):
        original(delta, key)
        raise httpx.ReadTimeout("simulated receipt loss")

    monkeypatch.setattr(client, "apply", lost)
    with pytest.raises(httpx.ReadTimeout):
        client.commit(journal, body)
    assert token not in next(journal.iterdir()).read_text()
    with service.db() as s:
        row = s.get(SyncSource, sid)
        row.state = {**row.state, "_resident": {**row.state["_resident"], "until": future(-1)}}
    replacement = connect(web, sid, token)
    replacement.heartbeat()
    assert replacement.recover(journal)["count"] == 1
    assert replacement.recover(journal) is None and len(events(service)) == n + 1


def test_unsent_after_lease_loss_requires_fresh_preview(materials, tmp_path, monkeypatch):
    web, service, _, _, _ = materials
    sid, token = bind(materials)
    client = connect(web, sid, token)
    client.heartbeat()
    raw = b"# Changed"
    body = {"files": [file("guide.md", raw)]}
    body.update(version=client.preview(body)["version"], uploads={"guide.md": client.upload(sha(raw), raw)})
    n = len(events(service))

    def offline(delta, key):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(client, "apply", offline)
    journal = tmp_path / "offline"
    with pytest.raises(httpx.ConnectError):
        client.commit(journal, body)
    with service.db() as s:
        row = s.get(SyncSource, sid)
        row.state = {**row.state, "_resident": {**row.state["_resident"], "until": future(-1)}}
    replacement = connect(web, sid, token)
    replacement.heartbeat()
    assert replacement.recover(journal) == {"replan": True}
    assert not list(journal.iterdir()) and len(events(service)) == n


def test_activated_change_uses_existing_watch_once(materials, monkeypatch):
    from vks_api.jobs import run_pending
    from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun

    from tests.documents import test_knowledge_maintenance as k

    monkeypatch.setenv("VKS_TASK_MODE", "local")
    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    sid, token = bind(materials)
    watcher = service.create_token(owner, pid, {"name": "watch", "scopes": ["knowledge:read", "knowledge:edit"]})[
        "token"
    ]
    enabled = k._data(
        web.post(
            f"/api/v4/projects/{pid}/knowledge/autopilot",
            json={"operation": "enable", "analysis_set_id": aid, "expected_version": 0},
            headers={"Authorization": "Bearer " + watcher, "Idempotency-Key": uid()},
        )
    )
    k.execute_job(service, enabled["recent"][0]["job_id"])
    k.dispatch_events(service)

    def runs():
        with service.db() as s:
            return list(s.scalars(select(KnowledgeMaintenanceRun.id)))

    before = len(runs())
    device = connect(web, sid, token)
    device.heartbeat()
    raw = b"# Updated\n\nA new rule"
    body = {"files": [file("guide.md", raw)]}
    body.update(version=device.preview(body)["version"], uploads={"guide.md": device.upload(sha(raw), raw)})
    key = uid()
    assert device.apply(body, key) == device.apply(body, key)
    for _ in range(4):
        run_pending(service, run_pipeline=False)
    assert len(runs()) == before + 1


def test_concurrent_draft_change_replans_and_browser_replaces_device(materials, tmp_path):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    sid, token = bind(materials)
    device = connect(web, sid, token)
    device.heartbeat()
    raw = b"# Change"
    body = {"files": [file("guide.md", raw)]}
    body.update(version=device.preview(body)["version"], uploads={"guide.md": device.upload(sha(raw), raw)})
    unrelated = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# Other", name="Other", filename="other.md"
    )
    test_materials.activate(service, owner, manager, pid, aid, [unrelated])
    n = len(events(service))
    assert device.commit(tmp_path / "journal", body) == {"replan": True}
    assert len(events(service)) == n
    scope = {"source_id": sid, "analysis_set_id": aid}
    with service.db() as s:
        sync = MaterialSync(service, s, owner, pid, aid)
        code = sync.command(SyncCommand(**scope, action="pair"))["code"]
        result = sync.command(SyncCommand(**scope, action="connect", code=code, label="Browser", device="x" * 32))
        assert "resident" not in result["state"]
    with pytest.raises(httpx.HTTPStatusError, match="401"):
        device.heartbeat()


def test_rolling_authorization_and_fixed_origin(materials, monkeypatch):
    from datetime import datetime, timedelta

    from vks_api import resident_sync

    web, _, _, _, _ = materials
    sid, token = bind(materials)
    for address in ("http://testserver", "https://a@testserver", "https://testserver/redirect"):
        with pytest.raises(ValueError):
            ResidentClient(address, sid, token)
    client = connect(web, sid, token)
    start = datetime.now(UTC)
    for day in (0, 29, 58, 89):
        clock = start + timedelta(days=day)
        monkeypatch.setattr(resident_sync, "now", lambda clock=clock: clock.isoformat())
        monkeypatch.setattr(
            resident_sync, "future", lambda seconds, clock=clock: (clock + timedelta(seconds=seconds)).isoformat()
        )
        if day < 89:
            assert client.heartbeat()["expires"] == (clock + timedelta(days=30)).isoformat()
        else:
            with pytest.raises(httpx.HTTPStatusError, match="401"):
                client.heartbeat()
