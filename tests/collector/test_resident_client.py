import json
from datetime import datetime
from uuid import uuid4

import httpx
import pytest
from vks_api.material_sync import MaterialSync, SyncCommand, SyncSource

from packages.collector.resident_watch import Watch, handbook_members, next_due, stable_read
from packages.collector.resident_windows import profile
from tests.interactive import test_resident_sync as backend
from tests.interactive.test_document_navigation import handbook
from tests.interactive.test_native_documents import source_handbook

materials = backend.materials


def read(path, limit):
    return path.read_bytes()


def test_timing():
    start = datetime(2028, 1, 31, 9)
    for mode, expected in [
        ("monthly", datetime(2028, 2, 29, 9)),
        ("weekly", datetime(2028, 2, 7, 9)),
        ("daily", datetime(2028, 2, 1, 9)),
    ]:
        plan = {"schedule": mode, "daily": "09:00", "monthday": 31, "weekday": 1}
        assert datetime.fromtimestamp(next_due(plan, start.timestamp())) == expected
    assert next_due({"schedule": "manual"}, 0) is None
    assert next_due({"schedule": "interval", "minutes": 7}, 100) == 520
    assert next_due({"schedule": "watch"}, 100) == 115


def test_stability_and_limits(tmp_path):
    path = tmp_path / "book.html"
    path.write_bytes(b"")
    with pytest.raises(OSError):
        stable_read(path, 30, lambda _: False, read)
    path.write_bytes(b"abcd")
    with pytest.raises(OSError):
        stable_read(path, 3, lambda _: False, read)

    def changed(path, limit):
        path.write_bytes(b"changed")
        return b"abcd"

    with pytest.raises(OSError):
        stable_read(path, 32, lambda _: False, changed)
    with pytest.raises(ValueError):
        handbook_members(b"<script>throw 1</script>")


def test_directory_and_authorized_profile(tmp_path):
    value = handbook([("收费", [("first.md", "One"), ("second.md", "Two")]), ("退费", [("third.md", "Three")])])
    rows = handbook_members(value)
    assert [(r["path"], r["category"], r["group"]) for r, _ in rows] == [
        ("handbook/first.md", "收费", 1),
        ("handbook/second.md", "收费", 1),
        ("handbook/third.md", "退费", 2),
    ]
    code = json.dumps(
        {"kind": "handbook", "label": "资料.html", "token": "vks_device_" + "a" * 64, "source_id": str(uuid4())}
    )
    assert profile("https://test.invalid", code, tmp_path / "资料.html")["kind"] == "handbook"
    with pytest.raises(ValueError):
        profile("https://test.invalid", code, tmp_path / "wrong.html")
    with pytest.raises(ValueError):
        profile("http://test.invalid", code, tmp_path / "资料.html")


def test_handbook_incremental_watcher_reuses_one_subscription(materials, tmp_path, monkeypatch):
    web, service, owner, _, projects = materials
    sid, secret = backend.bind(materials, "handbook")
    pid, aid = projects[0]
    client = backend.connect(web, sid, secret)
    path = tmp_path / "manual.html"
    path.write_bytes(source_handbook())
    watch = Watch(client, path, "handbook", tmp_path / "journal", lambda _: None, reader=read)
    monkeypatch.setattr(watch.stop_batch, "wait", lambda _: False)

    def command(name):
        with service.db() as s:
            return MaterialSync(service, s, owner, pid, aid).command(
                SyncCommand(action=name, analysis_set_id=aid, source_id=sid)
            )

    before = len(backend.events(service))
    assert client.heartbeat()["settings"]["html_mb"] == 128
    assert watch.tick() == 30  # Manual source waits for an explicit request
    command("scan")
    watch.tick()
    assert len(backend.events(service)) == before
    path.write_bytes(handbook([("新规则", [("new.md", "One")])]))
    command("scan")
    watch.tick()
    with service.db() as s:
        row = s.get(SyncSource, sid)
        assert row.history[0]["mode"] == "documents" and row.history[0]["count"] == 1
        assert row.history[0]["bytes"] < path.stat().st_size and row.settings["schedule"] == "manual"
        assert len(row.history) == 2
    watch.scan()
    watch.tick()
    with service.db() as s:
        assert len(s.get(SyncSource, sid).history) == 2
    assert len(backend.events(service)) == before + 1
    command("pause")
    watch.scan()
    assert watch.tick() == 30 and not client.lease
    command("resume")
    watch.tick()
    assert client.lease
    client.close()


def test_prototype_restart_after_reply_loss_and_existing_binding(materials, tmp_path, monkeypatch):
    web, service, _owner, _, projects = materials
    sid, secret = backend.bind(materials, "prototype")
    pid, aid = projects[0]

    def pairing():
        with service.db() as s:
            row = s.get(SyncSource, sid)
            return row.device, row.settings

    original = pairing()
    session, human = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", session)
    result = web.post(
        f"/api/v3/projects/{pid}/materials/sync/resident",
        headers={"X-CSRF-Token": human.csrf_token},
        json={
            "analysis_set_id": aid,
            "source_id": sid,
            "source_wins": True,
            "label": "other.html",
            "kind": "prototype",
        },
    )
    web.cookies.clear()
    assert result.status_code == 409 and pairing() == original
    path = tmp_path / "manual.html"
    path.write_bytes(b"<title>New</title><button>New</button>")
    n = len(backend.events(service))
    client = backend.connect(web, sid, secret)
    worker = Watch(client, path, "prototype", tmp_path / "state", lambda _: None, reader=read)
    worker.scan()
    monkeypatch.setattr(worker.stop_batch, "wait", lambda _: False)
    apply = client.apply

    def lost(body, key):
        apply(body, key)
        raise httpx.ReadTimeout("lost")

    monkeypatch.setattr(client, "apply", lost)
    with pytest.raises(httpx.ReadTimeout):
        worker.tick()
    assert len(backend.events(service)) == n + 1
    client.close()
    with service.db() as s:
        row = s.get(SyncSource, sid)
        row.state = {**row.state, "_resident": {**row.state["_resident"], "until": "2000-01-01T00:00:00Z"}}
    new = Watch(backend.connect(web, sid, secret), path, "prototype", worker.directory, lambda _: None, reader=read)
    monkeypatch.setattr(new.stop_batch, "wait", lambda _: False)
    new.tick()
    assert not list(worker.directory.glob("*.json"))
    assert len(backend.events(service)) == n + 1 and pairing() == original
    new.client.close()


def test_network_retries_then_stops_on_revocation(tmp_path, monkeypatch):
    class Offline:
        binding = "device"
        attempts = 0
        closed = False

        def heartbeat(self, *args):
            self.attempts += 1
            if self.attempts < 4:
                raise httpx.ConnectError("offline")
            raise httpx.HTTPStatusError(
                "revoked", request=httpx.Request("POST", "https://example.test"), response=httpx.Response(401)
            )

        def close(self):
            self.closed = True

    client = Offline()
    status, delays = [], []
    worker = Watch(client, tmp_path / "manual.html", "handbook", tmp_path, status.append, reader=read)
    monkeypatch.setattr(worker.wake, "wait", delays.append)
    worker.run()
    assert delays == [5, 15, 30] and client.closed and "授权" in status[-1]


def test_unattended_watch_reconnects_and_reads_latest_file(materials, tmp_path, monkeypatch):
    from packages.collector import resident_watch

    web, service, _, _, _ = materials
    sid, token = backend.bind(materials, "prototype")
    path = tmp_path / "manual.html"
    path.write_bytes(b"<title>One</title><button>One</button>")
    with service.db() as s:
        row = s.get(SyncSource, sid)
        row.settings = {**row.settings, "schedule": "watch"}
        assert not row.state["seen"]
        settings = row.settings
    initial = len(backend.events(service))
    client = backend.connect(web, sid, token)
    heartbeat = client.heartbeat
    online = True
    clock = [1900000000]

    def connect(*args):
        if not online:
            raise httpx.ConnectError("offline")
        return heartbeat(*args)

    monkeypatch.setattr(client, "heartbeat", connect)
    monkeypatch.setattr(resident_watch, "time", type("Clock", (), {"time": lambda: clock[0]}))
    messages = []
    worker = Watch(client, path, "prototype", tmp_path / "state", messages.append, reader=read)
    monkeypatch.setattr(worker.stop_batch, "wait", lambda _: False)
    waits = []

    def advance(delay):
        nonlocal online
        waits.append(delay)
        clock[0] += delay
        if len(waits) == 1:
            online = False
            path.write_bytes(b"<title>Intermediate</title>")
        elif len(waits) == 3:
            path.write_bytes(b"<title>Latest</title><button>Latest</button>")
            online = True
        elif len(waits) >= 5:
            worker.close()

    monkeypatch.setattr(worker.wake, "wait", advance)
    worker.run()
    assert waits[:4] == [1, 5, 15, 1], messages
    assert len(backend.events(service)) == initial + 2
    with service.db() as s:
        row = s.get(SyncSource, sid)
        assert row.settings == settings
        assert row.baseline[path.name]["digest"] == resident_watch.entry(path.name, path.read_bytes())["digest"]
        assert len(row.history) == 2


def test_resident_cannot_replace_browser_or_pending_browser_code(materials):
    web, service, owner, _, projects = materials
    sid, _ = backend.bind(materials, "handbook")
    pid, aid = projects[0]
    scope = {"analysis_set_id": aid, "source_id": sid}
    session, human = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", session)

    def command(action, **kwargs):
        with service.db() as s:
            return MaterialSync(service, s, owner, pid, aid).command(SyncCommand(**scope, action=action, **kwargs))

    def attempt():
        return web.post(
            f"/api/v3/projects/{pid}/materials/sync/resident",
            headers={"X-CSRF-Token": human.csrf_token},
            json={**scope, "source_wins": True, "label": "different.html", "kind": "handbook"},
        ).status_code

    command("disconnect")
    command("schedule", timing={"schedule": "weekly", "weekday": 5, "daily": "19:30", "minutes": 30})
    code = command("pair")["code"]
    assert attempt() == 409
    device = uuid4().hex
    command("connect", code=code, device=device, label="browser", source_wins=True)
    assert attempt() == 409
    status = command("heartbeat", device=device)
    assert status["state"]["label"] == "browser" and not status["state"].get("resident")
    assert status["timing"]["schedule"] == "weekly" and status["timing"]["weekday"] == 5
    assert status["timing"]["daily"] == "19:30"


def test_pause_during_long_upload_stops_before_apply(tmp_path, monkeypatch):
    from packages.collector import resident_watch

    monkeypatch.setattr(resident_watch, "RENEW_SECONDS", 0.01)
    path = tmp_path / "manual.html"
    path.write_bytes(b"<title>One</title>")
    state = {"settings": {"schedule": "watch"}, "prototype": True, "label": path.name, "scan": False}

    class Device:
        binding = "source"
        lease = "fixed"

        def heartbeat(self, *_):
            return {"paused": True} if uploading.is_set() else {**state, "paused": False}

        def preview(self, manifest):
            return {"version": "test", "changes": [path.name]}

        def upload(self, *args):
            uploading.set()
            assert worker.stop_batch.wait(3)
            return "uploaded"

        def recover(self, *_):
            return None

        def commit(self, *_):
            pytest.fail("must not apply after pause")

    from threading import Event

    uploading = Event()
    worker = Watch(Device(), path, "prototype", tmp_path, lambda _: None, reader=read)
    with pytest.raises(OSError, match="已变化"):
        worker.tick()
    assert json.loads(worker.checkpoint.read_bytes())["dirty"]


def test_recheck_edit_while_receipt_is_in_flight(materials, tmp_path, monkeypatch):
    web, service, _, _, _ = materials
    sid, token = backend.bind(materials, "prototype")
    client = backend.connect(web, sid, token)
    path = tmp_path / "manual.html"
    path.write_bytes(b"<title>Original</title><button>One</button>")
    worker = Watch(client, path, "prototype", tmp_path / "state", lambda _: None, reader=read)
    monkeypatch.setattr(worker.stop_batch, "wait", lambda _: False)
    apply = client.apply
    latest = b"<title>Saved during apply</title><button>Two</button>"

    def edit(body, key):
        result = apply(body, key)
        path.write_bytes(latest)
        return result

    monkeypatch.setattr(client, "apply", edit)
    worker.scan()
    assert worker.tick() == 3
    assert json.loads(worker.checkpoint.read_bytes())["dirty"]
    monkeypatch.setattr(client, "apply", apply)
    worker.tick()
    assert not json.loads(worker.checkpoint.read_bytes())["dirty"]
    with service.db() as s:
        row = s.get(SyncSource, sid)
        assert len(row.history) == 2 and row.baseline[path.name]["digest"] == backend.sha(latest)
    client.close()
