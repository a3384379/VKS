"""Replay historical graph packets into an isolated replica in dependency order."""


from fastapi.testclient import TestClient
from sqlalchemy import select
from vks_api.app import create_app
from vks_api.graph_evolution_models import GraphOfflineReplay
from vks_api.models import Release
from vks_api.versioning.backup import Restic, restore_new, run_backup
from vks_api.versioning.service import VersionService

from tests.recovery.test_restic_quarantine import DirectorySnapshot
from tests.versioning import test_graph_evolution as fixtures
from tests.versioning import test_graph_evolution_revert as restoration
from tests.versioning.test_fixed_library_export import data, login

materials = fixtures.materials
pilot = fixtures.pilot
evolution = fixtures.evolution


def export(case, receipt):
    return data(case["web"].get(case["base"] + f"/revisions/{receipt['revision_id']}/offline-package", params={
        "graph_key": "example", "commit_id": receipt["commit_id"],
    }))


def fork(case, tmp_path, monkeypatch):
    adapter = DirectorySnapshot(tmp_path / "snapshot")
    monkeypatch.setattr(Restic, "from_service", lambda _: adapter)
    return adapter, run_backup(case["service"], case["owner"], "replay-fork", lambda: None)


def replica(case, forked, destination):
    adapter, archive = forked
    restore_new(adapter, archive["snapshot_id"], destination, archive["manifest_sha256"])
    return create_app(destination, enable_worker=False)


def test_dependency_order_and_idempotent_replay_preserve_exact_history(evolution, tmp_path, monkeypatch):
    source = evolution
    backup = fork(source, tmp_path, monkeypatch)
    _, first = fixtures.publish_changes(source, source["query"], [source["changes"][0]], "first-offline-source-change")
    fixtures.save_sources(source, "checkpoint-with-independent-material", extra="# 独立材料\n\n保持过账记录。")
    checkpoint = VersionService(source["service"]).context(source["owner"], source["pid"])["commit_id"]
    assert checkpoint != first["commit_id"]
    apply = fixtures.created(restoration.request_revert(source, {
        **first, "commit_id": checkpoint,
    }, "undo-in-offline-source"))
    compensation = data(restoration.apply_revert(source, apply, "second-offline-source-change"))
    original, reverse = export(source, first), export(source, compensation)
    assert reverse["previous_graph_ref"] == original["selection_sha256"]
    assert original["selection_sha256"] in reverse["history_graph_refs"]

    copied = replica(source, backup, tmp_path / "replica")
    endpoint = source["base"] + "/offline-replays"
    with TestClient(copied) as web:
        csrf = login(web)
        headers = {"X-CSRF-Token": csrf}
        target = {**source, "web": web}
        initial = restoration.scene(target)
        waiting = data(web.post(endpoint, json=reverse, headers=headers))
        assert waiting["state"] == "waiting" and waiting["pending"] == ["previous_revision"]
        retry = endpoint + "/" + waiting["operation_id"] + "/retry"
        assert data(web.get(endpoint + "/" + waiting["operation_id"])) == waiting
        assert data(web.post(retry, headers=headers))["pending"] == ["previous_revision"]
        assert restoration.scene(target) == initial

        tampered = {**original, "graph_archive": "{}"}
        response = web.post(endpoint, json=tampered, headers=headers)
        assert response.status_code == 422
        assert restoration.scene(target) == initial

        first_receipt = data(web.post(endpoint, json=original, headers=headers))
        assert first_receipt["state"] == "applied"
        assert first_receipt["commit_id"] != first["commit_id"]
        assert first_receipt["selection_sha256"] == original["selection_sha256"]
        assert data(web.post(endpoint, json=original, headers=headers)) == first_receipt
        assert web.post(endpoint, json={**original, "graph_archive": "{}"}, headers=headers).status_code == 409
        assert fixtures.RULE in restoration.action(restoration.scene(target), "secret_step")

        reversed_receipt = data(web.post(retry, headers=headers))
        assert reversed_receipt["state"] == "applied"
        assert reversed_receipt["commit_id"] != compensation["commit_id"]
        assert reversed_receipt["selection_sha256"] == reverse["selection_sha256"]
        assert data(web.post(retry, headers=headers)) == reversed_receipt
        assert restoration.scene(target) == restoration.scene(source) == initial
        path = source["base"] + f"/revisions/{compensation['revision_id']}/facts"
        params = {"analysis_set_id": source["aid"], "graph_key": "example"}
        assert data(web.get(path, params=params)) == data(source["web"].get(path, params=params))
        assert export(target, {**compensation, "commit_id": reversed_receipt["commit_id"]}) == reverse
        with copied.state.service.Session() as session:
            rows = list(session.scalars(select(GraphOfflineReplay)))
            assert len(rows) == 2 and all(row.packet is None for row in rows)
    copied.state.service.engine.dispose()


def test_diverged_replica_stages_conflict_and_keeps_its_current_graph(evolution, tmp_path, monkeypatch):
    source = evolution
    backup = fork(source, tmp_path, monkeypatch)
    _, first = fixtures.publish_changes(source, source["query"], [source["changes"][0]], "transfer-from-producer")
    packet = export(source, first)
    copied = replica(source, backup, tmp_path / "replica")
    root = f"/api/v5/projects/{source['pid']}"
    endpoint = source["base"] + "/offline-replays"
    with TestClient(copied) as web:
        csrf = login(web)

        def post(path, body, key):
            return web.post(root + path, json=body, headers={"X-CSRF-Token": csrf, "Idempotency-Key": key})

        target = {**source, "web": web, "post": post}
        rule = {**source["changes"][0], "condition": None, "source": source["changes"][3]["source"]}
        fixtures.publish_changes(target, source["query"], [rule], "independent-local-graph-change")
        diverged = restoration.scene(target)
        reply = data(web.post(endpoint, json=packet, headers={"X-CSRF-Token": csrf}))
        assert reply["state"] == "conflict" and not reply["commit_id"]
        assert restoration.scene(target) == diverged
        assert fixtures.RETRY in restoration.action(diverged, "secret_step")

        owner = copied.state.service.authenticate(web.cookies.get("vks_session"), "session")
        token = copied.state.service.create_token(owner, source["pid"], {"name": "graph read only", "scopes": ["knowledge:read"]})
        restricted = web.get(endpoint + "/" + reply["operation_id"], headers={"Authorization": "Bearer " + token["token"]})
        assert restricted.status_code == 403
    copied.state.service.engine.dispose()


def test_replay_relinks_exact_saved_root_and_defers_a_material_root_that_has_not_arrived(evolution, tmp_path, monkeypatch):
    source = evolution
    service, owner, pid = (source[key] for key in ("service", "owner", "pid"))
    versions = VersionService(service)
    existing = versions.context(owner, pid)["commit_id"]
    backup = fork(source, tmp_path, monkeypatch)
    saved = versions.save_named(owner, pid, {"name": "在副本之后命名的资料版", "commit_id": existing}, None, "late-label")
    first_query = {**source["query"], "target_release_id": saved["release_id"]}
    _, first = fixtures.publish_changes(source, first_query, [source["changes"][0]], "late-named-root")

    new_scope = fixtures.save_sources(source, "新增了目标实例没有的资料", extra="# 独立资料\n\n现场通知使用新的记录。")
    extra = {**source["changes"][0], "source": source["changes"][3]["source"], "condition": None}
    _, second = fixtures.publish_changes(source, new_scope, [extra], "not-yet-synced-material-root")
    available, unavailable = export(source, first), export(source, second)
    assert available["versions"] == [{"id": saved["release_id"], "root_sha256": saved["root_hash"]}]

    copied = replica(source, backup, tmp_path / "replica")
    endpoint = source["base"] + "/offline-replays"
    with TestClient(copied) as web:
        headers = {"X-CSRF-Token": login(web)}
        target = {**source, "web": web}
        assert data(web.post(endpoint, json=unavailable, headers=headers))["pending"] == ["source_version"]
        initial = restoration.scene(target)
        reply = data(web.post(endpoint, json=available, headers=headers))
        assert reply["state"] == "applied"
        assert export(target, {**first, "commit_id": reply["commit_id"]}) == available
        assert restoration.scene(target) != initial
        assert data(web.post(endpoint + f"/{unavailable['operation_id']}/retry", headers=headers))["pending"] == ["source_version"]
        assert fixtures.RETRY not in restoration.action(restoration.scene(target), "secret_step")
        with copied.state.service.Session() as session:
            assert session.get(Release, saved["release_id"]).root_hash == saved["root_hash"]
            assert session.get(Release, new_scope["target_release_id"]) is None
    copied.state.service.engine.dispose()


def test_studio_exports_and_replays_through_file_controls(evolution, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    source = evolution
    backup = fork(source, tmp_path, monkeypatch)
    _, saved = fixtures.publish_changes(source, source["query"], [source["changes"][0]], "browser-offline-file")
    copied = replica(source, backup, tmp_path / "replica")
    file = tmp_path / "graph-offline.json"
    scope = f"/#project={source['pid']}&analysis={source['aid']}"
    exporter, importer = tmp_path / "export-ui", tmp_path / "import-ui"
    exporter.mkdir()
    importer.mkdir()

    def login_browser(page):
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()

    with (
        native_studio(source["web"].app, exporter, monkeypatch) as source_url,
        native_studio(copied, importer, monkeypatch) as target_url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        before = browser.new_page(viewport={"width": 390, "height": 844})
        before.goto(source_url + scope + "&view=versions&version_tab=history&version_read=yes"
                    f"&selected_commit={saved['commit_id']}&history_domain=graphs&history_object=example")
        login_browser(before)
        with before.expect_download() as download:
            before.get_by_role("button", name="导出图谱离线修订", exact=True).click()
        download.value.save_as(file)

        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(target_url + scope + "&view=business-graphs&graph_diagnostic=1")
        login_browser(page)
        page.get_by_role("button", name="重放离线修订", exact=True).click()
        dialog = page.get_by_role("dialog", name="重放图谱离线修订", exact=True)
        dialog.get_by_label("图谱离线修订文件").set_input_files(file)
        dialog.get_by_role("button", name="提交重放", exact=True).click()
        expect(dialog.get_by_text("example · 已重放", exact=True)).to_be_visible(timeout=30000)
        dialog.get_by_role("button", name="关闭", exact=True).click()
        page.get_by_role("button", name="重放离线修订", exact=True).click()
        expect(dialog.get_by_text(saved["revision_id"], exact=True)).to_be_visible()
    copied.state.service.engine.dispose()


def test_sync_session_links_only_complete_replays_and_retry_keeps_the_same_operation(evolution, tmp_path, monkeypatch):
    from vks_api.integration_models import OperationLink, SyncOperation

    source = evolution
    backup = fork(source, tmp_path, monkeypatch)
    _, first = fixtures.publish_changes(source, source["query"], [source["changes"][0]], "sync-producer-change")
    apply = fixtures.created(restoration.request_revert(source, first, "sync-undo-preview"))
    reverse = data(restoration.apply_revert(source, apply, "sync-producer-undo"))
    first_packet, reverse_packet = export(source, first), export(source, reverse)

    copied = replica(source, backup, tmp_path / "replica")
    service = copied.state.service
    _, owner = service.login(service.bootstrap_token)
    token = service.create_token(owner, source["pid"], {
        "name": "Offline sync fixture", "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"],
    })
    auth = {"Authorization": "Bearer " + token["token"]}
    prefix = f"/api/v5/projects/{source['pid']}/integrations/sync-sessions"
    endpoint = source["base"] + "/offline-replays"
    with TestClient(copied) as web:
        synced = fixtures.created(web.post(prefix, json={"title": "同步离线图谱"},
                                           headers={**auth, "Idempotency-Key": "offline-sync"}))["id"]
        headers = {**auth, "X-VKS-Sync-Session": synced}
        assert data(web.post(endpoint, json=reverse_packet, headers=headers))["state"] == "waiting"
        with service.Session() as session:
            [operation] = session.scalars(select(SyncOperation).where(SyncOperation.sync_id == synced)).all()
            assert operation.state == "failed" and operation.error_code == "VKS_DEPENDENCY_UNAVAILABLE"
            assert session.scalar(select(OperationLink.id).where(OperationLink.sync_id == synced)) is None

        original = data(web.post(endpoint, json=first_packet, headers=headers))
        retry = endpoint + f"/{reverse_packet['operation_id']}/retry"
        restored = data(web.post(retry, headers=headers))
        assert original["state"] == restored["state"] == "applied"
        assert data(web.post(retry, headers=headers)) == restored
        closed = data(web.post(prefix + f"/{synced}/complete", json={"completion_key": "offline-sync-complete"}, headers=auth))
        assert closed["state"] == "completed"
        with service.Session() as session:
            operations = session.scalars(select(SyncOperation).where(SyncOperation.sync_id == synced)).all()
            assert len(operations) == 2 and all(item.state == "succeeded" for item in operations)
            graph_links = session.scalars(select(OperationLink).where(
                OperationLink.sync_id == synced, OperationLink.target_kind == "graph",
            )).all()
            assert {(item.target_id, item.digest) for item in graph_links} == {
                (payload["operation_id"], payload["graph_sha256"]) for payload in (first_packet, reverse_packet)
            }
    service.engine.dispose()
