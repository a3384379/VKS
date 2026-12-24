"""Read-only physical and logical accounting for a VKS instance."""

from __future__ import annotations

import json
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
        return sqlite_snapshot(db.execute)[0]


def sqlite_snapshot(execute):
    """Use one read transaction and one catalog scan for both logical summaries."""
    tables = {row[0] for row in execute("SELECT name FROM sqlite_master WHERE type='table'")}
    counted = [name for name in COUNT_TABLES if name in tables]
    schema = ("(SELECT CASE WHEN count(*)=1 THEN max(version_num) END FROM alembic_version)"
              if "alembic_version" in tables else "NULL")
    columns = [schema, "page_size", "page_count", "freelist_count"]
    columns.extend(f'(SELECT count(*) FROM "{name}")' for name in counted)
    # Optional tables also occur in older standalone audit inputs. Collapse
    # the small summaries, never raw objects, into a single result row.
    if "artifact" in tables:
        columns.append("""(SELECT json_array(coalesce(sum(total_bytes), 0), count(*), coalesce(sum(bytes), 0))
            FROM (SELECT sum(size_bytes) AS total_bytes, max(size_bytes) AS bytes
                  FROM artifact GROUP BY object_key))""")
    else:
        columns.append("NULL")
    if "v5_object_catalog" in tables:
        columns.append("""(SELECT json_group_array(json_array(state, location, n, raw, stored))
            FROM (SELECT state, location, count(*) AS n, sum(raw_size) AS raw, sum(stored_size) AS stored
                  FROM v5_object_catalog GROUP BY state, location))""")
    else:
        columns.append("NULL")
    revision, page_size, pages, free, *counts, artifacts, catalog = execute(
        "SELECT " + ", ".join(columns)
        + " FROM pragma_page_size CROSS JOIN pragma_page_count CROSS JOIN pragma_freelist_count"
    ).fetchone()
    result = {
        "status": "exact",
        "schema_revision": revision,
        "rows": dict(zip(counted, counts, strict=True)),
        "page_bytes": page_size,
        "pages": pages,
        "free_pages": free,
    }
    if artifacts is not None:
        paths, unique, logical = json.loads(artifacts)
        result["artifact_references"] = {
            "logical_bytes_per_row": paths,
            "unique_hashes": unique,
            "logical_bytes_by_unique_hash": logical,
        }
    states = {}
    if catalog is not None:
        result["catalog"] = {}
        for state, kind, count, raw, stored in json.loads(catalog):
            if state == "available":
                result["catalog"][kind] = {"objects": count, "raw_bytes": raw, "encoded_bytes": stored}
            group = states.setdefault(state, {"objects": 0, "encoded_bytes": 0})
            group["objects"] += count
            group["encoded_bytes"] += stored
    return result, states


def summarize(data_dir, *, database=None, snapshot=None, graph_dir=None, backups=(), development=(), caches=(), staging=()):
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

    # Paths here are absolute and normalized. Keep the DirEntry until
    # accounting is complete instead of allocating a Path for each object.
    labels = {os.fspath(path): area for path, area in areas.items()}

    def scan(path, inherited, entry=None):
        label = labels.get(path, inherited)
        try:
            # Windows DirEntry.stat can omit file identity and link count.
            # lstat preserves hard-link accounting without following symlinks.
            if entry is None or os.name == "nt":
                info = os.lstat(path)
            else:
                info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as entries:
                    # Keep lexicographic alias attribution, releasing each
                    # DirEntry and its cached stat immediately after scanning.
                    pending = sorted(entries, key=lambda item: item.name, reverse=True)
                    while pending:
                        child = pending.pop()
                        scan(child.path, label, child)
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
            scan(os.fspath(path), areas[path])
    try:
        facts = _sqlite_facts(database) if snapshot is None else snapshot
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
