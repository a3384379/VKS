"""Build a verified 5.0 catalogue in a new directory from a 4.1 snapshot."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from alembic import command as alembic
from alembic.config import Config
from sqlalchemy import LargeBinary, cast, create_engine, func, inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from scripts.backup_restore import _backup_rag, _pg_command, _reference_keys, _release_manifests, _restore_rag

from ..models import Evidence, Release, Revision
from ..object_store import CorruptObject, ObjectCatalog, ObjectStore
from ..service import DomainError, Service
from .backup import (
    _check_checkpoint_objects,
    _check_postgres,
    _check_sqlite,
    _digest,
    _entry,
    _install_directory,
    _path,
    _regular,
)
from .models import LegacyReleaseRoot, RetentionRoot, RevisionPayload
from .postgres_restore import bound_postgres_transaction
from .state_tree import StateTree, encode

FORMAT = "vks.legacy-migration.v2"
MARKER = "vks-migration.json"
STORAGE_MARKER = "object-storage-format"
STORAGE_FORMAT = "vks-catalogue-1"
GRAPH_FOLDERS = ("projects", "generated", "releases", "authored", "impacts")
BATCH = 100
LARGE_TEXT_BYTES = 64 * 1024
PAYLOAD_BATCH = 16
PG_MARKER = "vks_migration.source_snapshot"
LARGE_TEXT = {
    Revision: {"content": "external_content_hash"},
    Evidence: {"excerpt": "external_excerpt_hash", "claim": "external_claim_hash"},
}


def _error(message, *, status=409, details=None):
    return DomainError("VKS_MIGRATION_BLOCKED", message, status, details)


def _write_json(path, report):
    _write_marker(path, encode(report))


def _write_marker(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".migration-", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            output.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _stage_file(source, target):
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=".migration-file-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output, _regular(source).open("rb") as input_file:
            shutil.copyfileobj(input_file, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _graph_inventory(graph_dir):
    if graph_dir.is_symlink():
        raise _error("图谱目录不能是符号链接")
    files = list(graph_dir.glob("*.json"))
    for folder in GRAPH_FOLDERS:
        files.extend((graph_dir / folder).rglob("*.json"))
    return [
        _entry(
            _regular(_path(graph_dir, path.relative_to(graph_dir).as_posix())), path.relative_to(graph_dir).as_posix()
        )
        for path in sorted(files)
    ]


def _large_text_inventory(connection, *, postgres):
    columns = {
        "entity_revision": ("content",),
        "evidence": ("excerpt", "claim"),
    }
    result = {}
    for table, names in columns.items():
        for name in names:
            size = f"octet_length({name})" if postgres else f"length(CAST({name} AS BLOB))"
            count, raw = connection(
                f"SELECT count(*), coalesce(sum({size}), 0) FROM {table} WHERE {size} > {LARGE_TEXT_BYTES}"
            ).fetchone()
            result[f"{table}.{name}"] = {"rows": int(count), "raw_bytes": int(raw)}
    return result


def _source_database(root, snapshot, database_url, pg_tools_container):
    if database_url:
        engine = create_engine(database_url)
        try:
            with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                exported = conn.scalar(text("SELECT pg_export_snapshot()"))
                rows, catalog = _check_postgres(conn)
                payloads = _large_text_inventory(conn.exec_driver_sql, postgres=True)
                command, environment = _pg_command(
                    "pg_dump", database_url, container=pg_tools_container, snapshot=exported
                )
                command.remove("--format=custom")
                command.extend(("--format=plain", "--restrict-key=VKS5LegacySnapshot"))
                with snapshot.open("wb") as destination:
                    result = subprocess.run(
                        command,
                        env=environment,
                        stdout=destination,
                        stderr=subprocess.DEVNULL,
                        timeout=1200,
                        check=False,
                    )
                if result.returncode:
                    raise _error("PostgreSQL 源快照导出失败")
                return rows, catalog, payloads
        finally:
            engine.dispose()
    else:
        database = _regular(root / "vks.db")
        with (
            closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as live,
            closing(sqlite3.connect(snapshot)) as copied,
        ):
            live.backup(copied)
            payloads = _large_text_inventory(copied.execute, postgres=False)
        rows, catalog = _check_sqlite(snapshot)
        return rows, catalog, payloads


def _existing_parent(path):
    while not path.exists():
        path = path.parent
    return path


def _staged_bytes(staging):
    return sum(path.stat().st_size for path in staging.rglob("*") if not path.is_symlink() and path.is_file())


@contextmanager
def audit_source(source, *, graph_dir=None, database_url=None, pg_tools_container=None, snapshot_dir=None):
    root = Path(source).resolve(strict=True)
    identity = _regular(root / "owner-id").read_text(encoding="utf-8").strip()
    graph_root = Path(graph_dir) if graph_dir else root / "business-graphs"
    temporary_volume = Path(snapshot_dir or tempfile.gettempdir()).resolve()
    if not temporary_volume.is_dir():
        raise _error("迁移快照路径必须是目录")
    if database_url:
        engine = create_engine(database_url)
        try:
            with engine.connect() as connection:
                source_bytes = int(connection.scalar(text("SELECT pg_database_size(current_database())")))
        finally:
            engine.dispose()
    else:
        database = _regular(root / "vks.db")
        source_bytes = database.stat().st_size
        wal = database.with_name(database.name + "-wal")
        if wal.exists():
            source_bytes += _regular(wal).stat().st_size
    if shutil.disk_usage(temporary_volume).free < source_bytes + 16 * 1024 * 1024:
        raise _error("迁移快照卷空间不足", status=507, details={"required_bytes": source_bytes + 16 * 1024 * 1024})
    with tempfile.TemporaryDirectory(prefix="vks-migration-audit-", dir=temporary_volume) as directory:
        snapshot = Path(directory) / "database.snapshot"
        rows, catalog, payloads = _source_database(root, snapshot, database_url, pg_tools_container)
        if catalog or any(row.get("storage_format") == "state_root" for row in rows["knowledge_release"]):
            raise _error("已有 5.0 对象的实例请使用灾备恢复流程")
        store = ObjectStore(root)
        keys = _reference_keys(rows)
        try:
            _check_checkpoint_objects(store, keys, rows, {})
        except OSError:
            # Missing checkpoint nodes still appear as unavailable during the
            # flat scan. The plan cannot be applied until they are resolved.
            pass
        releases = _release_manifests(rows)
        total = 0
        missing = []
        for key in sorted(keys):
            try:
                path = store.legacy_path(key)
                total += _regular(path).stat().st_size
                for _ in store.iter_bytes(key):
                    pass
            except (OSError, DomainError):
                missing.append(key)
        graphs = _graph_inventory(graph_root)
        rag = _backup_rag(root)
        report = {
            "format": FORMAT,
            "database_kind": "postgresql" if database_url else "sqlite",
            "instance_id": identity,
            "source_database_sha256": _digest(snapshot),
            "source_database_bytes": snapshot.stat().st_size,
            "release_manifests": releases,
            "external_payload_candidates": payloads,
            "objects": len(keys),
            "source_object_bytes": total,
            "missing_or_invalid_objects": missing,
            "legacy_graph_files": graphs,
            "historical_graph_coverage": "recorded-sidecars-only",
            "estimated_peak_target_bytes": (
                total * 2
                + snapshot.stat().st_size * 3
                + sum(item["bytes"] for item in graphs)
                + sum(item["raw_bytes"] for item in payloads.values()) * 2
                + 64 * 1024 * 1024
            ),
        }
        yield report, snapshot, sorted(keys), rag, graph_root


def _directory_database(root, database_url):
    if not database_url:
        return _check_sqlite(_regular(root / "vks.db"))
    engine = create_engine(database_url)
    try:
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            return _check_postgres(conn)
    finally:
        engine.dispose()


def verify_directory(destination, database_url=None):
    root = Path(destination).resolve(strict=True)
    marker = root / MARKER
    source = json.loads(marker.read_bytes())["source"] if marker.is_file() else {}
    _verify_storage_marker(root, source)
    rows, catalog = _directory_database(root, database_url)
    result = _verify_directory(root, rows, catalog)
    result.update(_verify_migration_records(root, database_url, source if source.get("format") == FORMAT else {}))
    return result


def _verify_storage_marker(root, source, *, repair_missing=False):
    owner = root / "owner-id"
    if (
        owner.is_symlink() or not owner.is_file()
        or (source.get("instance_id") and owner.read_text(encoding="utf-8").strip() != source["instance_id"])
    ):
        raise _error("暂存实例身份与源实例不一致")
    storage = root / STORAGE_MARKER
    if repair_missing and not storage.exists() and not storage.is_symlink():
        _write_marker(storage, (STORAGE_FORMAT + "\n").encode())
    if storage.is_symlink() or not storage.is_file() or storage.read_bytes().strip() != STORAGE_FORMAT.encode():
        raise _error("5.0 存储格式标记缺失或无效")


def _verify_directory(root, rows, catalog):
    marker = root / MARKER
    source_manifest = json.loads(marker.read_bytes()) if marker.is_file() else None
    releases = (
        _release_manifests(rows)
        if not any(row.get("storage_format") == "state_root" for row in rows["knowledge_release"])
        else _release_manifests(
            {
                "knowledge_release": [
                    row for row in rows["knowledge_release"] if row.get("storage_format") == "legacy_manifest"
                ]
            }
        )
    )
    if source_manifest and source_manifest["source"]["release_manifests"] != releases:
        # Additional legacy snapshots after cutover do not invalidate the source identities.
        actual = {row["id"]: row["manifest_sha256"] for row in releases}
        if any(
            actual.get(row["id"]) != row["manifest_sha256"] for row in source_manifest["source"]["release_manifests"]
        ):
            raise _error("目标目录中的已有发布版标识或摘要已变化")
    store = ObjectStore(root)
    objects = _reference_keys(rows) | catalog.keys()
    _check_checkpoint_objects(store, objects, rows, catalog)
    for key in sorted(objects):
        for _ in store.iter_bytes(key, row=catalog.get(key)):
            pass
    return {
        "objects_verified": len(objects),
        "legacy_releases": len(releases),
        "catalogued_objects": len(catalog),
        "raw_object_bytes": sum(row.raw_size for row in catalog.values()),
        "encoded_object_bytes": sum(row.stored_size for row in catalog.values()),
    }


def _verify_migration_records(root, database_url, source):
    from .legacy_projection import verify_legacy_links

    url = database_url or "sqlite:///" + (root / "vks.db").as_uri() + "?mode=ro&uri=true"
    engine = create_engine(url)
    store = ObjectStore(root)
    try:
        with Session(engine, info={"vks_objects": store}) as session:
            connection = session.connection(
                execution_options={"isolation_level": "REPEATABLE READ"} if database_url else None
            )
            if database_url:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            else:
                connection.exec_driver_sql("BEGIN")
            if not inspect(connection).has_table(LegacyReleaseRoot.__tablename__):
                if source:
                    raise _error("目标目录缺少旧保存版状态根表")
                return {}
            actual = {}
            candidates = source.get("external_payload_candidates", {})
            for model, fields in LARGE_TEXT.items():
                table = model.__table__
                for name, ref in fields.items():
                    column = table.c[ref]
                    count = session.scalar(select(func.count()).where(column.is_not(None)))
                    field = f"{table.name}.{name}"
                    expected = candidates.get(field, {}).get("rows", 0)
                    if count < expected or session.scalar(
                        select(table.c.id).where(column.is_not(None), table.c[name] != "").limit(1)
                    ):
                        raise _error("大正文外置记录不完整")
                    actual[field] = count
            tree = StateTree(store, session)
            result = []
            mappings = {
                row.release_id: row
                for row in session.scalars(select(LegacyReleaseRoot).order_by(LegacyReleaseRoot.release_id))
            }
            expected_releases = {item["id"]: item["manifest_sha256"] for item in source.get("release_manifests", [])}
            if expected_releases.keys() - mappings.keys():
                raise _error("旧保存版的状态根映射不完整")
            for release_id, mapping in mappings.items():
                release = session.get(Release, release_id)
                retained = session.get(RetentionRoot, ("legacy", release_id))
                if (
                    not release or release.storage_format != "legacy_manifest"
                    or not retained or retained.expires_at is not None
                    or mapping.root_hash != retained.root_hash
                    or mapping.manifest_sha256 != release.manifest_sha256
                    or mapping.manifest_sha256 != expected_releases.get(release_id, mapping.manifest_sha256)
                    or mapping.graph_coverage not in {"recorded-release-sidecars", "original-state-unrecorded"}
                ):
                    raise _error("旧保存版的状态根映射不完整")
                selected = {
                    key: (record["id"], record["content_sha256"])
                    for key, record in tree.records(release.project_id, mapping.root_hash, "entities")
                }
                if selected != {
                    row["entity_id"]: (row["entity_revision_id"], row["content_sha256"])
                    for row in release.manifest_json["selections"]
                }:
                    raise _error("旧保存版的状态根与原始选择不一致")
                verify_legacy_links(session, release, tree, mapping.root_hash)
                result.append({
                    "id": release_id, "manifest_sha256": mapping.manifest_sha256,
                    "root_hash": mapping.root_hash, "graph_coverage": mapping.graph_coverage,
                })
            return {"externalized_payload_rows": actual, "legacy_release_roots": result}
    except CorruptObject as exc:
        raise _error("旧保存版的历史数据与状态根不一致") from exc
    finally:
        engine.dispose()


def _externalize_large_text(service, checkpoint):
    for model, fields in LARGE_TEXT.items():
        table = model.__table__
        for name, ref in fields.items():
            column = table.c[name]
            size = func.octet_length(column) if service.engine.dialect.name == "postgresql" else func.length(
                cast(column, LargeBinary)
            )
            after = ""
            while True:
                checkpoint()
                with service.db() as session:
                    rows = session.execute(
                        select(table.c.id, column)
                        .where(table.c.id > after, table.c[ref].is_(None), size > LARGE_TEXT_BYTES)
                        .order_by(table.c.id)
                        .limit(PAYLOAD_BATCH)
                    ).all()
                    if not rows:
                        break
                    for identity, content in rows:
                        raw = content.encode("utf-8")
                        digest = service.objects.put(session, raw).hash
                        if model is Revision:
                            prior = session.get(RevisionPayload, identity)
                            if prior is None:
                                session.add(RevisionPayload(revision_id=identity, payload_hash=digest))
                            elif prior.payload_hash != digest:
                                raise _error("旧正文摘要与既有载荷不一致")
                        session.execute(update(table).where(table.c.id == identity).values({name: "", ref: digest}))
                after = rows[-1].id


def _materialize_legacy_roots(service, info, graph_directory, checkpoint):
    from .legacy_projection import build_legacy_root

    for item in info["release_manifests"]:
        checkpoint()
        with service.db() as session:
            release = session.get(Release, item["id"])
            if release is None or release.manifest_sha256 != item["manifest_sha256"]:
                raise _error("目标已存在的保存版与源快照不同")
            if session.get(LegacyReleaseRoot, release.id) is None:
                try:
                    build_legacy_root(service, session, release, graph_directory)
                except CorruptObject as exc:
                    raise _error("旧保存版的历史数据与原清单不一致") from exc


def _postgres_identity(url):
    if not url:
        return None
    parsed = make_url(url)
    if (
        parsed.get_backend_name() != "postgresql"
        or not parsed.database
        or parsed.database in {"postgres", "template0", "template1"}
    ):
        raise _error("PostgreSQL 迁移需要明确的应用数据库")
    if parsed.query or "," in (parsed.host or ""):
        raise _error("PostgreSQL 迁移连接需要单一主机且不支持 URL 查询参数")
    return [parsed.host or "127.0.0.1", parsed.port or 5432, parsed.database]


def _prepare_postgres(snapshot, target_url, source_hash, pg_tools_container, checkpoint):
    engine = create_engine(target_url)
    try:
        with engine.connect() as conn:
            metadata = inspect(conn)
            if metadata.has_table("source_snapshot", schema="vks_migration"):
                if conn.scalar(text(f"SELECT digest FROM {PG_MARKER}")) != source_hash:
                    raise _error("目标 PostgreSQL 数据库属于另一个迁移快照")
            else:
                schemas = set(metadata.get_schema_names()) - {"public", "pg_catalog", "information_schema"}
                if schemas or metadata.get_table_names(schema="public") or metadata.get_view_names(schema="public"):
                    raise _error("PostgreSQL 迁移目标必须为空")
                try:
                    with bound_postgres_transaction(conn, target_url, container=pg_tools_container) as transaction:
                        with snapshot.open("rb") as source:
                            transaction.load_script(source, checkpoint)
                        transaction.execute("CREATE SCHEMA vks_migration", {})
                        transaction.execute(f"CREATE TABLE {PG_MARKER} (digest text NOT NULL)", {})
                        transaction.execute(f"INSERT INTO {PG_MARKER} VALUES (:digest)", {"digest": source_hash})
                        transaction.execute("COMMIT", {})
                except DomainError as error:
                    if error.code != "VKS_BACKUP_FAILED":
                        raise
                    raise _error(f"PostgreSQL 迁移目标未能接收旧数据库。{error.message}") from error
    finally:
        engine.dispose()
    workspace = Path(__file__).resolve().parents[4]
    config = Config(str(workspace / "alembic.ini"), attributes={"vks_database_url": target_url})
    config.set_main_option("script_location", str(workspace / "deploy" / "migrations").replace("%", "%%"))
    alembic.upgrade(config, "head")


def migrate(
    source,
    destination,
    *,
    dry_run,
    graph_dir=None,
    checkpoint=lambda: None,
    source_database_url=None,
    target_database_url=None,
    pg_tools_container=None,
    snapshot_dir=None,
    staging_dir=None,
):
    origin = Path(source).resolve(strict=True)
    target = Path(destination).resolve()
    candidate = Path(staging_dir) if staging_dir else target.with_name(f".{target.name}.vks5-staging")
    if candidate.is_symlink():
        raise _error("迁移暂存目录路径不安全")
    staging = candidate.resolve()
    if target == origin or origin in target.parents or target in origin.parents:
        raise _error("迁移目标需要独立于源实例目录")
    if staging in {target, origin} or any(
        other in staging.parents or staging in other.parents for other in (target, origin)
    ):
        raise _error("迁移暂存目录需要独立于源和目标")
    target_volume = _existing_parent(target.parent)
    staging_volume = _existing_parent(staging.parent)
    if target_volume.stat().st_dev != staging_volume.stat().st_dev:
        raise _error("暂存与目标必须使用同一卷才能原子发布")
    source_pg = _postgres_identity(source_database_url)
    target_pg = _postgres_identity(target_database_url)
    if target_pg and not source_pg or source_pg and not target_pg and not dry_run:
        raise _error("PostgreSQL 迁移需要独立的源与目标数据库")
    if source_pg and target_pg and source_pg[2] == target_pg[2]:
        raise _error("PostgreSQL 迁移源与目标必须使用不同数据库名")
    with audit_source(
        origin,
        graph_dir=graph_dir,
        database_url=source_database_url,
        pg_tools_container=pg_tools_container,
        snapshot_dir=snapshot_dir,
    ) as (info, snapshot, keys, rag, graph_root):
        if info["missing_or_invalid_objects"] and not dry_run:
            raise _error("源目录有原始对象缺失或损坏", details={"count": len(info["missing_or_invalid_objects"])})
        if target.exists() and not dry_run:
            raise _error("迁移目标已存在")
        marker = staging / MARKER
        if staging.exists():
            if not marker.is_file() or marker.is_symlink():
                raise _error("目标暂存目录未登记此迁移")
            state = json.loads(marker.read_bytes())
            if (
                state["source"] != info
                or state["state"] not in {"running", "verified"}
                or state.get("target_database") != target_pg
            ):
                raise _error("源快照或格式已变化，旧检查点不能继续使用")
        else:
            state = {"source": info, "state": "running", "processed_objects": 0, "target_database": target_pg}
        staged = _staged_bytes(staging) if staging.is_dir() else 0
        verified = state["state"] == "verified"
        remaining = 0 if verified else max(0, info["estimated_peak_target_bytes"] - staged)
        snapshot_volume = Path(snapshot_dir or tempfile.gettempdir()).resolve()
        available = shutil.disk_usage(target_volume).free
        storage_budget = {
            "source_free_bytes": shutil.disk_usage(origin).free,
            "snapshot_free_bytes": shutil.disk_usage(snapshot_volume).free,
            "target_free_bytes": available,
            "staged_bytes": staged,
            "remaining_target_bytes": remaining,
            "target_can_continue": available >= remaining,
        }
        if dry_run:
            return {**info, "storage_budget": storage_budget}
        if available < remaining:
            raise _error("目标卷空间不足，迁移尚需更多可用空间", status=507, details=storage_budget)
        target.parent.mkdir(parents=True, exist_ok=True)
        if verified:
            _verify_storage_marker(staging, info, repair_missing=True)
            result = verify_directory(staging, target_database_url)
            if result != state.get("verification"):
                raise _error("暂存内容与已验证的检查点不一致")
            _install_directory(staging, target)
            return {"destination": str(target), **state}
        if not staging.exists():
            staging.parent.mkdir(parents=True, exist_ok=True)
            staging.mkdir(mode=0o700)
            _write_json(marker, state)
        if target_pg:
            _prepare_postgres(snapshot, target_database_url, info["source_database_sha256"], pg_tools_container, checkpoint)
        elif not (staging / "vks.db").is_file():
            if state["processed_objects"]:
                raise _error("迁移数据库缺失")
            _stage_file(snapshot, staging / "vks.db")
        if not (staging / "owner-id").is_file():
            # A process interruption after recording the checkpoint may precede
            # creation of the base files. They can only be rebuilt at offset zero.
            if state["processed_objects"]:
                raise _error("迁移数据库或实例身份缺失")
            _stage_file(origin / "owner-id", staging / "owner-id")
        if (origin / "connector-instance-id").is_file() and not (staging / "connector-instance-id").exists():
            _stage_file(origin / "connector-instance-id", staging / "connector-instance-id")
        dest = Service(staging, target_database_url or f"sqlite:///{staging / 'vks.db'}")
        dest.catalogue_writes = False
        old = ObjectStore(origin)
        try:
            resume = state["processed_objects"]
            if not isinstance(resume, int) or not 0 <= resume <= len(keys):
                raise _error("迁移检查点的对象游标无效")
            for base in range(resume, len(keys), BATCH):
                batch = keys[base : base + BATCH]
                for key in batch:
                    checkpoint()
                    with _regular(old.legacy_path(key)).open("rb") as stream, dest.objects.prepare(stream) as prepared:
                        if prepared.hash != key:
                            raise _error("源对象已变化，停止转换")
                        with dest.db() as s:
                            dest.objects.install(s, prepared)
                state["processed_objects"] = base + len(batch)
                _write_json(marker, state)
            for graph in info["legacy_graph_files"]:
                checkpoint()
                logical = graph["path"]
                source_file = _path(graph_root, logical)
                target_file = _path(staging / "business-graphs", logical)
                _stage_file(source_file, target_file)
                if _entry(target_file, logical) != graph:
                    raise _error("迁移期间图谱侧文件已变化")
            if not (staging / "rag-vectors.sqlite").exists():
                _restore_rag(staging, encode(rag))
            _externalize_large_text(dest, checkpoint)
            _materialize_legacy_roots(dest, info, staging / "business-graphs", checkpoint)
            with dest.db() as session:
                for key in keys:
                    if session.get(ObjectCatalog, key) is None:
                        raise _error("转换结束时对象目录不完整")
            dest.engine.dispose()
            if (
                not target_pg and not state.get("sqlite_repacked")
                and any(item["rows"] for item in info["external_payload_candidates"].values())
            ):
                checkpoint()
                with closing(sqlite3.connect(staging / "vks.db")) as database:
                    database.execute("VACUUM")
                state["sqlite_repacked"] = True
                _write_json(marker, state)
            _write_marker(staging / STORAGE_MARKER, (STORAGE_FORMAT + "\n").encode())
            result = verify_directory(staging, target_database_url)
            state = {**state, "state": "verified", "verification": result}
            _write_json(marker, state)
            if target.exists():
                raise _error("目标目录已被占用")
            _install_directory(staging, target)
            return {"destination": str(target), **state}
        finally:
            dest.engine.dispose()
