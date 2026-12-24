"""Server sync contracts stay usable independently of a desktop client."""

from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from test_journeys import store as store

from packages.source_snapshots.snapshots import Snapshot, bundle_bytes
from vks_api.service import DomainError
from vks_api.source_sync import SourceSyncService


def test_removed_download_and_retained_upload(store):
    _, _, _, _, app, _ = store
    paths = app.openapi()["paths"]
    assert "/api/v2/collector-agent" not in paths
    assert "post" in paths["/api/v2/projects/{pid}/source-syncs"]
    with TestClient(app) as web:
        for method in ("GET", "HEAD"):
            assert web.request(method, "/api/v2/collector-agent").status_code == 404


def test_verified_upload_replay_scope_cursor_and_permissions(store):
    service, owner, pid, *_ = store
    token = service.create_token(
        owner, pid, dict(name="Source import", scopes=["knowledge:read", "source:read", "source:import"])
    )["token"]
    machine = service.authenticate(token, "token")
    api = SourceSyncService(service)

    def prepare(name, files, previous=None):
        raw = bundle_bytes(Snapshot("local", name, files), "charge-demo", name, source_key="source")
        digest = sha256(raw).hexdigest()
        upload = service.create_upload(
            machine, pid, dict(filename="source.zip", size_bytes=len(raw), sha256=digest, media_type="application/zip")
        )
        service.put_upload(machine, pid, upload["upload_session_id"], raw)
        return dict(
            profile_id="profile-one",
            consent_sha256="a" * 64,
            artifact_id=upload["artifact_id"],
            snapshot_sha256=digest,
            previous_snapshot_sha256=previous,
        )

    files = {f"note-{i}.md": f"# Synthetic {i}\n".encode() for i in range(12)}
    first = prepare("initial", files)
    result = api.create(machine, pid, first, "original")
    assert api.create(machine, pid, first, "original") == result
    service.process_job(result["job"]["id"])
    previous = result["snapshot_sha256"]
    payload = prepare("shrunken", {"note-0.md": files["note-0.md"]}, previous)
    for key, changed, expected in [
        ("storm", {}, "VKS_SYNC_SCOPE_ANOMALY"),
        ("stale", dict(previous_snapshot_sha256="0" * 64), "VKS_VERSION_CONFLICT"),
        ("scope", dict(consent_sha256="0" * 64), "VKS_SYNC_SCOPE_CHANGED"),
        ("impact", dict(detect_changes=True), "VKS_FORBIDDEN"),
    ]:
        with pytest.raises(DomainError) as error:
            api.create(machine, pid, dict(payload, **changed), key)
        assert error.value.code == expected
    updated = prepare("updated", {**files, "note-0.md": b"# New content"}, previous)
    assert api.create(machine, pid, updated, "update")["delta"]["modified"] == ["note-0.md"]


def test_empty_snapshot_requires_matching_project_and_previous_digest():
    from packages.analyzers.vks_ingest import BundleError, _read_zip
    from packages.source_snapshots.empty_directory import empty_receipt, parse_empty_receipt

    digest = "b" * 64
    files = _read_zip(empty_receipt("project", "empty", "source", digest))
    parsed = parse_empty_receipt(files, "project", digest)
    assert parsed.manifest["artifacts"] == []
    assert parsed.manifest["sources"][0]["source_id"] == "source"
    for project, previous in [("other", digest), ("project", "a" * 64)]:
        with pytest.raises(BundleError):
            parse_empty_receipt(files, project, previous)


def test_runtime_only_accepts_registration(monkeypatch):
    from http.server import ThreadingHTTPServer
    from threading import Thread

    import httpx
    from apps.runtime.server import RuntimeHandler

    origin = "http://localhost:5193"
    monkeypatch.setenv("VKS_STUDIO_ALLOWED_ORIGINS", origin)
    with ThreadingHTTPServer(("127.0.0.1", 0), RuntimeHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {
                "Host": f"localhost:{server.server_port}",
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            }
            with httpx.Client(
                base_url=f"http://127.0.0.1:{server.server_port}", headers=headers, trust_env=False
            ) as client:
                assert client.options("/register").status_code == 204
                assert client.options("/collector/directory").status_code == 403
                assert client.post("/collector/directory", json={"action": "list"}).status_code == 403
        finally:
            server.shutdown()
            thread.join()
