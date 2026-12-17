import json
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from scripts import vks_tunnel_guard as guard

A, B = "primary", "standby"
EXPECTED = {"instance_id": "storage", "launcher_instance": "server"}
ORIGIN = "https://studio.example"
URL = "https://sample-first-edge.trycloudflare.com"


def test_reject_stale_log_and_untrusted_host():
    banner = f" INF |   {URL}   |\n"
    assert guard.active_url(banner) == URL
    assert guard.active_url(banner + " INF Requesting new quick Tunnel") is None
    for bad in ["http://sample-name.trycloudflare.com", URL + ".invalid", URL + "/x", URL + "@evil.test"]:
        assert guard.active_url(f" INF | {bad} |") is None


@pytest.mark.parametrize("fault", ["offline", "wrong_instance", "truncated", "restarted", "healthy"])
def test_verify_actual_upstream(monkeypatch, fault):
    def fetch(url, headers):
        assert url.startswith(URL + "/api/v1/ready?probe=")
        if fault == "offline":
            raise URLError("offline")
        if fault == "truncated":
            return "{"
        payload = {**EXPECTED, "status": "ready"}
        if fault == "wrong_instance":
            payload.update(instance_id="other")
        if fault == "restarted":
            payload.update(launcher_instance="old")
        return json.dumps(payload)

    monkeypatch.setattr(guard, "get", fetch)
    assert guard.ready(URL, EXPECTED, {}) is (fault == "healthy")


def observation(ok, busy=False, count=None):
    return {"ok": ok, "busy": busy, "count": count, "url": URL if ok else None}


def test_transient_failure_busy_and_recent_traffic():
    state = {}
    for n, obs in enumerate([observation(False), observation(False), observation(True),
                             observation(False), observation(False), observation(False, busy=True),
                             observation(False), observation(False), observation(False, count="52")]):
        assert guard.decide(state, {A: obs}, 1000 + n) is None


def test_outage_cooldown_and_recovery(tmp_path, monkeypatch):
    folder = tmp_path / "maintenance"
    folder.mkdir()
    (folder / "current-release.json").write_text(json.dumps(EXPECTED))
    (tmp_path / "gateway").mkdir()
    (tmp_path / "gateway/site-gateway-token").write_text("test")
    restarted = []
    now = [1000]
    healthy = set()

    def tick(routes=False):
        return guard.run(tmp_path, ORIGIN, [A, B], routes)

    monkeypatch.setattr(guard.time, "time", lambda: now[0])
    monkeypatch.setattr(guard, "ready", lambda *args: True)
    monkeypatch.setattr(guard, "observe", lambda root, label, *args: observation(label in healthy))
    monkeypatch.setattr(guard, "online", lambda: False)

    def kick(command, **kwargs):
        restarted.append(command[-1].split("/")[-1])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(guard.subprocess, "run", kick)
    for _ in range(4):
        tick()
    assert not restarted and not tick(True)["routes"]
    monkeypatch.setattr(guard, "online", lambda: True)
    tick()
    healthy.add(A)
    assert tick(True)["routes"] == [URL]
    tick()
    assert restarted == [A]
    now[0] += guard.COOLDOWN
    tick()
    assert restarted == [A, B]
    healthy.add(B)
    assert tick()["status"] == "healthy"
    monkeypatch.setattr(guard, "ready", lambda *args: False)
    assert tick()["status"] == "local_unavailable" and restarted == [A, B]
