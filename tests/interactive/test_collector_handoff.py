"""End-to-end handoff using an isolated TLS gateway, browser grant and actual Studio API."""

import os
import socket
import ssl
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from vks_api.material_sync import MaterialSync, SyncCommand, SyncSource, public_state
from vks_api.service import DomainError

from packages.collector.pairing import fixed_origin, parse_code, redeem
from packages.collector.resident import ResidentClient
from packages.collector.resident_watch import Watch
from tests.interactive import test_resident_sync as backend
from tests.ui.test_frontend_browser import live_api

materials = backend.materials


@contextmanager
def gateway(app, tmp_path, monkeypatch):
    host = "collector.example.test"
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    crt = tmp_path / "cert.pem"
    pem = tmp_path / "key.pem"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    resolve = socket.getaddrinfo

    def local(h, *args, **kwargs):
        return resolve("127.0.0.1" if h == host else h, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local)
    with live_api(app) as api:
        env = {
            **os.environ,
            "VKS_COLLECTOR_ONLY": "1",
            "VKS_RESIDENT_SYNC": "1",
            "VKS_STUDIO_PORT": str(urlsplit(api).port),
            "VKS_SITES_GATEWAY_PORT": "0",
            "VKS_COLLECTOR_TLS_CERT": str(crt),
            "VKS_COLLECTOR_TLS_KEY": str(pem),
        }
        process = subprocess.Popen(
            ["node", str(Path(__file__).resolve().parents[2] / "deploy/sites/mac-gateway.mjs")],
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            url = process.stdout.readline().strip().split()[-1].replace("127.0.0.1", host)
            assert url.startswith("https://")
            monkeypatch.setenv("VKS_COLLECTOR_ORIGIN", url)
            monkeypatch.setenv("VKS_RESIDENT_SYNC", "1")
            yield url, ssl.create_default_context(cafile=str(crt))
        finally:
            process.terminate()
            process.wait(timeout=10)


def test_live_https_transfer(materials, tmp_path, monkeypatch):
    web, service, owner, _, projects = materials
    sid, _ = backend.bind(materials, "prototype")
    pid, aid = projects[0]
    scope = {"analysis_set_id": aid, "source_id": sid}

    def command(action, **kwargs):
        with service.db() as s:
            return MaterialSync(service, s, owner, pid, aid).command(SyncCommand(**scope, action=action, **kwargs))

    def snapshot():
        with service.db() as s:
            row = s.get(SyncSource, sid)
            assert "_handoff" not in public_state(row.state)
            return row.device, row.settings, row.history, row.baseline

    browser = uuid4().hex
    command("disconnect")
    command(
        "connect", code=command("pair")["code"], device=browser, label="manual.html", prototype=True, source_wins=True
    )
    command("schedule", timing={"schedule": "daily", "daily": "09:00", "minutes": 30})
    with service.db() as s:
        row = s.get(SyncSource, sid)
        row.baseline = {"manual.html": {"target": "manual.html", "digest": "b" * 64}}
        row.history = [{"count": 1, "mode": "original"}]
        row.state = {**row.state, "confirmed": True}
    before = snapshot()
    session, human = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", session)

    def issue(transfer=True):
        return web.post(
            f"/api/v3/projects/{pid}/materials/sync/pair-code",
            headers={"X-CSRF-Token": human.csrf_token},
            json={**scope, "source_wins": True, "transfer": transfer},
        )

    monkeypatch.delenv("VKS_COLLECTOR_ORIGIN", raising=False)
    assert issue().status_code == 409
    with gateway(web.app, tmp_path, monkeypatch) as (url, tls):
        assert httpx.get(url + "/api/v1/projects", verify=tls, trust_env=False).status_code == 404
        assert issue(False).status_code == 409
        code = issue().json()["data"]["code"]
        origin, source, secret = parse_code(code)
        assert origin == url and sid == source

        def exchange(key, filename="manual.html"):
            return httpx.post(
                url + f"/api/v3/collector/{sid}/pair",
                verify=tls,
                trust_env=False,
                headers={"Authorization": "Bearer vks_pair_" + key},
                json={"filename": filename, "size": 30, "device_digest": "a" * 64},
            )

        assert exchange(secret, "wrong.html").status_code == 409
        code = issue().json()["data"]["code"]
        assert exchange(secret).status_code == 401
        with service.db() as s:
            row = s.get(SyncSource, sid)
            row.state = {**row.state, "_handoff": {**row.state["_handoff"], "expires": "2000-01-01T00:00:00Z"}}
        assert exchange(parse_code(code)[2]).status_code == 401
        code = issue().json()["data"]["code"]
        assert exchange(parse_code(code)[2]).status_code == 200
        command("pause")
        command("resume")
        assert snapshot() == before
        code = issue().json()["data"]["code"]
        path = tmp_path / "manual.html"
        path.write_bytes(b"<title>test</title><button>Hi</button>")

        def reader(p, _):
            return p.read_bytes()

        data = redeem(code, path, reader=reader, verify=tls)
        assert exchange(parse_code(code)[2]).status_code == 401
        assert snapshot() == before
        command("heartbeat", device=browser)
        n = len(backend.events(service))
        client = ResidentClient(url, sid, data["token"], verify=tls)
        try:
            assert client.heartbeat()["settings"]["daily"] == "09:00"
            assert snapshot()[1:] == before[1:]
            with pytest.raises(DomainError):
                command("heartbeat", device=browser)
            assert len(backend.events(service)) == n
            worker = Watch(client, path, "prototype", tmp_path / "state", lambda _: None, reader=reader)
            worker.scan()
            worker.tick()
            assert len(backend.events(service)) == n + 1
            assert snapshot()[1] == before[1]
        finally:
            client.close()


@pytest.mark.parametrize(
    "origin",
    [
        "http://device.test",
        "https://user@device.test",
        "https://x.trycloudflare.com",
        "https://foo.test/path",
        "https://x.test:65536",
    ],
)
def test_reject_invalid_endpoint(origin):
    with pytest.raises(ValueError):
        fixed_origin(origin)


def test_installer_is_pinned_and_requires_a_session(materials, tmp_path, monkeypatch):
    from hashlib import sha256

    web, service, *_ = materials
    path = tmp_path / "installer.exe"
    raw = b"MZ-test"
    path.write_bytes(raw)
    monkeypatch.setenv("VKS_COLLECTOR_INSTALLER", str(path))
    monkeypatch.setenv("VKS_COLLECTOR_SHA256", sha256(raw).hexdigest())
    url = "/api/v3/collector-installer"
    assert web.get(url).status_code == 401
    session, _ = service.login(service.bootstrap_token)
    web.cookies.set("vks_session", session)
    assert web.get(url).content == raw
    path.write_bytes(raw + b"changed")
    assert web.get(url).status_code == 409
    monkeypatch.delenv("VKS_COLLECTOR_SHA256")
    assert web.get(url).status_code == 404
