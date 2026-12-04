"""Read-only physical and logical accounting for a VKS instance."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

DATABASE_SUFFIXES = ("", "-wal", "-shm", "-journal")
COUNT_TABLES = (
    "project",
    "analysis_set",
    "analysis_set_entity",
    "knowledge_release",
    "project_commit",
    "entity_revision",
    "relation",
    "evidence",
)
DEFAULT_AREAS = {
    "business-graphs": "graph_sidecars",
    "objects": "object_files",
    "objects/.staging": "staging",
    "cache": "cache",
    "runtime/cache": "cache",
    "backup-cache": "backup_cache",
    "backups": "backups",
    "temp": "staging",
    "staging": "staging",
    "runtime": "runtime",
}


def _location(path: Path):
    # Keep the final component intact so symlinks are excluded during the walk.
    return path.parent.resolve() / path.name


def _sqlite_facts(path: Path):
    if path.is_symlink() or not path.is_file():
        return {"status": "unavailable"}
    # Open only an existing DB. BEGIN fixes one committed view for every count.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        counts = {
            table: db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            for table in COUNT_TABLES
            if table in tables
        }
        result = {
            "status": "exact",
            "schema_revision": db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            if "alembic_version" in tables and db.execute("SELECT count(*) FROM alembic_version").fetchone()[0] == 1
            else None,
            "rows": counts,
            "page_bytes": db.execute("PRAGMA page_size").fetchone()[0],
            "pages": db.execute("PRAGMA page_count").fetchone()[0],
            "free_pages": db.execute("PRAGMA freelist_count").fetchone()[0],
        }
        if "artifact" in tables:
            paths = db.execute("SELECT coalesce(sum(size_bytes), 0) FROM artifact").fetchone()[0]
            unique = db.execute(
                "SELECT count(*), coalesce(sum(bytes), 0) FROM "
                "(SELECT max(size_bytes) AS bytes FROM artifact GROUP BY object_key)"
            ).fetchone()
            result["artifact_references"] = {
                "logical_bytes_per_row": paths,
                "unique_hashes": unique[0],
                "logical_bytes_by_unique_hash": unique[1],
            }
        if "v5_object_catalog" in tables:
            result["catalog"] = {
                kind: {"objects": count, "raw_bytes": raw, "encoded_bytes": stored}
                for kind, count, raw, stored in db.execute(
                    "SELECT location, count(*), sum(raw_size), sum(stored_size) "
                    "FROM v5_object_catalog WHERE state='available' GROUP BY location"
                )
            }
        return result


def summarize(data_dir, *, database=None, graph_dir=None, backups=(), development=(), caches=(), staging=()):
    """Walk recognized roots once without following symlinks or counting hard links twice."""
    root = Path(data_dir).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("数据目录必须是现有目录")
    database = _location(Path(database)) if database is not None else root / "vks.db"
    areas = {root / path: label for path, label in DEFAULT_AREAS.items()}
    if graph_dir is not None:
        areas[_location(Path(graph_dir))] = "graph_sidecars"
    for location, roots in (
        ("backups", backups),
        ("development", development),
        ("cache", caches),
        ("staging", staging),
    ):
        for path in roots:
            path = _location(Path(path))
            if path == root or path in root.parents:
                raise ValueError("统计分类必须指向数据目录内的子路径或独立路径")
            if path in areas and areas[path] != location:
                raise ValueError(f"路径已有其他存储分类：{path.name}")
            areas[path] = location
    areas.update({database.with_name(database.name + suffix): "database" for suffix in DATABASE_SUFFIXES})
    # This SQLite file includes both reconstructable vectors and durable settings/usage.
    rag = root / "rag-vectors.sqlite"
    areas.update({rag.with_name(rag.name + suffix): "rag_database" for suffix in DATABASE_SUFFIXES})
    areas[root] = "unclassified"
    totals = defaultdict(lambda: {"files": 0, "file_bytes": 0, "allocated_bytes": 0})
    volumes = defaultdict(lambda: {"file_bytes": 0, "allocated_bytes": 0})
    skipped = Counter()
    hardlinks = set()

    def scan(path, inherited):
        label = areas.get(path, inherited)
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as entries:
                    for entry in sorted(entries, key=lambda entry: entry.name):
                        scan(Path(entry.path), label)
                return
        except FileNotFoundError:
            skipped["missing_paths"] += 1
            return
        except PermissionError:
            skipped["unreadable_paths"] += 1
            return
        if stat.S_ISLNK(info.st_mode):
            skipped["symlinks"] += 1
            return
        if not stat.S_ISREG(info.st_mode):
            skipped["non_regular_paths"] += 1
            return
        if info.st_nlink > 1 and info.st_ino:
            identity = (info.st_dev, info.st_ino)
            if identity in hardlinks:
                skipped["hardlink_aliases"] += 1
                return
            hardlinks.add(identity)
        totals[label]["files"] += 1
        allocated = info.st_blocks * 512 if hasattr(info, "st_blocks") else None
        for bucket in (totals[label], volumes[str(info.st_dev)]):
            bucket["file_bytes"] += info.st_size
            bucket["allocated_bytes"] = (
                bucket["allocated_bytes"] + allocated
                if bucket["allocated_bytes"] is not None and allocated is not None
                else None
            )

    # Nested roots inherit classification in the same traversal. Independent roots
    # can be on another volume. Optional absent sidecars don't imply a failed scan.
    candidates = [path for path in areas if path.exists() or path.is_symlink()]
    for path in sorted(candidates):
        if not any(other in path.parents for other in candidates):
            scan(path, areas[path])
    try:
        facts = _sqlite_facts(database)
    except sqlite3.Error as error:
        facts = {"status": "unavailable", "error": type(error).__name__}
    return {
        "format": "vks.storage-audit.v1",
        "allocation": "filesystem_reported_blocks_excludes_directory_metadata",
        "physical_status": "partial" if skipped["unreadable_paths"] or skipped["missing_paths"] else "observed",
        "categories": dict(sorted(totals.items())),
        "volumes": dict(sorted(volumes.items())),
        "skipped": {key: value for key, value in skipped.items() if value},
        "database": facts,
    }
