"""Prepare a consistent backup view and hand it to a pinned restic executable."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections import defaultdict
from contextlib import closing
from itertools import batched
from pathlib import Path, PurePosixPath
from threading import Thread
from types import SimpleNamespace

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from scripts.backup_restore import (
    _backup_rag,
    _invalidate_credentials,
    _invalidate_postgres_credentials,
    _pg_command,
    _postgres_rows,
    _postgres_rows_from,
    _reference_keys,
    _restore_rag,
    _sqlite_rows,
)

from ..models import now
from ..object_store import HASH, CorruptObject, ObjectStore
from ..service import DomainError
from .models import BackupRecord
from .object_links import packed_edges
from .postgres_restore import restore_transaction
from .prototype_files import MANIFEST_FIELD
from .state_tree import encode
from .storage import _owner, protected_read, write_fence

RESTIC_VERSION = "0.18.1"
MANIFEST = "vks-backup-manifest.json"
FORMAT = "vks.restic-backup.v1"


def _error(message, *, status=409, details=None):
    return DomainError("VKS_BACKUP_FAILED", message, status, details)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _regular(path):
    if path.is_symlink() or not path.is_file():
        raise _error("备份引用的文件缺失或路径不安全")
    return path


def _entry(source, relative):
    return {"path": relative, "bytes": source.stat().st_size, "sha256": _digest(source)}


def _put_file(source, target, *, use_link=False):
    _regular(source)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if use_link:
        try:
            os.link(source, target)
            return
        except OSError:
            if shutil.disk_usage(target.parent).free < source.stat().st_size + 32 * 1024 * 1024:
                raise _error("暂存卷可用空间不足", status=507) from None
    shutil.copyfile(source, target)
    target.chmod(0o600)


def _install_directory(source, target):
    if os.name == "nt":
        os.rename(source, target)
        return
    # Reserve an empty destination atomically before replacing our own entry.
    target.mkdir(mode=0o700)
    try:
        os.rename(source, target)
    except BaseException:
        target.rmdir()
        raise


def _path(root, relative):
    posix = PurePosixPath(relative)
    if (
        not relative
        or posix.as_posix() != relative
        or posix.is_absolute()
        or any(part in (".", "..") or "\\" in part or ":" in part for part in posix.parts)
    ):
        raise _error("备份清单中包含无效逻辑路径")
    path = root
    for part in posix.parts:
        path /= part
        if path.is_symlink():
            raise _error("备份清单不能读取符号链接")
    return path


CATALOGUE_COLUMNS = (
    "hash, codec, raw_size, stored_size, stored_sha256, location, state, storage_generation"
)


def _inline_payloads(query, keys):
    if not keys:
        return {}
    if any(not HASH.fullmatch(key) for key in keys):
        raise _error("备份目录包含无效对象摘要")
    literals = ", ".join("'" + key + "'" for key in keys)
    return {
        row["hash"]: row["inline_data"]
        for row in query(f"SELECT hash, inline_data FROM v5_object_catalog WHERE hash IN ({literals}) AND state='available'")
    }


def _catalogue_rows(catalog, keys, load_inline=None):
    for group in batched(keys, 128):
        inline = [key for key in group if (row := catalog.get(key)) and row.location == "inline"]
        blobs = load_inline(inline) if load_inline and inline else {}
        for key in group:
            row = catalog.get(key)
            if row and row.location == "inline" and load_inline:
                if key not in blobs:
                    raise _error("备份缺少目录记录中的内联对象")
                row = SimpleNamespace(**vars(row), inline_data=blobs[key])
            yield key, row


def _catalog_sqlite(connection, names, *, include_inline=True):
    connection.row_factory = sqlite3.Row
    if "v5_object_catalog" not in names:
        return {}
    columns = CATALOGUE_COLUMNS + (", inline_data" if include_inline else "")
    return {
        row["hash"]: SimpleNamespace(**dict(row))
        for row in connection.execute(f"SELECT {columns} FROM v5_object_catalog WHERE state='available'")
    }


def _check_checkpoint_objects(store, keys, rows, catalog, load_inline=None):
    checkpoints = set()
    for record in rows.get("job_checkpoint", []):
        value = record.get("result_json") or {}
        value = json.loads(value) if isinstance(value, str) else value
        if key := value.get("object_key"):
            checkpoints.add(key)
    for key, entry in _catalogue_rows(catalog, checkpoints, load_inline):
        try:
            packet = json.loads(b"".join(store.iter_bytes(key, limit=64 * 1024 * 1024, row=entry)))
        except (UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(packet, dict) and isinstance(packet.get("artifacts"), list):
            for item in packet["artifacts"]:
                ref = item.get("content_ref") if isinstance(item, dict) else None
                if ref:
                    if not isinstance(ref, str) or not HASH.fullmatch(ref):
                        raise _error("检查点含有无效对象引用")
                    keys.add(ref)


def _backup_keys(rows):
    keys = _reference_keys(rows)
    for record in rows["artifact"]:
        value = record.get("metadata_json") or {}
        value = json.loads(value) if isinstance(value, str) else value
        if key := value.get(MANIFEST_FIELD):
            if not isinstance(key, str) or not HASH.fullmatch(key):
                raise _error("原型包含无效的文件清单引用")
            keys.add(key)
    return keys


def _check_sqlite(path, *, check_contents=True, discarded=None, include_inline=True):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if check_contents and db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise _error("SQLite 一致性检查失败")
        if db.execute("PRAGMA foreign_key_check").fetchmany(1):
            raise _error("备份数据库包含断开的引用")
        rows = _sqlite_rows(db)
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        catalog = _catalog_sqlite(db, names, include_inline=include_inline)
        _check_catalogue(db.execute, rows, catalog, names, discarded)
        return rows, catalog


def _check_catalogue(query, rows, catalog, names, discarded):
    if "v5_object_catalog" not in names:
        return
    if discarded is not None:
        discarded.update(row[0] for row in query("SELECT hash FROM v5_object_catalog WHERE state <> 'available'"))
    if "v5_retention_root" not in names:
        return

    named = {row["root_hash"] for row in rows["knowledge_release"] if row.get("storage_format") == "state_root"}
    stamp = now()
    roots = {
        root for root, expires_at in query("SELECT root_hash, expires_at FROM v5_retention_root")
        if expires_at is None or expires_at >= stamp
    }
    roots.update(
        row[0]
        for row in query(
            "SELECT project_commit.root_hash FROM project_commit "
            "JOIN v5_workspace_head ON v5_workspace_head.head_commit_id = project_commit.id"
        )
    )
    roots.update(named)
    if "v5_graph_selection" in names:
        roots.update(row[0] for row in query("SELECT payload_hash FROM v5_graph_selection"))
    if not roots <= catalog.keys():
        raise _error("备份缺少保留的版本根")
    if not roots and discarded is None:
        return
    roots.update(_backup_keys(rows) & catalog.keys())

    def edges():
        yield from query("SELECT parent_hash, child_hash FROM v5_object_edge")
        if "v5_object_link_set" in names:
            try:
                yield from packed_edges(query("SELECT parent_hash, child_hashes FROM v5_object_link_set"))
            except CorruptObject as exc:
                raise _error("备份中的对象依赖记录已损坏") from exc

    incomplete = {parent for parent, child in edges() if parent in catalog and child not in catalog}
    if not incomplete:
        return
    parents = defaultdict(set)
    for parent, child in edges():
        parents[child].add(parent)
    while incomplete:
        if incomplete & roots:
            raise _error("已发布的对象依赖无法读取")
        if discarded is not None:
            discarded.update(incomplete)
        incomplete = {parent for child in incomplete for parent in parents.pop(child, ())}


def _check_postgres(connection, *, discarded=None, include_inline=True):
    from sqlalchemy import inspect

    rows = _postgres_rows(connection)
    names = set(inspect(connection).get_table_names())
    return rows, _postgres_catalogue(
        lambda sql: connection.execute(text(sql)).mappings(), rows, names, discarded, include_inline=include_inline,
    )


def _postgres_catalogue(query, rows, names, discarded, *, include_inline=True):
    catalog = {}
    if "v5_object_catalog" in names:
        columns = CATALOGUE_COLUMNS + (", inline_data" if include_inline else "")
        catalog = {
            row["hash"]: SimpleNamespace(**row)
            for row in query(f"SELECT {columns} FROM v5_object_catalog WHERE state='available'")
        }
    _check_catalogue(lambda sql: (tuple(row.values()) for row in query(sql)), rows, catalog, names, discarded)
    return catalog


def _required_objects(store, rows, catalog, discarded, load_inline=None):
    required = _backup_keys(rows)
    _check_checkpoint_objects(store, required, rows, catalog, load_inline)
    if required & discarded:
        raise _error("备份缺少仍由业务数据引用的对象")
    return required | catalog.keys()


def _verify_objects(view, rows, catalog, discarded, checkpoint, load_inline):
    store = ObjectStore(view)
    keys = _required_objects(store, rows, catalog, discarded, load_inline)
    for key, entry in _catalogue_rows(catalog, sorted(keys), load_inline):
        checkpoint()
        for _ in store.iter_bytes(key, row=entry):
            pass


def _remove_discarded_objects(execute, view, catalog, discarded, checkpoint):
    if not discarded:
        return
    # The archive contains the whole database, but it skipped unavailable
    # representations. Complete that interrupted collection in the restored
    # copy, including unprotected parents whose dependency sets are incomplete.
    stamp = now()
    for batch in batched(sorted(discarded), 400):
        checkpoint()
        parameters = {f"hash_{index}": key for index, key in enumerate(batch)}
        placeholders = ", ".join(f":{name}" for name in parameters)
        execute(
            f"DELETE FROM v5_retention_root WHERE root_hash IN ({placeholders}) AND expires_at < :stamp",
            {**parameters, "stamp": stamp},
        )
        execute(f"DELETE FROM v5_object_edge WHERE parent_hash IN ({placeholders})", parameters)
    store = ObjectStore(view)
    for batch in batched(sorted(discarded), 400):
        checkpoint()
        parameters = {f"hash_{index}": key for index, key in enumerate(batch)}
        placeholders = ", ".join(f":{name}" for name in parameters)
        execute(f"DELETE FROM v5_object_catalog WHERE hash IN ({placeholders})", parameters)
        for key in batch:
            row = catalog.get(key)
            if row and row.location == "file":
                store._catalogued_path(row).unlink()


class Restic:
    def __init__(self, executable, repository, password_file, cache, expected_sha256):
        self.executable = Path(executable).resolve(strict=True)
        self.repository = Path(repository).resolve(strict=True)
        self.password_file = Path(password_file).resolve(strict=True)
        self.cache = Path(cache).resolve()
        if not self.repository.is_dir() or not _regular(self.password_file):
            raise _error("备份仓库或密码文件不可用", status=503)
        if not HASH.fullmatch(expected_sha256) or _digest(self.executable) != expected_sha256:
            raise _error("restic 二进制校验失败", status=503)
        result = subprocess.run([str(self.executable), "version"], capture_output=True, timeout=10, check=False)
        if result.returncode or not result.stdout.startswith(f"restic {RESTIC_VERSION} ".encode()):
            raise _error("restic 版本与备份适配器不匹配", status=503)
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)

    @classmethod
    def from_service(cls, service):
        return cls.from_directory(service.data_dir, service.data_dir / "backup-cache")

    @classmethod
    def from_directory(cls, data_dir, cache):
        values = {
            key: os.getenv("VKS_RESTIC_" + key) for key in ("EXECUTABLE", "REPOSITORY", "PASSWORD_FILE", "SHA256")
        }
        if not all(values.values()):
            raise _error("尚未配置 restic 仓库、凭据或校验值", status=503)
        repo = Path(values["REPOSITORY"]).resolve()
        if repo == data_dir or data_dir in repo.parents or repo in data_dir.parents:
            raise _error("restic 仓库需要独立于在线数据目录")
        return cls(values["EXECUTABLE"], repo, values["PASSWORD_FILE"], cache, values["SHA256"])

    def command(self, args, *, structured=True):
        args = ["--json", *args] if structured else args
        return [
            str(self.executable),
            "--repo",
            str(self.repository),
            "--password-file",
            str(self.password_file),
            "--cache-dir",
            str(self.cache),
            *args,
        ]

    @staticmethod
    def environment():
        return {key: value for key, value in os.environ.items() if not key.startswith("RESTIC_")}

    def verify_manifest(self, snapshot_id, expected_sha256):
        if not HASH.fullmatch(snapshot_id) or not HASH.fullmatch(expected_sha256):
            raise _error("备份记录的快照 ID 或清单摘要无效")
        with tempfile.TemporaryFile(dir=self.cache) as manifest:
            subprocess.run(
                self.command(["dump", snapshot_id, "/" + MANIFEST], structured=False),
                env=self.environment(), stdout=manifest, stderr=subprocess.DEVNULL, timeout=30, check=True,
            )
            manifest.seek(0)
            if hashlib.file_digest(manifest, "sha256").hexdigest() != expected_sha256:
                raise _error("备份清单摘要不匹配")

    def run(self, args, *, checkpoint=lambda: None, cwd=None, timeout=2400):
        command = self.command(args)
        reports = queue.Queue(maxsize=32)

        def receive(stream):
            for line in stream:
                if len(line) <= 65536:
                    reports.put(line)
            reports.put(None)

        with subprocess.Popen(
            command, cwd=cwd, env=self.environment(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as process:
            consumer = Thread(target=receive, args=(process.stdout,), daemon=True)
            consumer.start()
            start = time.monotonic()
            summary = None
            try:
                while True:
                    checkpoint()
                    if time.monotonic() - start > timeout:
                        raise _error("备份进程超过执行时限")
                    try:
                        raw = reports.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    if raw is None:
                        break
                    try:
                        event = json.loads(raw)
                    except (UnicodeError, ValueError):
                        continue
                    if isinstance(event, dict) and event.get("message_type") == "summary":
                        summary = event
                status = process.wait(timeout=10)
                if status != 0:
                    message = "部分备份文件不可读，未登记有效备份" if status == 3 else "restic 操作失败"
                    raise _error(message, details={"exit_code": status})
                return summary or {}
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
                while consumer.is_alive():
                    try:
                        reports.get_nowait()
                    except queue.Empty:
                        consumer.join(0.01)


def prepare_view(service, view, *, checkpoint=lambda: None):
    store = service.objects
    kind = service.engine.dialect.name
    allowed = {"sqlite", "postgresql"}
    if kind not in allowed:
        raise _error("当前数据库不支持一致性备份")
    start = time.monotonic()
    pause_limit = max(5, min(300, int(os.getenv("VKS_BACKUP_PREPARE_SECONDS", "60"))))

    def budget():
        checkpoint()
        if time.monotonic() - start > pause_limit:
            raise _error("备份准备窗口已到期，请在空闲时重试")

    source_paths = {}
    discarded = set()
    with service.db() as session:
        write_fence(session)
        if kind == "sqlite":
            database = service.engine.url.database
            if not database or database == ":memory:":
                raise _error("备份需要持久 SQLite 数据库")
            src = _regular(Path(database).resolve())
            dest = view / "vks.db"
            if shutil.disk_usage(view).free < src.stat().st_size + 32 * 1024 * 1024:
                raise _error("暂存卷空间不足以建立数据库快照", status=507)
            with (
                closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as live,
                closing(sqlite3.connect(dest)) as copy,
            ):
                live.backup(copy, pages=256, progress=lambda *_: budget())
            rows, catalog = _check_sqlite(dest, check_contents=False, discarded=discarded, include_inline=False)
        else:
            snapshot = session.scalar(text("SELECT pg_export_snapshot()"))
            if not re.fullmatch(r"[0-9A-Fa-f-]{1,64}", snapshot):
                raise _error("PostgreSQL 快照标识无效")
            with service.engine.connect().execution_options(isolation_level="REPEATABLE READ") as read:
                read.exec_driver_sql(f"SET TRANSACTION SNAPSHOT '{snapshot}'")
                rows, catalog = _check_postgres(read, discarded=discarded, include_inline=False)
            command, environment = _pg_command(
                "pg_dump",
                service.engine.url.render_as_string(hide_password=False),
                container=os.getenv("VKS_PG_TOOLS_CONTAINER"),
                snapshot=snapshot,
            )
            with (view / "database.dump").open("wb") as destination:
                process = subprocess.run(
                    command,
                    env=environment,
                    stdout=destination,
                    stderr=subprocess.DEVNULL,
                    timeout=pause_limit,
                    check=False,
                )
            if process.returncode:
                raise _error("PostgreSQL 一致性导出失败")
        budget()
        (view / "rag-state.json").write_bytes(encode(_backup_rag(service.data_dir)))
        _put_file(service.data_dir / "owner-id", view / "owner-id")
        for name in ("object-storage-format", "connector-instance-id"):
            if (source := service.data_dir / name).is_file():
                _put_file(source, view / name)
        graph_root = Path(os.getenv("VKS_BUSINESS_GRAPH_DIR") or service.data_dir / "business-graphs")
        if graph_root.is_symlink():
            raise _error("图谱目录不能是符号链接")
        for folder in ("projects", "generated", "releases", "authored", "impacts"):
            paths = (graph_root / folder).rglob("*.json")
            for path in paths:
                budget()
                logical = "business-graphs/" + path.relative_to(graph_root).as_posix()
                _put_file(_path(graph_root, path.relative_to(graph_root).as_posix()), _path(view, logical))
        for path in graph_root.glob("*.json"):
            budget()
            _put_file(path, view / "business-graphs" / path.name)
        keys = _backup_keys(rows) | catalog.keys()
        # Catalogue objects are immutable and the outer backup lease protects
        # them when the VKS write transaction releases this preparation window.
        for key in sorted(keys):
            row = catalog.get(key)
            if row and row.location == "inline":
                continue
            path = store._catalogued_path(row) if row else store.legacy_path(key)
            source_paths[key] = path.relative_to(service.data_dir).as_posix()
        budget()

    # The backup lease protects the immutable catalogue rows while each
    # bounded batch is verified outside the write-fenced snapshot window.
    with service.engine.connect() as read:
        def load_inline(batch):
            return _inline_payloads(lambda sql: read.execute(text(sql)).mappings(), batch)

        keys = _required_objects(store, rows, catalog, discarded, load_inline)
        for key, entry in _catalogue_rows(catalog, sorted(keys), load_inline):
            checkpoint()
            for _ in store.iter_bytes(key, row=entry):
                pass
            if key in source_paths or key not in catalog:
                relative = source_paths.get(key, f"objects/{key}")
                _put_file(_path(service.data_dir, relative), _path(view, relative), use_link=True)
    entries = [_entry(path, path.relative_to(view).as_posix()) for path in sorted(view.rglob("*")) if path.is_file()]
    manifest = {
        "format": FORMAT,
        "vks_object_format": 1,
        "instance_id": service.owner_id,
        "database_kind": kind,
        "files": entries,
        "object_count": len(keys),
    }
    (view / MANIFEST).write_bytes(encode(manifest))
    return manifest


def run_backup(service, actor, jid, checkpoint):
    _owner(service, actor)
    restic = Restic.from_service(service)
    staging = service.data_dir / "staging"
    staging.mkdir(mode=0o700, exist_ok=True)
    with (
        protected_read(service, kind="backup", duration=3600),
        tempfile.TemporaryDirectory(prefix="restic-", dir=staging) as directory,
    ):
        view = Path(directory)
        manifest = prepare_view(service, view, checkpoint=checkpoint)
        result = restic.run(
            ["backup", "--host", service.owner_id, "--tag", "vks-instance", "--group-by", "host,tags", "."],
            cwd=view,
            checkpoint=checkpoint,
        )
        snapshot_id = result.get("snapshot_id", "")
        if not isinstance(snapshot_id, str) or not HASH.fullmatch(snapshot_id):
            raise _error("restic 未返回准确快照 ID")
        return {
            "job_id": jid,
            "instance_id": service.owner_id,
            "snapshot_id": snapshot_id,
            "manifest_sha256": _digest(view / MANIFEST),
            "database_kind": manifest["database_kind"],
            "raw_bytes": sum(item["bytes"] for item in manifest["files"]),
            "added_bytes": int(result.get("data_added_packed", result.get("data_added", 0))),
            "object_count": manifest["object_count"],
        }


def _restore_database_url(value):
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise _error("恢复数据库连接地址无效") from None
    if url.get_backend_name() != "postgresql":
        return url
    if url.query or "," in (url.host or ""):
        raise _error("PostgreSQL 恢复连接需要单一主机且不支持 URL 查询参数")
    if not url.database or url.database in {"postgres", "template0", "template1"}:
        raise _error("恢复此备份需要明确指定空 PostgreSQL 应用数据库")
    return url.set(host=url.host or "127.0.0.1", port=url.port or 5432, username=url.username or "vks")


def _restore_postgres(view, destination, database_url, checkpoint):
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.exc import SQLAlchemyError

    if database_url.get_backend_name() != "postgresql":
        raise _error("恢复此备份需要明确指定空 PostgreSQL 实例")
    engine = create_engine(database_url)
    try:
        with engine.connect() as target:
            if not target.scalar(text("SELECT pg_try_advisory_lock(21475, 5091)")):
                raise _error("已有 PostgreSQL 恢复正在处理该目标")
            if inspect(target).get_table_names():
                raise _error("PostgreSQL 恢复要求新的空数据库")

            installed = None
            xid = None
            commit_attempted = False
            try:
                with restore_transaction(view / "database.dump", database_url, checkpoint, target) as transaction:
                    [identity] = transaction.query("SELECT pg_current_xact_id()::text AS xid")
                    xid = identity["xid"]
                    columns = defaultdict(set)
                    for row in transaction.query(
                        "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema=current_schema()"
                    ):
                        columns[row["table_name"]].add(row["column_name"])
                    rows = _postgres_rows_from(transaction.query, columns)
                    discarded = set()
                    catalog = _postgres_catalogue(transaction.query, rows, columns.keys(), discarded, include_inline=False)
                    _verify_objects(view, rows, catalog, discarded, checkpoint, lambda keys: _inline_payloads(transaction.query, keys))
                    _remove_discarded_objects(transaction.execute, view, catalog, discarded, checkpoint)
                    _invalidate_postgres_credentials(transaction.execute, columns.keys())
                    transaction.execute("DELETE FROM v5_storage_lease", {})
                    (view / "database.dump").unlink()
                    installed = view.stat()
                    _install_directory(view, destination)
                    commit_attempted = True
                    transaction.execute("COMMIT", {})
            except BaseException:
                if installed is not None and destination.exists():
                    # The connection may have failed after PostgreSQL wrote its
                    # commit record. Leave the directory in place unless we can
                    # positively identify both our directory and an aborted XID.
                    current = destination.stat(follow_symlinks=False)
                    if (installed.st_dev, installed.st_ino) == (current.st_dev, current.st_ino):
                        status = "aborted"
                        if commit_attempted:
                            try:
                                status = target.scalar(text("SELECT pg_xact_status(CAST(:xid AS xid8))"), {"xid": xid})
                            except SQLAlchemyError:
                                status = None
                        if status == "committed":
                            return
                        if status == "aborted":
                            destination.rename(view)
                        else:
                            raise _error(f"无法确认 PostgreSQL 恢复事务 {xid} 的提交状态，已保留恢复目录") from None
                raise
    finally:
        engine.dispose()


def restore_new(restic, snapshot_id, target, expected_sha256, *, database_url=None, checkpoint=lambda: None):
    if not isinstance(snapshot_id, str) or not HASH.fullmatch(snapshot_id) or not HASH.fullmatch(expected_sha256):
        raise _error("恢复需要准确的快照 ID 和可信清单摘要")
    if database_url:
        database_url = _restore_database_url(database_url)
    destination = Path(target).resolve()
    if destination.exists():
        raise _error("灾备恢复需要全新的目录")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".vks-restic-restore-", dir=destination.parent) as temporary:
        staging = Path(temporary)
        restic.run(["restore", snapshot_id, "--target", temporary, "--verify"], checkpoint=checkpoint)
        manifests = list(staging.rglob(MANIFEST))
        if len(manifests) != 1 or _digest(_regular(manifests[0])) != expected_sha256:
            raise _error("恢复文件的清单摘要不匹配")
        view = manifests[0].parent
        manifest = json.loads(manifests[0].read_bytes())
        if manifest.get("format") != FORMAT:
            raise _error("不支持该灾备格式")
        entries = {item["path"]: item for item in manifest["files"]}
        if len(entries) != len(manifest["files"]) or any(
            path.is_symlink()
            or (path.is_file() and path != manifests[0] and path.relative_to(view).as_posix() not in entries)
            for path in view.rglob("*")
        ):
            raise _error("备份包含清单外文件")
        for relative, item in entries.items():
            checkpoint()
            path = _regular(_path(view, relative))
            if _entry(path, relative) != item:
                raise _error("恢复文件的内容摘要不匹配")
        kind = manifest["database_kind"]
        _restore_rag(view, (view / "rag-state.json").read_bytes())
        (view / "rag-state.json").unlink()
        if kind == "sqlite":
            discarded = set()
            rows, catalog = _check_sqlite(view / "vks.db", discarded=discarded, include_inline=False)
            with closing(sqlite3.connect(view / "vks.db")) as connection, connection:
                connection.row_factory = sqlite3.Row
                _verify_objects(view, rows, catalog, discarded, checkpoint, lambda keys: _inline_payloads(connection.execute, keys))
                connection.execute("PRAGMA foreign_keys=ON")
                _remove_discarded_objects(connection.execute, view, catalog, discarded, checkpoint)
                connection.execute("DELETE FROM v5_storage_lease")
                _invalidate_credentials(connection, "sqlite")
            if destination.exists():
                raise _error("恢复目标在处理期间已存在")
            _install_directory(view, destination)
        elif kind == "postgresql" and database_url:
            _restore_postgres(view, destination, database_url, checkpoint)
        else:
            raise _error("恢复此备份需要明确指定空 PostgreSQL 实例")
        return {"destination": str(destination), "snapshot_id": snapshot_id, "database_kind": kind}


def latest_backup_manifest_status(service, actor):
    if not actor.human or actor.id != service.owner_id:
        return {"status": "owner_only"}
    from ..reading import ReadingService

    with ReadingService(service).db() as s:
        row = s.execute(
            select(BackupRecord.snapshot_id, BackupRecord.manifest_sha256, BackupRecord.created_at)
            .where(BackupRecord.instance_id == service.owner_id)
            .order_by(BackupRecord.created_at.desc(), BackupRecord.id.desc())
            .limit(1)
        ).first()
    if row is None:
        return {"status": "no_backup"}
    try:
        Restic.from_service(service).verify_manifest(row.snapshot_id, row.manifest_sha256)
    except (DomainError, OSError, subprocess.SubprocessError):
        return {"status": "failed", "created_at": row.created_at}
    return {"status": "verified", "created_at": row.created_at}


def newest_records(service, actor, *, session=None):
    from contextlib import nullcontext

    _owner(service, actor)
    from ..reading import ReadingService

    with (nullcontext(session) if session is not None else ReadingService(service).db()) as s:
        return [
            {
                name: getattr(row, name)
                for name in (
                    "id",
                    "job_id",
                    "snapshot_id",
                    "manifest_sha256",
                    "database_kind",
                    "raw_bytes",
                    "added_bytes",
                    "object_count",
                    "created_at",
                )
            }
            for row in s.scalars(select(BackupRecord).order_by(BackupRecord.created_at.desc()).limit(100))
        ]
