from vks_api.models import Audit

"Opt-in real PostgreSQL tests. Use an isolated migrated DB via VKS_TEST_POSTGRES_URL."
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event, Lock
from uuid import uuid4
import os
import pytest
from sqlalchemy import select
from vks_api.models import Job, Release
from vks_api.service import Service, DomainError


@pytest.fixture(scope="session")
def postgres_store(tmp_path_factory):
    return tmp_path_factory.mktemp("pg-store")


@pytest.fixture
def postgres(postgres_store):
    url = os.getenv("VKS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set VKS_TEST_POSTGRES_URL to an isolated migrated PostgreSQL database")
    directory = postgres_store
    service = Service(directory, url)
    _, owner = service.login(service.bootstrap_token)
    project = service.create_project(
        owner, {"key": "pg-" + uuid4().hex, "name": "PostgreSQL synthetic verification"}, "create-" + uuid4().hex
    )
    second = Service(directory, url)
    yield (service, second, owner, project)
    service.stop_worker()
    second.stop_worker()
    service.engine.dispose()
    second.engine.dispose()


def import_demo(service, owner, project):
    job = service.demo_import(owner, project["id"], "demo")
    service.process_job(job["id"])
    result = service.get_job(owner, job["id"])
    assert result["state"] == "succeeded", result
    return service.workspace(owner, project["id"], result["result"]["analysis_set_id"])


def test_postgres_catalogued_material_receipts_and_external_evidence(postgres):
    from hashlib import sha256

    from vks_api.materials import ActivateMaterials, MaterialService, SaveMaterialVersion
    from vks_api.models import Analysis, Evidence, Selection
    from vks_api.versioning.service import VersionService

    from tests.interactive import test_materials
    from tests.versioning.test_post_merge_audit import inventory

    service, other, owner, project = postgres
    service.catalogue_writes = other.catalogue_writes = True
    pid = project["id"]
    materials = MaterialService(service)
    aid = materials.open(owner, pid)["analysis_set_id"]
    staged = test_materials.stage(service, owner, materials, pid, aid, "documents", "# Guide\n\n## Chapter\n\nOld proof")
    expected = test_materials.selected(service, owner, pid, aid)["selection_version"]
    activation = ActivateMaterials(
        analysis_set_id=aid, revision_ids=[staged["revision_id"]], prepared=True,
        preparation_keys=[staged["storage_write"]["preparation_key"]],
    )
    receipt = materials.activate(owner, pid, activation, str(expected), "postgres-activate")["storage_write"]
    [history] = materials.history(owner, pid, aid)["updates"]
    assert history["commit_id"] == receipt["commit_id"] and history["upload_bytes"] > 0
    scope = test_materials.selected(service, owner, pid, aid)
    [doc] = scope["documents"]
    versions = VersionService(service)
    generation = versions.context(owner, pid)["workspace_generation"]
    result = versions.save_document(owner, pid, doc["id"], {
        "analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": "# Guide\n\n## Chapter\n\nNew proof",
    }, "1", generation, "postgres-edit")
    assert result["commit"]["new_stored_bytes"] > 0
    with service.db() as session:
        evidence = list(session.scalars(select(Evidence).where(
            Evidence.analysis_set_id == aid, Evidence.stable_key.startswith("document-edit."),
        )))
        assert evidence and all(row.external_excerpt_hash and not row.inline_excerpt for row in evidence)
        assert any("New proof" in row.excerpt for row in evidence)
    before = inventory(service, Analysis, Selection, Evidence)
    form = SaveMaterialVersion(analysis_set_id=aid, name="Pinned")
    named = materials.save_workspace_version(owner, pid, form, "postgres-pin")
    assert named["storage_format"] == "state_root"
    assert inventory(service, Analysis, Selection, Evidence) == before
    assert versions.document(owner, pid, doc["id"], release_id=named["id"])["markdown"].endswith("New proof")

    # Independent writers may upload the same bytes in different projects.
    # Only the transaction which installs the object can attribute those bytes.
    other_project = other.create_project(owner, {"key": "second-" + uuid4().hex, "name": "Second tenant"}, "new-project")
    raw = b"Independent PostgreSQL concurrent upload"
    payload = {"filename": "same.txt", "size_bytes": len(raw), "sha256": sha256(raw).hexdigest(), "media_type": "text/plain"}
    gate = Barrier(2)

    def upload(instance, project_id):
        session = instance.create_upload(owner, project_id, payload)
        gate.wait()
        return instance.put_upload(owner, project_id, session["upload_session_id"], raw)["new_stored_bytes"]

    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(upload, svc, target) for svc, target in ((service, pid), (other, other_project["id"]))]
        assert sorted(job.result(timeout=15) for job in jobs) == [0, len(raw)]


def test_postgres_import_review_publish_and_immutable_read(postgres):
    service, second, owner, project = postgres
    workspace = import_demo(service, owner, project)
    assert {"handler_of", "maps_to_sql", "documents"} <= {r["relation_type"] for r in workspace["relations"]}
    for relation in workspace["relations"]:
        service.set_relation_state(owner, relation["id"], {"excluded": "confirm" == "reject"}, relation["row_version"])
    candidate = service.save_snapshot(
        owner, project["id"], {"analysis_set_id": workspace["selected_analysis_set"]["id"]}, "precheck"
    )
    release = candidate
    assert (
        second.workspace(owner, project["id"], release_id=release["id"])["selected_release"]["manifest_sha256"]
        == release["manifest_sha256"]
    )
    assert candidate["id"] == release["id"]
    with second.db() as session:
        rows = session.scalars(select(Release).where(Release.project_id == project["id"])).all()
        assert len(rows) == 1


def test_postgres_reference_patch_and_fixed_snapshot_do_not_mix_generations(postgres):
    from vks_api.document_references import DocumentReferenceService
    from vks_api.materials import MaterialService
    from tests.interactive import test_materials
    from tests.interactive.test_document_navigation import zip_docs

    service, second, owner, project = postgres
    pid = project["id"]
    manager = MaterialService(service)
    aid = manager.open(owner, pid)["analysis_set_id"]
    raw = zip_docs([
        ("source.md", "# Entry\n\nRead [limits](rules.md#limits)."),
        ("rules.md", "# Rules\n\n## Limits\n\nLimit before charges."),
    ])
    prepared = test_materials.stage(service, owner, manager, pid, aid, "documents", raw, filename="pg-references.zip")
    test_materials.activate(service, owner, manager, pid, aid, [prepared])
    catalog = test_materials.selected(service, owner, pid, aid)
    source = next(row for row in catalog["documents"] if row["name"] == "Entry")
    doc, rev = source["id"], source["revision_id"]
    exact = {"document_id": doc, "revision_id": rev}
    shared = DocumentReferenceService(service)
    original = shared.query(owner, pid, {**exact, "analysis_set_id": aid})
    occurrence = original["items"][0]
    assert occurrence["resolution_status"] == "resolved"
    fixed = manager.checkpoint(owner, pid, aid, "Frozen refs", str(uuid4()))
    draft = service.get_document(owner, doc, rev)
    start = Barrier(2)

    def patch(instance, operation):
        start.wait(timeout=5)
        try:
            return instance.save_document(owner, doc, {
                "analysis_set_id": aid, "base_revision_id": rev, "markdown": draft["markdown"],
                "expected_selection_version": catalog["selection_version"],
                "reference_patches": [{
                    "op": operation, "reference_id": occurrence["reference_id"],
                    "expected_source_declaration_sha256": occurrence["source_declaration_sha256"],
                }],
            }, draft["row_version"])
        except DomainError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(patch, instance, "exclude") for instance in (service, second)]
        results = [future.result(timeout=20) for future in pending]
    assert [r for r in results if isinstance(r, int)] == [412]
    snapshot = shared.query(owner, pid, {**exact, "release_id": fixed["id"]})
    assert snapshot["items"][0]["reference_id"] == occurrence["reference_id"]
    assert not snapshot["items"][0]["excluded"]
    repaired = next(row for row in results if isinstance(row, dict))
    current = shared.query(owner, pid, {
        "analysis_set_id": aid, "document_id": doc, "revision_id": repaired["entity_revision_id"],
        "include_excluded": True,
    })
    assert current["generation"] != snapshot["generation"]
    assert current["items"][0]["excluded"]


def test_postgres_concurrent_review_returns_one_version_conflict(postgres):
    service, second, owner, project = postgres
    workspace = import_demo(service, owner, project)
    relation = workspace["relations"][0]
    start = Barrier(2)

    def review(instance, decision):
        start.wait(timeout=5)
        try:
            return instance.set_relation_state(
                owner, relation["id"], {"excluded": decision == "reject"}, relation["row_version"]
            )
        except DomainError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(review, service, "confirm"), pool.submit(review, second, "reject")]
        results = [future.result(timeout=10) for future in futures]
    assert sum((isinstance(result, dict) for result in results)) == 1
    assert 412 in results
    with service.db() as session:
        reviews = session.scalars(select(Audit).where(Audit.resource_id == relation["id"])).all()
        assert len(reviews) == 1


def test_postgres_duplicate_dispatch_claims_one_attempt(postgres):
    service, second, owner, project = postgres
    job = service.demo_import(owner, project["id"], "dispatch")
    parsing = Event()
    release = Event()
    call_lock = Lock()
    calls = []
    original = service._parse

    def delayed(*args):
        with call_lock:
            calls.append(1)
        result = original(*args)
        parsing.set()
        assert release.wait(timeout=5)
        return result

    service._parse = delayed
    second._parse = delayed
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.process_job, job["id"])
        assert parsing.wait(timeout=5)
        duplicate = pool.submit(second.process_job, job["id"])
        duplicate.result(timeout=5)
        release.set()
        first.result(timeout=5)
    assert len(calls) == 1
    assert service.get_job(owner, job["id"])["attempt"] == 1
    assert service.get_job(owner, job["id"])["state"] == "succeeded"


def test_postgres_same_import_idempotency_key_returns_same_job(postgres):
    service, second, owner, project = postgres
    path = Path(__file__).resolve().parents[2] / "fixtures/charge-demo.vksbundle.zip"
    first = service.demo_import(owner, project["id"], "upload-fixture")
    with service.db() as session:
        payload = session.get(Job, first["id"]).input_json
    start = Barrier(2)

    def enqueue(instance):
        start.wait(timeout=5)
        return instance.import_bundle(owner, project["id"], payload, "same-key")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(enqueue, instance) for instance in (service, second)]
        results = [future.result(timeout=10) for future in futures]
    assert results[0]["id"] == results[1]["id"]
    conflict = dict(payload, kind="bundle", artifact_ids=["different"])
    with pytest.raises(DomainError):
        service.import_bundle(owner, project["id"], conflict, "same-key")


def test_postgres_model_usage_reservations_are_atomic_without_quotas(postgres):
    from vks_api.ai_gateway import AiService, PolicyInput, ModelLedger

    service, second, owner, project = postgres
    config = PolicyInput(max_output_tokens=100, daily_token_limit=2200).model_dump()
    start = Barrier(3)

    def reserve(instance):
        start.wait(timeout=5)
        try:
            return AiService(instance).reserve(owner, project["id"], config, 1000)
        except DomainError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [
            f.result(timeout=10)
            for f in [pool.submit(reserve, service), pool.submit(reserve, second), pool.submit(reserve, service)]
        ]
    assert len(results) == 3 and all(isinstance(x, str) for x in results)
    with service.db() as session:
        ledger = session.scalar(select(ModelLedger).where(ModelLedger.project_id == project["id"]))
        assert ledger.reserved_tokens == 3300 and ledger.spent_tokens == 0


def complete_after_peer_commit(service, usage_id, batch_write, peer_write):
    from vks_api.inference_pipeline import InferencePipeline

    batch_ready = Event()
    peer_done = Event()

    def write_after_prefetch():
        batch_ready.set()
        assert peer_done.wait(timeout=12)
        return batch_write()

    with InferencePipeline(2, service=service) as pipeline, ThreadPoolExecutor(max_workers=1) as pool:
        batch = pool.submit(pipeline.complete, write_after_prefetch, usage_id=usage_id)
        try:
            assert batch_ready.wait(timeout=12)
            peer = peer_write()
        finally:
            peer_done.set()
        return batch.result(timeout=12), peer


def test_postgres_ai_batch_replays_concurrent_idempotency_receipt(postgres):
    from vks_api.ai_gateway import AiService, PolicyInput

    service, second, owner, project = postgres
    pid = project["id"]
    usage = AiService(service).reserve(owner, pid, PolicyInput().model_dump(), 100)
    attempts = []

    def save(instance, source):
        def write():
            attempts.append(source)
            return {"written": source}

        with instance.db() as session:
            return instance.idem(session, owner, pid, "interactive.binding.save", "assistant." + usage, {}, write)

    batch, peer = complete_after_peer_commit(
        service, usage, lambda: save(service, "batch"), lambda: save(second, "peer")
    )
    assert batch == peer == {"written": "peer"}
    assert attempts == ["peer"]


def test_postgres_ai_batch_preserves_concurrent_ledger_settlement(postgres):
    from vks_api.ai_gateway import AiService, ModelLedger, ModelUsage, PolicyInput

    service, second, owner, project = postgres
    pid = project["id"]
    config = PolicyInput(input_rate_micro_per_million=1_000_000, output_rate_micro_per_million=1_000_000).model_dump()
    ai = AiService(service)
    batch_usage, peer_usage = [ai.reserve(owner, pid, config, 100) for _ in range(2)]
    complete_after_peer_commit(
        service, batch_usage,
        lambda: ai.settle(batch_usage, config, 100, 20, "succeeded"),
        lambda: AiService(second).settle(peer_usage, config, 50, 10, "succeeded"),
    )
    with service.db() as session:
        usages = session.scalars(select(ModelUsage).where(ModelUsage.project_id == pid))
        assert sorted((u.state, u.input_tokens, u.output_tokens) for u in usages) == [
            ("succeeded", 50, 10), ("succeeded", 100, 20),
        ]
        ledger = session.scalar(select(ModelLedger).where(ModelLedger.project_id == pid))
        assert (ledger.reserved_tokens, ledger.reserved_cost_micro) == (0, 0)
        assert (ledger.spent_tokens, ledger.spent_cost_micro) == (180, 180)


def test_postgres_readonly_graph_search_snapshot_and_current_permissions(postgres):
    service, second, owner, project = postgres
    w = import_demo(service, owner, project)
    for relation in w["relations"]:
        service.set_relation_state(owner, relation["id"], {"excluded": "confirm" == "reject"}, relation["row_version"])
    candidate = service.save_snapshot(
        owner, project["id"], {"analysis_set_id": w["selected_analysis_set"]["id"]}, "read-candidate"
    )
    ticket = None
    released = candidate
    action = w["actions"][0]["entity_id"]
    rid = released["id"]
    before = service.action_context(owner, project["id"], action, release_id=rid, depth=3, max_nodes=100)
    token = service.create_token(
        owner, project["id"], {"name": "readonly", "scopes": ["knowledge:read"], "expires_in_days": 1}
    )
    actor = second.authenticate(token["token"], "token")
    limited = second.action_context(actor, project["id"], action, release_id=rid, depth=3, max_nodes=100)
    assert limited["release_id"] == rid
    assert second.search(actor, project["id"], {"query": "开票", "release_id": rid})
    limited_graph = second.graph(actor, project["id"], action, release_id=rid, depth=3, max_nodes=100)
    assert not any((e["type"] in ("symbol", "sql", "table") for e in limited_graph["nodes"]))
    again = service.action_context(owner, project["id"], action, release_id=rid, depth=3, max_nodes=100)
    assert {e["id"] for e in before["evidence"]} == {e["id"] for e in again["evidence"]}
    service.revoke_token(owner, project["id"], token["id"])
    with pytest.raises(DomainError):
        second.graph(actor, project["id"], action, release_id=rid)


def test_postgres_workbench_concurrent_schema_cas_and_change_set_replay(postgres):
    from vks_api.document_change_sets import ChangeSetService
    from vks_api.knowledge_properties import PropertySchemaWrite, freeze_property_schema, save_property_schema
    from vks_api.materials import MaterialService

    from tests.documents.test_change_sets import _apply, _scope, _write
    from tests.documents.test_reference_core import documents, install

    service, second, actor, project = postgres
    pid = project["id"]
    manager = MaterialService(service)
    aid = manager.open(actor, pid)["analysis_set_id"]
    work = service, actor, pid, aid, manager
    install(work, {"a.md": "# Alpha\n\nOld. [Next](b.md#Beta)\n", "b.md": "# Beta\n\nOld.\n"})
    with service.Session() as s:
        initial = freeze_property_schema(s, pid)
    gate = Barrier(2)

    def write_schema(instance, index):
        form = PropertySchemaWrite.model_validate({
            "expected_schema_version": initial["schema_version"],
            "properties": initial["properties"] + [{
                "property_id": f"pg_{index}", "key": f"pg_{index}", "label": f"测试字段 {index}", "type": "text",
            }],
        })
        gate.wait()
        try:
            return save_property_schema(instance, actor, pid, form, f"schema-{index}")["schema_version"]
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(write_schema, instance, index) for index, instance in enumerate((service, second))]
        assert set(job.result() for job in pending) == {2, "VKS_VERSION_CONFLICT"}

    old = documents(work)
    request = _scope(work, [
        _write(work, old["Alpha"], "# Alpha\n\nNew [Next](b.md#Beta).\n"),
        _write(work, old["Beta"], "# Beta\n\nNew.\n"),
    ])
    plan = ChangeSetService(service).prepare(actor, pid, request, "pg-prepare")
    key = "same-apply"
    gate = Barrier(2)

    def commit(instance):
        gate.wait()
        return ChangeSetService(instance).apply(actor, pid, plan["change_set_id"], _apply(plan), key)

    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(commit, instance) for instance in (service, second)]
        first, replay = [job.result() for job in results]
    assert first == replay
    assert first["state"] == "applied" and len(first["receipts"][0]["new_revision_ids"]) == 2


def test_postgres_migration_binds_client_before_importing_and_reuses_source_digest(tmp_path, monkeypatch):
    import hashlib
    import shutil

    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.engine import make_url
    from vks_api.versioning import migrate, postgres_restore

    if not (url := os.getenv("VKS_TEST_POSTGRES_URL")) or not shutil.which("psql"):
        pytest.skip("requires an isolated PostgreSQL server and psql")
    base = make_url(url)
    database = "migration_" + uuid4().hex[:12]
    expected, redirected = f"{database}_target", f"{database}_other"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    expected_url, redirected_url = (base.set(database=name) for name in (expected, redirected))
    target = create_engine(expected_url)
    other = create_engine(redirected_url)
    script = (
        "SET search_path = '';\n"
        "CREATE TABLE public.import_probe (value text NOT NULL);\n"
        "COPY public.import_probe (value) FROM stdin;\n迁移内容\n\\.\n"
    ).encode()
    snapshot = tmp_path / "legacy.sql"
    snapshot.write_bytes(script)
    digest = hashlib.sha256(script).hexdigest()
    upgrades = []
    # This fixture exercises the PostgreSQL import phase with a minimal dump.
    # Production Alembic upgrades require the full 4.1 application schema.
    monkeypatch.setattr(migrate.alembic, "upgrade", lambda config, head: upgrades.append((config.attributes, head)))
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE {expected}")
            connection.exec_driver_sql(f"CREATE DATABASE {redirected}")

        command = postgres_restore._pg_command

        def redirect(action, database_url, *, container=None):
            assert container == "synthetic-tool-container"
            return command(action, redirected_url)

        with monkeypatch.context() as misplaced:
            misplaced.setattr(postgres_restore, "_pg_command", redirect)
            with pytest.raises(DomainError, match="客户端未连接到通过预检的 PostgreSQL 数据库"):
                migrate._prepare_postgres(snapshot, expected_url, digest, "synthetic-tool-container", lambda: None)
        for engine in (target, other):
            with engine.connect() as connection:
                assert not inspect(connection).get_table_names(schema="public")
                assert not inspect(connection).has_table("source_snapshot", schema="vks_migration")
        assert not upgrades

        migrate._prepare_postgres(snapshot, expected_url, digest, None, lambda: None)
        migrate._prepare_postgres(snapshot, expected_url, digest, None, lambda: None)
        assert snapshot.read_bytes() == script
        assert [head for _, head in upgrades] == ["head", "head"]
        with target.connect() as connection:
            assert connection.scalar(text("SELECT value FROM public.import_probe")) == "迁移内容"
            assert connection.scalar(text("SELECT digest FROM vks_migration.source_snapshot")) == digest
        with pytest.raises(DomainError, match="另一个迁移快照"):
            migrate._prepare_postgres(snapshot, expected_url, "0" * 64, None, lambda: None)
    finally:
        target.dispose()
        other.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {expected}")
            connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {redirected}")
        admin.dispose()


def test_postgres_fixed_export_keeps_original_commit_during_concurrent_publish(postgres):
    from vks_api.materials import MaterialService
    from vks_api.readonly_export import decode_envelope
    from vks_api.versioning import library_exports
    from vks_api.versioning.service import VersionService
    from vks_api.versioning.storage import StorageService

    from tests.interactive import test_materials

    service, other, owner, project = postgres
    service.catalogue_writes = other.catalogue_writes = True
    pid = project["id"]
    manager = MaterialService(service)
    aid = manager.open(owner, pid)["analysis_set_id"]
    _, source = test_materials.install(service, owner, manager, pid, aid)
    versions = VersionService(service)
    choice = library_exports.context(versions, owner, pid)
    later = test_materials.stage(
        other, owner, MaterialService(other), pid, aid, "documents",
        "# A different guide", package_id=source["package_id"],
    )
    barrier = Barrier(2)

    def publish():
        barrier.wait(timeout=5)
        test_materials.activate(other, owner, MaterialService(other), pid, aid, [later])

    def queue():
        barrier.wait(timeout=5)
        return library_exports.enqueue(
            versions, owner, pid,
            {"commit_id": choice["commit_id"], "local_vectors": False, "include_source": True, "document_mode": "project"},
            "pg-fixed-export",
        )

    with ThreadPoolExecutor(max_workers=2) as threads:
        queued, saved = threads.submit(queue), threads.submit(publish)
        job = queued.result(timeout=10)
        saved.result(timeout=10)

    assert library_exports.context(versions, owner, pid)["commit_id"] != choice["commit_id"]
    assert StorageService(other).prepare_retention(owner, pid, [choice["commit_id"]])["protected_count"] == 1
    other.process_job(job["id"])
    result = other.get_job(owner, job["id"])
    assert result["state"] == "succeeded", result
    raw, _ = service.download_export(owner, pid, job["id"])
    payload = decode_envelope(raw)[1]
    assert payload["snapshot"]["commit_id"] == choice["commit_id"]
    assert "删除前检查引用" in payload["documents"][0]["markdown"]
