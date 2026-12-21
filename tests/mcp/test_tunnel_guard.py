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


def test_release_probe_checks_loaded_gateway_and_branch_schema(tmp_path, monkeypatch):
    import plistlib
    from pathlib import Path

    import httpx
    from scripts import verify_site_gateway as probe
    from vks_api.mcp_gateway import TOOLS

    maintenance = tmp_path / "maintenance"
    maintenance.mkdir()
    (tmp_path / "gateway").mkdir()
    (tmp_path / "gateway/site-gateway-token").write_text("fixture")
    build = Path(probe.__file__).resolve().parents[1]
    entry = str(build / "deploy/sites/mac-gateway.mjs")
    (maintenance / "current-release.json").write_text(json.dumps({
        **EXPECTED, "gateway_pid": 1, "gateway_label": "gateway", "build_path": str(build),
    }))
    (maintenance / "gateway.plist").write_bytes(plistlib.dumps({
        "ProgramArguments": ["node", entry], "EnvironmentVariables": {"VKS_SITES_ORIGINS": ORIGIN},
    }))
    monkeypatch.setattr(probe.subprocess, "check_output", lambda *a, **kw: "node " + entry)
    status = 401

    def gateway(request):
        if request.url.path.endswith("ready"):
            return httpx.Response(200, json=EXPECTED)
        if request.url.path == "/mcp":
            return httpx.Response(200, json={"result": {"tools": [TOOLS["configure_knowledge_maintenance"]]}})
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(gateway)) as client:
        probe.verify(tmp_path, client)
        status = 404
        with pytest.raises(RuntimeError, match="登录校验"):
            probe.verify(tmp_path, client)
        monkeypatch.setattr(probe.subprocess, "check_output", lambda *a, **kw: "node /old/mac-gateway.mjs")
        with pytest.raises(RuntimeError, match="发布目录"):
            probe.verify(tmp_path, client)
