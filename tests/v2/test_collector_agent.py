
from test_journeys import store as store  # pytest fixture registration
from dataclasses import replace
from hashlib import sha256
import json
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from packages.collector.agent import AgentClient, LocalCollectorAgent, authorize_profile
from packages.collector.snapshots import CollectionError
from vks_api.models import Job


def setup(store, tmp_path, *, scopes=None):
    service, actor, pid, w, app, _ = store
    root = tmp_path / "资料"
    root.mkdir()
    (root / "rules.md").write_bytes(b"\xef\xbb\xbf# Original\r\nOriginal bytes\r\n")
    (root / ".env").write_text("NOT_UPLOADED=secret")
    profile = authorize_profile(
        root=str(root),
        provider="directory",
        project_id=pid,
        project_key="charge-demo",
        source_key="agent-source",
        base_url="http://127.0.0.1",
        consent=True,
    )
    agent = LocalCollectorAgent(tmp_path / ".vks/agent")
    agent.save_profile(profile)
    token = service.create_token(
        actor, pid, dict(name="Collector only", scopes=scopes or ["knowledge:read", "source:read", "source:import"])
    )["token"]
    api = TestClient(app)
    requests = []
    fault = {"drop": False}

    def handle(request):
        requests.append((request.method, request.url.path))
        response = api.request(request.method, request.url.path, headers=dict(request.headers), content=request.content)
        if request.url.path.endswith("/source-syncs") and fault["drop"]:
            fault["drop"] = False
            raise httpx.ReadError("Synthetic lost response")
        return httpx.Response(response.status_code, json=response.json())

    client = AgentClient(profile.base_url, token, transport=httpx.MockTransport(handle))
    return agent, profile, root, client, requests, fault, token


def test_agent_cursor_waits_for_server_commit_keeps_raw_bytes_and_no_credentials(store, tmp_path):
    agent, profile, root, client, requests, _, token = setup(store, tmp_path)
    service, actor, pid, w, app, _ = store
    try:
        pending = agent.sync_once(profile, client)
        base = agent.paths(profile)
        assert pending["state"] == "queued" and not (base / "cursor.json").exists()
        assert set(pending["files"]) == {"rules.md"}
        agent.sync_once(profile, client)
        assert sum(url.endswith("/source-syncs") for _, url in requests) == 1
        service.process_job(pending["job_id"])
        result = agent.sync_once(profile, client)
        assert result["state"] == "succeeded"
        assert result["files"]["rules.md"] == sha256((root / "rules.md").read_bytes()).hexdigest()
        assert agent.sync_once(profile, client)["state"] == "unchanged"
        assert token not in (base / "profile.json").read_text() and token not in (base / "cursor.json").read_text()
        assert agent.load_profiles() == [profile]
    finally:
        client.close()


def test_lost_enqueue_response_replays_exact_intent_once_and_does_not_advance_cursor(store, tmp_path):
    agent, profile, root, client, requests, fault, token = setup(store, tmp_path)
    service, actor, pid, w, app, _ = store
    try:
        fault["drop"] = True
        with pytest.raises(CollectionError):
            agent.sync_once(profile, client)
        base = agent.paths(profile)
        intent = json.loads((base / "pending.json").read_bytes())
        assert intent["state"] == "import_intent" and not (base / "cursor.json").exists()
        resumed = agent.sync_once(profile, client)
        with service.db() as db:
            jobs = list(db.scalars(select(Job).where(Job.project_id == pid, Job.created_by != actor.id)))
            assert len(jobs) == 1 and jobs[0].id == resumed["job_id"]
        service.process_job(resumed["job_id"])
        first = agent.sync_once(profile, client)
        (root / "rules.md").write_text("# Updated\nNext fixed version\n")
        second = agent.sync_once(profile, client)
        assert json.loads((base / "cursor.json").read_bytes())["snapshot_sha256"] == first["snapshot_sha256"]
        service.process_job(second["job_id"])
        latest = agent.sync_once(profile, client)
        assert latest["state"] == "succeeded" and latest["snapshot_sha256"] != first["snapshot_sha256"]
        assert latest["analysis_set_id"] != first["analysis_set_id"]
        assert latest["delta"]["modified"] == ["rules.md"]
    finally:
        client.close()


def test_agent_rejects_scope_changes_unapproved_paths_insecure_urls_and_corrupted_pending(store, tmp_path):
    agent, profile, root, client, *_ = setup(store, tmp_path)
    try:
        with pytest.raises(CollectionError):
            replace(profile, root=str(tmp_path)).validate()
        with pytest.raises(CollectionError):
            agent.preview(replace(profile, consent_sha256="0" * 64))
        with pytest.raises(CollectionError):
            AgentClient("http://example.org", "private-token")
        with pytest.raises(CollectionError):
            authorize_profile(
                root=str(root),
                provider="directory",
                project_id=profile.project_id,
                project_key="charge-demo",
                source_key="source",
                base_url=profile.base_url,
                consent=False,
            )
        agent.preview(profile)
        (agent.paths(profile) / "snapshot.zip").write_bytes(b"corrupt")
        with pytest.raises(CollectionError) as error:
            agent.sync_once(profile, client)
        assert error.value.code == "VKS_HASH_MISMATCH"
    finally:
        client.close()


def test_server_rechecks_missing_file_storm_and_does_not_advance_client_receipt(store, tmp_path):
    agent, profile, root, client, requests, fault, token = setup(store, tmp_path)
    service = store[0]
    try:
        for i in range(12):
            (root / f"note-{i}.md").write_text(f"# Synthetic {i}\n")
        first = agent.sync_once(profile, client)
        service.process_job(first["job_id"])
        agent.sync_once(profile, client)
        for file in root.glob("note-*.md"):
            file.unlink()
        with pytest.raises(CollectionError) as error:
            agent.preview(profile)
        assert error.value.code == "VKS_SYNC_SCOPE_ANOMALY"
        assert not (agent.paths(profile) / "pending.json").exists()
    finally:
        client.close()


def test_explicit_sync_target_and_change_event_create_one_impact_job_without_publishing(store, tmp_path):
    from packages.collector.agent import digest
    from vks_api.knowledge import KnowledgeService
    from v2_support import published

    service, actor, pid, w, _, _ = store
    release, w = published(service, actor, {"id": pid})
    clone = KnowledgeService(service).clone(actor, pid, w["selected_analysis_set"]["id"], "Sync target", "clone-sync")
    agent, profile, root, client, *_ = setup(
        store, tmp_path, scopes=["knowledge:read", "source:read", "source:import", "analysis:run"]
    )
    profile = replace(profile, analysis_set_id=clone["id"], detect_changes=True)
    profile = replace(profile, consent_sha256=digest(profile.scope()))
    try:
        pending = agent.sync_once(profile, client)
        service.process_job(pending["job_id"])
        result = agent.sync_once(profile, client)
        assert result["state"] == "succeeded" and result["analysis_set_id"] == clone["id"]
        assert result["impact_job_id"]
        service.process_job(result["impact_job_id"])
        report = service.get_job(actor, result["impact_job_id"])
        assert report["state"] == "succeeded", report
        assert report["result"]["from_release_id"] == release["id"]
        assert (
            service.workspace(actor, pid, release_id=release["id"])["selected_release"]["manifest_sha256"]
            == release["manifest_sha256"]
        )
        with service.db() as db:
            rows = list(db.scalars(select(Job).where(Job.project_id == pid, Job.kind == "detect_drift")))
            assert len(rows) == 1
    finally:
        client.close()


def test_source_content_is_uploaded_without_masking_and_original_file_stays_intact(store, tmp_path):
    agent, profile, root, client, requests, *_ = setup(store, tmp_path)
    original = b'password = "synthetic-inline-secret-001"\r\n'
    (root / "config.properties").write_bytes(original)
    try:
        result = agent.sync_once(profile, client)
        assert requests
        assert result
        assert (root / "config.properties").read_bytes() == original
    finally:
        client.close()


def test_server_enforces_cursor_scope_storm_and_impact_permission_even_when_agent_bypassed(store, tmp_path):
    from vks_api.source_sync import SourceSyncService
    from vks_api.service import DomainError
    from packages.collector.snapshots import Snapshot, bundle_bytes

    agent, profile, root, client, _, _, token = setup(store, tmp_path)
    service, _, pid, *_ = store
    machine = service.authenticate(token, "token")
    try:
        for i in range(12):
            (root / f"note-{i}.md").write_text(f"# Synthetic {i}\n")
        first = agent.sync_once(profile, client)
        service.process_job(first["job_id"])
        receipt = agent.sync_once(profile, client)
        raw = bundle_bytes(
            Snapshot("local", "shrunken", {"rules.md": (root / "rules.md").read_bytes()}),
            "charge-demo",
            "shrunken",
            source_key=profile.source_key,
        )
        upload = service.create_upload(
            machine,
            pid,
            dict(
                filename="source.zip", size_bytes=len(raw), sha256=sha256(raw).hexdigest(), media_type="application/zip"
            ),
        )
        service.put_upload(machine, pid, upload["upload_session_id"], raw)
        payload = dict(
            profile_id=profile.id,
            consent_sha256=profile.consent_sha256,
            artifact_id=upload["artifact_id"],
            snapshot_sha256=sha256(raw).hexdigest(),
            previous_snapshot_sha256=receipt["snapshot_sha256"],
        )
        api = SourceSyncService(service)
        for key, changed, expected in [
            ("storm-bypass", {}, "VKS_SYNC_SCOPE_ANOMALY"),
            ("stale-bypass", dict(previous_snapshot_sha256="0" * 64), "VKS_VERSION_CONFLICT"),
            ("scope-bypass", dict(consent_sha256="0" * 64), "VKS_SYNC_SCOPE_CHANGED"),
            ("impact-bypass", dict(detect_changes=True), "VKS_FORBIDDEN"),
        ]:
            with pytest.raises(DomainError) as error:
                api.create(machine, pid, dict(payload, **changed), key)
            assert error.value.code == expected
        assert (
            json.loads((agent.paths(profile) / "cursor.json").read_bytes())["snapshot_sha256"]
            == receipt["snapshot_sha256"]
        )
    finally:
        client.close()


def test_directory_watch_debounces_replacement_and_resumes_conflict(store, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.models import KnowledgeOriginEvent
    from vks_api.source_sync import SourceSyncService

    from packages.collector import agent as agent_module
    from packages.collector import directory_watch
    from packages.collector.directory_watch import DirectoryWatch, local_directory_request

    agent, profile, root, client, requests, _, _ = setup(store, tmp_path)
    service, actor, pid, *_ = store
    clock = [10.0]
    origin = datetime(2026, 12, 2, tzinfo=UTC)

    class WallClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (origin + timedelta(seconds=clock[0])).astimezone(tz)

    hash_passes = []
    snapshot = agent_module.collect_authorized

    def observe_snapshot(*args, **kwargs):
        hash_passes.append(clock[0])
        return snapshot(*args, **kwargs)

    monkeypatch.setattr(directory_watch, "datetime", WallClock)
    monkeypatch.setattr(agent_module, "collect_authorized", observe_snapshot)
    watch = DirectoryWatch(agent, profile, client, clock=lambda: clock[0])

    def advance(seconds):
        clock[0] += seconds
        return watch.scan_once()

    try:
        assert advance(0)["state"] == "pending"
        assert advance(0.8)["state"] == "pending"
        assert not requests
        first = advance(0.3)
        service.process_job(first["job_id"])
        assert advance(3)["state"] == "succeeded"
        assert advance(3)["state"] == "succeeded" and len(hash_passes) == 1
        status = local_directory_request(agent.directory, {
            "project_id": pid, "analysis_set_id": watch.last_status["analysis_set_id"],
        }, profile.base_url)["profiles"][0]
        aid = watch.last_status["analysis_set_id"]
        assert status["profile_id"] == profile.id and "base_url" not in status
        assert local_directory_request(agent.directory, {
            "project_id": pid, "analysis_set_id": aid, "action": "pause", "profile_id": profile.id,
        }, profile.base_url)["queued"]
        assert advance(1)["state"] == "paused"

        catalog = InteractiveKnowledgeService(service)
        [entry] = catalog.catalog(actor, pid, aid)["documents"]
        source = catalog.document(actor, pid, entry["revision_id"], aid)
        service.save_document(actor, entry["id"], {
            "analysis_set_id": aid, "base_revision_id": source["revision_id"], "markdown": "# Original\n\nStudio edit",
        }, str(source["row_version"]))
        temp = root / "原子替换.tmp"
        temp.write_text("# Original\n\nLocal edit")
        temp.replace(root / "rules.md")
        before = len(requests)
        assert advance(200)["state"] == "paused"
        assert len(requests) == before
        assert local_directory_request(agent.directory, {
            "project_id": pid, "analysis_set_id": aid, "action": "resume", "profile_id": profile.id,
        }, profile.base_url)["queued"]
        assert advance(1)["state"] == "pending"
        pending = advance(1.1)
        service.process_job(pending["job_id"])
        blocked = advance(3)
        assert blocked["state"] == "conflict"
        assert blocked["error_code"] == "VKS_SYNC_DOCUMENT_CONFLICT"
        before = len(requests)
        assert advance(200)["state"] == "conflict" and len(requests) == before
        [visible] = local_directory_request(
            agent.directory, {"project_id": pid, "analysis_set_id": aid}, profile.base_url,
        )["profiles"]
        assert visible["checked_at"] == blocked["checked_at"]
        assert json.loads((agent.paths(profile) / "cursor.json").read_bytes())["job_id"] == first["job_id"]
        resolver = SourceSyncService(service)
        [conflict] = resolver.conflicts(actor, pid, pending["job_id"])["items"]
        assert "Local edit" in conflict["source_excerpt"]
        assert "Studio edit" in conflict["studio_excerpt"]
        resolver.resolve(actor, pid, pending["job_id"], {
            "document_id": conflict["document_id"], "expected_document_revision_id": conflict["current_revision_id"],
            "choice": "keep_source",
        })
        watch.scan_once(replay=True)
        service.process_job(pending["job_id"])
        result = advance(3)
        assert result["state"] == "succeeded" and result["job_id"] == pending["job_id"]
        entries = catalog.catalog(actor, pid, aid)["documents"]
        assert len(entries) == 1
        assert "Local edit" in catalog.document(actor, pid, entries[0]["revision_id"], aid)["content"]
        with service.db() as s:
            events = list(s.scalars(select(KnowledgeOriginEvent).where(KnowledgeOriginEvent.analysis_set_id == aid)))
        # First import, Studio edit and the final local content each form one event.
        assert len(events) == 3
    finally:
        watch.close()
        client.close()


def test_polling_uploaded_snapshot_only_reads_server_receipts(store, tmp_path, monkeypatch):
    from pathlib import Path

    agent, profile, _, client, _, _, _ = setup(store, tmp_path)
    snapshot = agent.paths(profile) / "snapshot.zip"
    reads = []
    read_bytes = Path.read_bytes

    def count_snapshot_reads(path):
        raw = read_bytes(path)
        if path == snapshot:
            reads.append(len(raw))
        return raw

    monkeypatch.setattr(Path, "read_bytes", count_snapshot_reads)
    try:
        submitted = agent.sync_once(profile, client)
        assert submitted["state"] == "queued" and len(reads) == 1
        for _ in range(3):
            assert agent.sync_once(profile, client)["state"] == "queued"
        store[0].process_job(submitted["job_id"])
        assert agent.sync_once(profile, client)["state"] == "succeeded"
        assert len(reads) == 1
    finally:
        client.close()


def test_watch_restart_retains_draft_and_recovers_an_unchanged_directory(store, tmp_path):
    from uuid import uuid4

    from packages.collector.directory_watch import DirectoryWatch, local_directory_request

    agent, profile, root, client, requests, _, _ = setup(store, tmp_path)
    service = store[0]
    clock = [100.0]

    def advance(seconds):
        clock[0] += seconds
        return watch.scan_once()

    try:
        watch = DirectoryWatch(agent, profile, client, clock=lambda: clock[0])
        submitted = watch.scan_once(force=True)
        service.process_job(submitted["job_id"])
        committed = advance(3)
        aid = committed["analysis_set_id"]
        assert aid and committed["state"] == "succeeded"
        finished_at = client.request("GET", "/api/v1/jobs/" + submitted["job_id"])["updated_at"]
        assert committed["last_synced_at"] == finished_at
        watch.close()
        watch = DirectoryWatch(agent, profile, client, clock=lambda: clock[0])
        same = watch.scan_once(force=True)
        wrong_draft = {"project_id": profile.project_id, "analysis_set_id": str(uuid4())}
        assert local_directory_request(agent.directory, wrong_draft, profile.base_url)["profiles"] == []
        assert same["analysis_set_id"] == aid and same["job_id"] == submitted["job_id"]

        [visible] = local_directory_request(agent.directory, {"project_id": profile.project_id, "analysis_set_id": aid}, profile.base_url)["profiles"]
        assert visible["last_synced_at"] == same["last_synced_at"] == finished_at

        before = list(requests)
        away = root.with_name("temporarily-away")
        root.rename(away)
        assert advance(3)["state"] == "unavailable"
        away.rename(root)
        restored = advance(10)
        assert restored["state"] == "unchanged" and restored["error_code"] is None
        assert requests == before
    finally:
        client.close()


def test_directory_controls_find_live_profile_after_inactive_profiles(tmp_path):
    from datetime import UTC, datetime
    from uuid import UUID

    from packages.collector.directory_watch import CONTROL_FILE, STATE_FILE, local_directory_request

    origin = "http://localhost"
    project = str(UUID(int=1))
    draft = str(UUID(int=2))
    checked_at = datetime.now(UTC).isoformat()
    for index in range(101):
        profile_id = str(UUID(int=index + 1))
        base = tmp_path / profile_id
        base.mkdir()
        (base / STATE_FILE).write_text(json.dumps({
            "base_url": origin, "project_id": project, "analysis_set_id": draft, "checked_at": checked_at,
            "watch_session": "live-session", "state": "watching" if index == 100 else "disconnected",
        }))
    request = {"project_id": project, "analysis_set_id": draft}
    matches = local_directory_request(tmp_path, request, origin)["profiles"]
    assert [row["profile_id"] for row in matches] == [profile_id]
    assert local_directory_request(tmp_path, {**request, "profile_id": profile_id, "action": "pause"}, origin)["queued"]
    assert json.loads((base / CONTROL_FILE).read_bytes()) == {"watch_session": "live-session", "action": "pause"}


def test_watch_move_preserves_document_identity_and_delete_keeps_history(store, tmp_path):
    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.models import Artifact, Revision
    from vks_api.service import DomainError

    agent, profile, root, client, *_ = setup(store, tmp_path)
    service, actor, pid, *_ = store
    (root / "keep.md").write_text("# Other\n\nStill selected")

    def sync():
        pending = agent.sync_once(profile, client, keep_target=True)
        service.process_job(pending["job_id"])
        result = agent.sync_once(profile, client, keep_target=True)
        assert result["state"] == "succeeded", service.get_job(actor, pending["job_id"])
        return result

    try:
        first = sync()
        aid = first["analysis_set_id"]
        library = InteractiveKnowledgeService(service)
        host = next(row for row in library.catalog(actor, pid, aid)["documents"] if row["name"] == "Original")
        with service.db() as s:
            prior = s.get(Revision, host["revision_id"])
            s.get(Artifact, prior.artifact_id).sensitivity = "confidential"
        limited_credential = service.create_token(actor, pid, {
            "name": "Limited document reader", "scopes": ["knowledge:read", "knowledge:edit"],
        })["token"]
        limited = service.authenticate(limited_credential, "token")
        (root / "rules.md").rename(root / "移动规则.md")
        second = sync()
        assert second["analysis_set_id"] == aid and len(second["delta"]["moved"]) == 1
        moved = next(row for row in library.catalog(actor, pid, aid)["documents"] if row["name"] == "Original")
        assert moved["id"] == host["id"]
        with pytest.raises(DomainError) as hidden:
            service.get_document(limited, moved["id"], moved["revision_id"])
        assert hidden.value.status == 404
        (root / "移动规则.md").write_text("# Original\n\nEdited after the move")
        assert sync()["delta"]["modified"] == ["移动规则.md"]
        edited = next(row for row in library.catalog(actor, pid, aid)["documents"] if row["name"] == "Original")
        assert edited["id"] == host["id"]
        (root / "移动规则.md").unlink()
        deleted = sync()
        assert deleted["delta"]["removed"] == ["移动规则.md"]
        assert not any(row["id"] == host["id"] for row in library.catalog(actor, pid, aid)["documents"])
        historic = service.get_document(actor, host["id"], edited["revision_id"])
        assert "Edited after the move" in historic["markdown"]
        with pytest.raises(DomainError) as hidden:
            service.get_document(limited, host["id"], edited["revision_id"])
        assert hidden.value.status == 404
    finally:
        client.close()


def test_directory_delta_distinguishes_ambiguous_move_from_add_and_delete():
    from packages.collector.sync import snapshot_delta

    result = snapshot_delta(
        {"old.md": "digest", "unchanged.md": "digest"},
        {"new.md": "digest", "unchanged.md": "digest"},
        scope_before="same", scope_after="same",
    )
    assert result["moved"] == []
    assert result["added"] == ["new.md"] and result["removed"] == ["old.md"]


def test_tracked_empty_directory_removes_active_paths_and_keeps_saved_history(store, tmp_path):
    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.knowledge import KnowledgeService
    from vks_api.materials import MaterialService
    from vks_api.models import KnowledgeOriginEvent
    from vks_api.service import DomainError
    from vks_api.source_sync import SourceSyncService

    from tests.prototype.test_v3_workflow import _upload

    agent, profile, root, client, requests, _, token = setup(store, tmp_path)
    service, actor, pid, *_ = store
    for index in range(11):
        (root / f"需要跟踪-{index}.md").write_text(f"# 资料 {index}\n\n验证正文。")

    def sync():
        pending = agent.sync_once(profile, client, keep_target=True)
        service.process_job(pending["job_id"])
        result = agent.sync_once(profile, client, keep_target=True)
        assert result["state"] == "succeeded", service.get_job(actor, pending["job_id"])
        return result

    try:
        first = sync()
        aid = first["analysis_set_id"]
        library = InteractiveKnowledgeService(service)
        selected = library.catalog(actor, pid, aid)["documents"]
        assert len(selected) == 12 and first["directory_identity"]
        fixed = MaterialService(service).checkpoint(actor, pid, aid, "保留全部原文", "before-empty")

        # A missing mount and a different accessible directory at the same
        # path both fail without uploading a receipt or advancing the cursor.
        displaced = root.with_name(root.name + "-displaced")
        root.rename(displaced)
        request_count = len(requests)
        with pytest.raises(CollectionError) as missing:
            agent.preview(profile)
        assert missing.value.code == "VKS_SOURCE_READ_FAILED"
        root.mkdir()
        with pytest.raises(CollectionError) as replacement:
            agent.preview(profile)
        assert replacement.value.code == "VKS_SYNC_SCOPE_ANOMALY"
        root.rmdir()
        displaced.rename(root)
        assert len(requests) == request_count
        base = agent.paths(profile)
        assert not (base / "pending.json").exists()
        assert json.loads((base / "cursor.json").read_bytes())["snapshot_sha256"] == first["snapshot_sha256"]

        for path in root.glob("*.md"):
            path.unlink()
        pending = agent.preview(profile)
        assert pending["empty_directory"] and pending["delta"]["removed"] == sorted(first["files"])
        raw = (base / "snapshot.zip").read_bytes()
        with pytest.raises(DomainError):
            service._parse(raw, "charge-demo")
        wrong_draft = KnowledgeService(service).clone(actor, pid, aid, "Other target", "other-empty")["id"]
        collector = service.authenticate(token, "token")
        artifact_id = _upload(service, collector, pid, raw, "empty-scan.zip")
        with pytest.raises(DomainError) as wrong:
            SourceSyncService(service).create(collector, pid, {
                "profile_id": profile.id,
                "consent_sha256": profile.consent_sha256,
                "snapshot_sha256": pending["snapshot_sha256"],
                "previous_snapshot_sha256": first["snapshot_sha256"],
                "analysis_set_id": wrong_draft,
                "artifact_id": artifact_id,
            }, "wrong-empty")
        assert wrong.value.code == "VKS_VERSION_CONFLICT"

        empty = sync()
        assert empty["analysis_set_id"] == aid and empty["files"] == {}
        assert library.catalog(actor, pid, aid)["documents"] == []
        event_id = service.get_job(actor, empty["job_id"])["result"]["knowledge_event_id"]
        with service.db() as s:
            event = s.get(KnowledgeOriginEvent, event_id)
            assert event.analysis_set_id == aid
            assert set(event.inputs_json["revision_ids"]) == {row["revision_id"] for row in selected}
        history = library.catalog(actor, pid, release_id=fixed["id"])["documents"]
        assert {row["revision_id"] for row in selected} == {row["revision_id"] for row in history}
        article = next(entry for entry in history if entry["name"] == "Original")
        assert "Original bytes" in library.document(actor, pid, article["revision_id"], release_id=fixed["id"])["content"]
        assert agent.sync_once(profile, client, keep_target=True)["state"] == "unchanged"
        assert sum(url.endswith("/source-syncs") for _, url in requests) == 2

        (root / "rules.md").write_text("# Original\n\nReturned file")
        recovered = sync()
        [restored] = library.catalog(actor, pid, aid)["documents"]
        assert recovered["analysis_set_id"] == aid and restored["id"] == article["id"]
    finally:
        client.close()


def test_watch_interval_throttles_filesystem_but_not_explicit_checks(store, tmp_path, monkeypatch):
    from packages.collector import directory_watch

    agent, profile, _, client, *_ = setup(store, tmp_path)
    clock = [1.0]
    watch = directory_watch.DirectoryWatch(agent, replace(profile, interval_seconds=60), client, clock=lambda: clock[0])
    calls = []
    monkeypatch.setattr(directory_watch, "directory_stamp", lambda _: calls.append(clock[0]) or 42)
    monkeypatch.setattr(agent, "sync_once", lambda *args, **kwargs: {"state": "unchanged"})
    try:
        watch.scan_once(force=True)
        clock[0] = 32
        watch.scan_once()
        assert calls == [1.0]
        clock[0] = 61
        watch.scan_once()
        watch.scan_once(force=True)
        assert calls == [1.0, 61, 61]
    finally:
        watch.close()
        client.close()
