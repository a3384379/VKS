import hashlib
import os
import secrets
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from vks_api.object_store import ObjectCatalog
from vks_api.service import DomainError, Service
from vks_api.versioning import backup as backup_service, postgres_restore
from vks_api.versioning.backup import Restic, prepare_view, restore_new
from vks_api.versioning.models import ObjectEdge, RetentionRoot
from vks_api.versioning.postgres_restore import _Transaction
from vks_api.versioning.state_tree import StateTree
from vks_api.versioning.storage import StorageService


class DirectorySnapshot:
    snapshot_id = "a" * 64

    def __init__(self, archive):
        self.archive = archive

    def run(self, arguments, *, cwd=None, checkpoint):
        if arguments[0] == "backup":
            shutil.copytree(cwd, self.archive)
            return {"snapshot_id": self.snapshot_id}
        assert arguments[:3] == ["restore", self.snapshot_id, "--target"]
        shutil.copytree(self.archive, Path(arguments[3]) / "restored")


@pytest.fixture
def restic(tmp_path, monkeypatch):
    if executable := os.getenv("VKS_TEST_RESTIC_EXECUTABLE"):
        binary = Path(executable).resolve(strict=True)
        repository = tmp_path / "restic-repository"
        repository.mkdir()
        password = tmp_path / "restic-password"
        password.write_text(secrets.token_urlsafe(32))
        password.chmod(0o600)
        subprocess.run(
            [str(binary), "--repo", str(repository), "--password-file", str(password), "init"],
            check=True, stdout=subprocess.DEVNULL,
        )
        with binary.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        adapter = Restic(binary, repository, password, tmp_path / "restic-cache", checksum)
    else:
        adapter = DirectorySnapshot(tmp_path / "directory-snapshot")
    monkeypatch.setattr(Restic, "from_service", lambda _: adapter)
    return adapter


@pytest.fixture(params=["sqlite", "postgresql"])
def databases(request, tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    if request.param == "sqlite":
        yield f"sqlite:///{source / 'vks.db'}", f"sqlite:///{target / 'vks.db'}", source, target
        return
    if not (url := os.getenv("VKS_TEST_POSTGRES_URL")) or not all(
        shutil.which(cmd) for cmd in ("pg_dump", "pg_restore", "psql")
    ):
        pytest.skip("requires an isolated PostgreSQL server and its client tools")
    base = make_url(url)
    prefix = "vks_restic_" + uuid4().hex[:12]
    source_db, target_db = prefix + "_source", prefix + "_target"
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    monkeypatch.setenv("VKS_AUTO_MIGRATE", "1")
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE {source_db}")
            connection.exec_driver_sql(f"CREATE DATABASE {target_db}")
        yield (
            base.set(database=source_db).render_as_string(hide_password=False),
            base.set(database=target_db).render_as_string(hide_password=False),
            source, target,
        )
    finally:
        with admin.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {source_db}")
            connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {target_db}")
        admin.dispose()


def upload(service, owner, project, raw, name):
    digest = hashlib.sha256(raw).hexdigest()
    session = service.create_upload(owner, project, {
        "filename": name, "media_type": "application/octet-stream", "size_bytes": len(raw), "sha256": digest,
    })
    assert service.put_upload(owner, project, session["upload_session_id"], raw)["complete"]
    return digest


def test_restic_restore_rejects_postgres_query_overrides_before_unpacking(tmp_path):
    adapter = DirectorySnapshot(tmp_path / "missing-archive")
    target = tmp_path / "missing-parent" / "restore"
    with pytest.raises(DomainError, match="不支持 URL 查询参数"):
        restore_new(
            adapter, adapter.snapshot_id, target, "b" * 64,
            database_url="postgresql+psycopg://audit@127.0.0.1:55431/isolated_a?dbname=isolated_b&port=55432",
        )
    assert not target.parent.exists()


def test_restic_restore_clears_omitted_objects_and_unreferenced_dependency_chain(databases, restic, monkeypatch):
    source_db, target_db, source, target = databases
    service = Service(source, source_db)
    rebuilt = None
    try:
        _, owner = service.login(service.bootstrap_token)
        project = service.create_project(owner, {"key": "storage", "name": "灾备恢复"}, "project")["id"]
        service.catalogue_writes = False
        legacy = upload(service, owner, project, b"legacy object", "legacy.bin")
        service.catalogue_writes = True
        (source / "object-storage-format").write_text("vks-catalogue-1\n")
        raw = hashlib.shake_256(b"quarantined file").digest(32 * 1024)
        deleted = b"deletion was claimed" * 2048
        live = upload(service, owner, project, b"protected object" * 2048, "live.bin")
        old = "2000-01-01T00:00:00Z"
        with service.db() as db:
            tree = StateTree(service.objects, db)
            quarantined = service.objects.put(db, raw).hash
            deleting = service.objects.put(db, deleted).hash
            inline = service.objects.put(db, b"unreferenced inline").hash
            parent = tree.put_record("unreferenced file-backed parent" * 4096, dependencies=[quarantined, live])
            ancestor = tree.put_record("unreferenced ancestor")
            db.add(ObjectEdge(parent_hash=ancestor, child_hash=parent))
            db.add(RetentionRoot(kind="restore", owner_id=uuid4().hex, root_hash=ancestor, expires_at=old))
            for key in (quarantined, deleting, inline):
                db.get(ObjectCatalog, key).created_at = old
        storage = StorageService(service)
        plan = storage.prepare_gc(owner)
        assert storage.quarantine(owner, plan["plan_id"], plan["fingerprint"])["objects"] == 3
        with service.db() as db:
            db.get(ObjectCatalog, deleting).quarantined_at = old
        assert [key for key, _, _ in storage._claim_deletions()] == [deleting]
        with service.db() as db:
            row = db.get(ObjectCatalog, quarantined)
            original = service.objects._catalogued_path(row).relative_to(source)
            row = db.get(ObjectCatalog, parent)
            parent_file = service.objects._catalogued_path(row).relative_to(source)
            job = service._new_job(db, owner, project, "instance_backup", {}).id
        service.process_job(job)
        backup = service.get_job(owner, job, project)
        assert backup["state"] == "succeeded", backup
        result = backup["result"]
        if source_db.startswith("postgresql"):
            target_engine = create_engine(target_db)
            try:
                pg_command = postgres_restore._pg_command

                def misdirect_client(action, database_url, **options):
                    return pg_command(action, source_db if action == "psql" else database_url, **options)

                with monkeypatch.context() as redirected:
                    redirected.setattr(postgres_restore, "_pg_command", misdirect_client)
                    with pytest.raises(DomainError, match="客户端未连接到通过预检的 PostgreSQL 数据库"):
                        restore_new(restic, result["snapshot_id"], target, result["manifest_sha256"], database_url=target_db)
                assert not target.exists()

                with target_engine.begin() as connection:
                    assert inspect(connection).get_table_names() == []
                    connection.execute(text("CREATE SCHEMA unrelated"))
                    connection.execute(text("CREATE TABLE unrelated.marker (value integer)"))
                    connection.execute(text("INSERT INTO unrelated.marker VALUES (42)"))

                def fail_after_installing(view, destination):
                    install_directory(view, destination)
                    raise OSError("synthetic late restore failure")

                install_directory = backup_service._install_directory
                with monkeypatch.context() as failure:
                    failure.setattr(backup_service, "_install_directory", fail_after_installing)
                    with pytest.raises(OSError, match="synthetic late restore failure"):
                        restore_new(restic, result["snapshot_id"], target, result["manifest_sha256"], database_url=target_db)
                with target_engine.connect() as connection:
                    assert inspect(connection).get_table_names() == []
                    assert connection.scalar(text("SELECT value FROM unrelated.marker")) == 42
                assert not target.exists()
            finally:
                target_engine.dispose()
        execute = _Transaction.execute

        def lose_commit_ack(transaction, sql, parameters):
            execute(transaction, sql, parameters)
            if sql == "COMMIT":
                raise OSError("synthetic lost commit acknowledgment")

        with monkeypatch.context() as failure:
            if source_db.startswith("postgresql"):
                failure.setattr(_Transaction, "execute", lose_commit_ack)
            restore_new(restic, result["snapshot_id"], target, result["manifest_sha256"], database_url=target_db)

        rebuilt = Service(target, target_db)
        assert rebuilt.bootstrap_token != service.bootstrap_token
        with rebuilt.db() as db:
            for key in (quarantined, deleting, inline, parent, ancestor):
                assert db.get(ObjectCatalog, key) is None
            assert db.get(ObjectCatalog, legacy) is None
            assert db.get(ObjectCatalog, live).state == "available"
            assert rebuilt.objects.read(legacy, session=db) == b"legacy object"
            assert rebuilt.objects.read(live, session=db) == b"protected object" * 2048
            assert db.get(ObjectEdge, (ancestor, parent)) is None
        assert (source / original).is_file() and (source / parent_file).is_file()
        assert not (target / original).exists() and not (target / parent_file).exists()
        _, restored_owner = rebuilt.login(rebuilt.bootstrap_token)
        assert upload(rebuilt, restored_owner, project, raw, "quarantine.bin") == quarantined
        assert upload(rebuilt, restored_owner, project, deleted, "deleting.bin") == deleting
        assert upload(rebuilt, restored_owner, project, b"unreferenced inline", "inline.bin") == inline
        with rebuilt.db() as db:
            assert rebuilt.objects.read(quarantined, session=db) == raw
            assert rebuilt.objects._catalogued_path(db.get(ObjectCatalog, quarantined)).relative_to(target) != original
    finally:
        service.engine.dispose()
        if rebuilt:
            rebuilt.engine.dispose()


def test_restic_backup_rejects_missing_dependencies_of_a_retained_root(tmp_path):
    source = tmp_path / "source"
    service = Service(source, f"sqlite:///{source / 'vks.db'}")
    try:
        with service.db() as db:
            tree = StateTree(service.objects, db)
            child = tree.put_record("unavailable child")
            root = tree.put_record("retained root", dependencies=[child])
            db.add(RetentionRoot(kind="restore", owner_id=uuid4().hex, root_hash=root, expires_at=None))
            row = db.get(ObjectCatalog, child)
            row.state = "quarantined"
            row.quarantined_at = "2000-01-01T00:00:00Z"
        view = tmp_path / "backup"
        view.mkdir()
        with pytest.raises(DomainError, match="已发布的对象依赖无法读取"):
            prepare_view(service, view)
        with service.db() as db:
            assert db.get(ObjectCatalog, root).state == "available"
            assert db.get(ObjectCatalog, child).state == "quarantined"
    finally:
        service.engine.dispose()
