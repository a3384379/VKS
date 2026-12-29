"""Plan, quarantine, and reclaim unreachable catalogue representations."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from itertools import batched
from time import time

from sqlalchemy import delete, func, select, text

from ..read_metrics import stage
from ..jobs import Checkpoint
from ..models import (
    Artifact,
    Entity,
    Evidence,
    Job,
    KnowledgeEvidencePack,
    Relation,
    Release,
    Revision,
    Selection,
    Upload,
    now,
    uid,
)
from ..object_store import GENERATIONS, HASH, ObjectCatalog, ObjectLimitExceeded
from ..reading import ReadingService, chunks
from ..service import DomainError, future
from ..storage_audit import summarize
from .models import (
    GraphSelection,
    LegacyReleaseRoot,
    ObjectEdge,
    ObjectLinkSet,
    ProjectCommit,
    ProjectHead,
    RetentionRoot,
    StorageLease,
    StoragePlan,
)
from .object_links import children_of, dependency_edges
from .prototype_files import MANIFEST_FIELD
from .state_tree import encode

AGE = timedelta(hours=24)
QUARANTINE = timedelta(hours=24)
PLAN_LIFETIME = 15 * 60
MAX_PLAN_OBJECTS = 2000
RETAINED_MEMORY_OBJECTS = 320_000
# A disposable 32-byte-per-object queue plus a header still fits in the
# projection store's 24 MiB file limit. Never retain a large queue between reads.
RETAINED_DISK_OBJECTS = 640_000
FRONTIER_WINDOW = 8192


def write_fence(session):
    # SQLite's Service.db already uses BEGIN IMMEDIATE. PostgreSQL transactions
    # that publish or remove roots share this instance-bound storage lock.
    if session.bind.dialect.name == "postgresql" and not session.info.get("v5_storage_locked"):
        session.execute(text("SELECT pg_advisory_xact_lock(21475, 5090)"))
        session.info["v5_storage_locked"] = True


@contextmanager
def protected_read(service, *, kind="read", duration=900, authorize=None):
    with service.db() as s:
        if authorize is not None:
            authorize(s)
        write_fence(s)
        if kind == "backup" and s.scalar(
            select(StorageLease.id).where(StorageLease.kind == "backup", StorageLease.expires_at >= now()).limit(1)
        ):
            raise DomainError("VKS_BACKUP_BUSY", "已有备份正在运行", 409, retryable=True)
        lease_id = uid()
        s.add(StorageLease(id=lease_id, kind=kind, expires_at=future(duration)))
    try:
        yield
    finally:
        with service.db() as s:
            write_fence(s)
            s.execute(delete(StorageLease).where(StorageLease.id == lease_id))


def _hash(value):
    return hashlib.sha256(encode(value)).hexdigest()


def reachable(s, roots):
    reached = set()
    queued = set(roots)
    while queued:
        batch = sorted(queued - reached)[:400]
        if not batch:
            break
        queued.difference_update(batch)
        reached.update(batch)
        queued.update(children_of(s, batch))
    return reached


# Avoid expanding a batch of binary hashes into thousands of Python hex strings
# and a second full JSON array. SQLite slices a BLOB by byte offset.
_PACKED_KEYS = """
    WITH RECURSIVE offsets(i) AS (
        SELECT 1 WHERE length(:keys)>0
        UNION ALL SELECT i+32 FROM offsets WHERE i+32<=length(:keys)
    )
"""
# Sort the frontier once so both WITHOUT ROWID links and covering catalog
# lookups visit nearby B-tree pages. Legacy edges use a separate arm: a
# parent with N old edges must still contribute exactly one size.
_PACKED_ONLY = text(_PACKED_KEYS + """
    , keys(h) AS MATERIALIZED (
        SELECT lower(hex(substr(:keys,i,32))) FROM offsets ORDER BY 1
    )
    SELECT NULL, l.child_hashes, c.raw_size, c.stored_size, c.location FROM keys k
    LEFT JOIN v5_object_link_set l ON l.parent_hash=k.h
    LEFT JOIN v5_object_catalog c INDEXED BY ix_vks_storage_sizes
        ON c.hash=k.h AND c.state='available'
""")
_PACKED_FRONTIER = text(_PACKED_ONLY.text + """
    UNION ALL
    SELECT e.child_hash, NULL, NULL, NULL, NULL FROM keys k
    CROSS JOIN v5_object_edge e ON e.parent_hash=k.h
""")
_PACKED_SIZES = text(_PACKED_KEYS + """
    SELECT count(*), coalesce(sum(raw_size),0),
           coalesce(sum(stored_size) FILTER (WHERE location='inline'),0),
           coalesce(sum(stored_size) FILTER (WHERE location!='inline'),0)
    FROM offsets CROSS JOIN v5_object_catalog c INDEXED BY ix_vks_storage_sizes
    ON c.hash = lower(hex(substr(:keys,i,32))) WHERE c.state = 'available'
""")


# The recursive term has exactly one successor per step. The request-local
# queue deduplicates across the whole walk, including previously counted roots.
# Keep the recursive table one row wide rather than materializing every edge.
_NEXT_DIGEST = ContextVar("vks_next_digest", default=None)
_STREAM_TOTALS = text("""
    WITH RECURSIVE walk(h) AS (
        VALUES(vks_next_digest(NULL))
        UNION ALL
        SELECT vks_next_digest(l.child_hashes) FROM walk w
        LEFT JOIN v5_object_link_set l ON l.parent_hash=w.h WHERE w.h IS NOT NULL
    )
    SELECT count(*), coalesce(sum(raw_size),0),
        coalesce(sum(CASE WHEN location='inline' THEN stored_size ELSE 0 END),0),
        coalesce(sum(CASE WHEN location='inline' THEN 0 ELSE stored_size END),0)
    FROM walk w CROSS JOIN v5_object_catalog c INDEXED BY ix_vks_storage_sizes
    WHERE c.hash=w.h AND c.state='available'
""")


def next_digest(packed):
    step = _NEXT_DIGEST.get()
    return step(packed) if step is not None else None


class _ClosureBase:
    """Sorted exact object IDs for an immutable prefix of retained versions."""

    def __init__(self, identity, data):
        self.identity = identity
        self.data = data

    def contains(self, value):
        lo, hi = 0, len(self.data) // 32
        while lo < hi:
            mid = (lo + hi) // 2
            item = bytes(self.data[32 * mid:32 * (mid + 1)])
            if item == value:
                return True
            if item < value:
                lo = mid + 1
            else:
                hi = mid
        return False

    @classmethod
    def build(cls, s, roots):
        """Visit each sorted frontier in one SQLite snapshot. Bound the
        temporary native sets; very large walks keep the streaming path.
        """
        from ..object_store import CorruptObject
        from .object_links import decode_children

        if not all(HASH.fullmatch(key) for key in roots):
            raise DomainError("VKS_OBJECT_CORRUPT", "版本统计发现无效对象标识", 409)
        seen = set(map(bytes.fromhex, roots))
        batch, children, following = list(seen), set(), []
        interrupt = s.info.get("vks_idle_interrupted")
        overflow = False
        error = None

        def step(packed):
            nonlocal overflow, error
            if packed is not None:
                if len(packed) > 4096 * 32:
                    overflow = True
                    return None
                try:
                    children.update(decode_children(packed, binary=True))
                except CorruptObject as exc:
                    error = exc
                    return None
            # Wide levels share many children. Deduplicate bounded windows
            # into the next frontier without abandoning the work already done.
            if not batch or len(children) >= FRONTIER_WINDOW:
                if interrupt and interrupt():
                    error = DomainError("VKS_CANCELLED", "前台请求需要优先读取", 409)
                    return None
                children.difference_update(seen)
                if len(seen) + len(children) > RETAINED_MEMORY_OBJECTS:
                    overflow = True
                    return None
                following.extend(children)
                seen.update(children)
                children.clear()
            if not batch and following:
                batch.extend(following)
                following.clear()
                batch.sort(reverse=True)
            return batch.pop().hex() if batch else None

        token = _NEXT_DIGEST.set(step)
        try:
            count, raw, inline, files = s.execute(_STREAM_TOTALS).one()
        finally:
            _NEXT_DIGEST.reset(token)
        if error:
            raise error
        if overflow:
            return None
        if batch or children or following or count != len(seen):
            raise DomainError("VKS_OBJECT_CORRUPT", "版本统计发现对象缺失", 409)
        ordered = sorted(seen)
        seen.clear()
        data = bytearray()
        for group in batched(ordered, 4096):
            data.extend(b"".join(group))
        base = cls(hashlib.sha256(data).hexdigest(), memoryview(data).toreadonly())
        return base, {"objects": count, "raw_bytes": raw, "inline_encoded_bytes": inline,
                      "file_encoded_bytes": files}


class _DigestQueue:
    """Exact membership plus a sequential queue. Links store one-based offsets."""
    def __init__(self, prior=None, *, base=None):
        from array import array

        self.base = prior.base if prior else base
        self.data = bytearray(prior.data) if prior else bytearray()
        self.heads = prior.heads[:] if prior else array("I", [0]) * 262144
        self.links = prior.links[:] if prior else array("I")

    def contains(self, value):
        if self.base is not None and self.base.contains(value):
            return True
        pos = self.heads[hash(value) & (len(self.heads) - 1)]
        while pos:
            if self.data.startswith(value, (pos - 1) * 32):
                return True
            pos = self.links[pos - 1]
        return False

    def add(self, value):
        if self.base is not None and self.base.contains(value):
            return
        bucket = hash(value) & (len(self.heads) - 1)
        pos = self.heads[bucket]
        while pos:
            end = pos * 32
            if self.data.startswith(value, end - 32):
                return
            pos = self.links[pos - 1]
        self.data.extend(value)
        self.links.append(self.heads[bucket])
        self.heads[bucket] = len(self.links)

    def _stream_sizes(self, s, start):
        from ..object_store import CorruptObject
        from .object_links import decode_children, packed_hashes

        offset, batch, error = start, [], None
        interrupt = s.info.get("vks_idle_interrupted")
        # Many version roots share subtrees. Deduplicate one bounded window
        # in C before probing the full, exact queue for each distinct child.
        children = set()

        def step(packed):
            nonlocal offset, error
            if packed is not None:
                try:
                    if len(packed) <= 4096 * 32:
                        children.update(decode_children(packed, binary=True))
                    else:
                        for digest in decode_children(packed, binary=True):
                            self.add(digest)
                except CorruptObject as exc:
                    error = exc
                    return None
            if not batch and interrupt and interrupt():
                error = DomainError("VKS_CANCELLED", "前台请求需要优先读取", 409)
                return None
            if children and (not batch or len(children) >= FRONTIER_WINDOW):
                for digest in children:
                    self.add(digest)
                children.clear()
            if not batch and offset < len(self.data):
                # Sort only the next window to keep catalogue lookups local.
                end = min(len(self.data), offset + 32768 * 32)
                batch.extend(packed_hashes(memoryview(self.data)[offset:end]))
                batch.sort(reverse=True)
                offset = end
            return batch.pop().hex() if batch else None

        token = _NEXT_DIGEST.set(step)
        try:
            count, raw, inline, files = s.execute(_STREAM_TOTALS).one()
        finally:
            _NEXT_DIGEST.reset(token)
        if error:
            raise error
        if batch or offset != len(self.data) or count * 32 != len(self.data) - start:
            raise DomainError("VKS_OBJECT_CORRUPT", "版本统计发现对象缺失", 409)
        return {"objects": count, "raw_bytes": raw, "inline_encoded_bytes": inline, "file_encoded_bytes": files}

    def extend_roots(self, s, roots, *, sizes=False, stream=False):
        from .object_links import decode_children

        count = raw = inline = files = 0
        start = len(self.data)
        for key in roots:
            if not HASH.fullmatch(key):
                raise DomainError("VKS_OBJECT_CORRUPT", "版本统计发现无效对象标识", 409)
            self.add(bytes.fromhex(key))
        if stream and sizes and s.info.get("vks_packed_only"):
            return self._stream_sizes(s, start)
        while start < len(self.data):
            stop = min(len(self.data), start + 65536 * 32)
            # Copy only the active batch. The queue grows while the cursor is open.
            group = self.data[start:stop]
            query = _PACKED_ONLY if s.info.get("vks_packed_only") else _PACKED_FRONTIER
            for child, packed, length, stored, location in s.execute(query, {"keys": group}):
                if child is not None:
                    if not HASH.fullmatch(child):
                        raise DomainError("VKS_OBJECT_CORRUPT", "版本统计发现无效对象标识", 409)
                    self.add(bytes.fromhex(child))
                    continue
                if sizes:
                    if length is None:
                        raise DomainError("VKS_OBJECT_CORRUPT", "版本统计发现对象缺失", 409)
                    count += 1
                    raw += length
                    if location == "inline":
                        inline += stored
                    else:
                        files += stored
                if packed is not None:
                    for value in decode_children(packed, binary=True):
                        self.add(value)
            start = stop
        if sizes:
            return {"objects": count, "raw_bytes": raw, "inline_encoded_bytes": inline, "file_encoded_bytes": files}


def _summary_objects(s, roots, *, compact=False):
    """Materialize only for callers needing a set. GC retains its own exact walk."""
    if s.get_bind().dialect.name != "sqlite":
        return reachable(s, roots)
    queue = _DigestQueue()
    queue.extend_roots(s, roots)
    values = (bytes(queue.data[i:i + 32]) for i in range(0, len(queue.data), 32))
    return set(values) if compact else {value.hex() for value in values}


def _referenced_ids(value, candidates):
    """Find references in JSON payloads without parsing or executing source text."""
    if isinstance(value, str):
        if value in candidates:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _referenced_ids(item, candidates)
    elif isinstance(value, list):
        for item in value:
            yield from _referenced_ids(item, candidates)


def _discarded_material_inputs(s):
    from ..knowledge import AnalysisSource
    from ..material_workspace import STAGED, MaterialEffective, MaterialPreparation
    from ..materials import ROOT

    stamp = now()
    staged = select(
        MaterialPreparation.project_id, MaterialPreparation.state, MaterialPreparation.expires_at,
        MaterialPreparation.input_json, Artifact.snapshot_id,
    ).join(Revision, Revision.id == MaterialPreparation.revision_id).join(
        Artifact, Artifact.id == Revision.artifact_id,
    ).where(Revision.metadata_json[ROOT][STAGED].as_boolean().is_(True))
    candidates, live, uploads, live_uploads = set(), set(), set(), set()
    projects = set()
    for pid, state, expires, document, snapshot in s.execute(staged):
        if state == "applied" or (state == "pending" and expires > stamp):
            live.add(snapshot)
            live_uploads.update(document.get("artifact_ids", []))
        else:
            projects.add(pid)
            candidates.add(snapshot)
            uploads.update(document.get("artifact_ids", []))
    candidates -= live
    uploads -= live_uploads
    if not candidates and not uploads:
        return set(), set(), set()

    artifacts = {
        aid: snapshot for pid_batch in chunks(projects)
        for aid, snapshot in s.execute(select(Artifact.id, Artifact.snapshot_id).where(
            Artifact.project_id.in_(pid_batch),
        ))
        if snapshot in candidates
    }
    revisions = {
        rid: artifacts[aid] for batch in chunks(artifacts)
        for rid, aid in s.execute(select(Revision.id, Revision.artifact_id).where(Revision.artifact_id.in_(batch)))
    }
    retained = set()
    for batch in chunks(candidates):
        retained.update(s.scalars(select(AnalysisSource.source_snapshot_id).where(
            AnalysisSource.source_snapshot_id.in_(batch),
        )))
    for batch in chunks(revisions):
        for column in (
            Selection.entity_revision_id, MaterialEffective.revision_id,
            Relation.from_revision_id, Relation.to_revision_id,
        ):
            retained.update(revisions[rid] for rid in s.scalars(select(column).where(column.in_(batch))))
        # A non-staged package sharing this snapshot is durable even if currently inactive.
        retained.update(revisions[rid] for rid in s.scalars(
            select(Revision.id).join(Entity, Entity.id == Revision.entity_id).where(
                Revision.id.in_(batch), Entity.type == "page", Entity.stable_key.startswith("material."),
                Revision.metadata_json[ROOT][STAGED].as_boolean().is_not(True),
            )
        ))
    for batch in chunks(artifacts):
        retained.update(artifacts[aid] for aid in s.scalars(
            select(Evidence.artifact_id).where(Evidence.artifact_id.in_(batch))
        ))

    # Pending rows may refer to prior candidate revisions even if their own
    # roots have a different source snapshot.
    for batch in chunks(revisions):
        bases = s.scalars(select(MaterialPreparation.base_revision_id).where(
            MaterialPreparation.base_revision_id.in_(batch),
            MaterialPreparation.state == "pending", MaterialPreparation.expires_at > stamp,
        ))
        retained.update(revisions[rid] for rid in bases)
    # Close over references from durable records and retryable jobs, including
    # a surviving preflight based on a different snapshot. Protect by identity
    # here. Shared bytes are also protected by every remaining root below.
    owners = artifacts | revisions | {snapshot: snapshot for snapshot in candidates}
    references = owners.keys() | uploads
    dependencies = defaultdict(set)
    for batch in chunks(projects):
        for model, key, payloads in (
            (Artifact, Artifact.id, (Artifact.metadata_json,)),
            (Revision, Revision.id, (Revision.metadata_json,)),
            (Release, Release.id, (Release.manifest_json,)),
            (Job, Job.id, (Job.input_json, Job.result_json)),
        ):
            for identity, *values in s.execute(select(key, *payloads).where(model.project_id.in_(batch))).yield_per(100):
                for value in values:
                    dependencies[owners.get(identity)].update(_referenced_ids(value, references))
    pending = [None, *retained]
    visited = set()
    while pending:
        snapshot = pending.pop()
        if snapshot in visited:
            continue
        visited.add(snapshot)
        for identity in dependencies.get(snapshot, ()):
            uploads.discard(identity)
            if protected := owners.get(identity):
                retained.add(protected)
                pending.append(protected)
    return (
        {aid for aid, snapshot in artifacts.items() if snapshot not in retained},
        {rid for rid, snapshot in revisions.items() if snapshot not in retained},
        uploads,
    )


def _protected(service, s):
    from .library_exports import FIXED, protected_export_roots

    roots = set(
        s.scalars(
            select(RetentionRoot.root_hash).where(
                (RetentionRoot.expires_at.is_(None)) | (RetentionRoot.expires_at >= now()),
            )
        )
    )
    roots.update(
        s.scalars(select(ProjectCommit.root_hash).join(ProjectHead, ProjectHead.head_commit_id == ProjectCommit.id))
    )
    roots.update(s.scalars(select(Release.root_hash).where(Release.storage_format == "state_root")))
    roots.update(s.scalars(select(GraphSelection.payload_hash)))
    from ..integration_models import OperationLink

    roots.update(s.scalars(select(OperationLink.digest).where(
        OperationLink.target_kind == "graph", OperationLink.digest.is_not(None),
    )))
    discarded_artifacts, discarded_revisions, discarded_uploads = _discarded_material_inputs(s)
    roots.update(key for aid, key in s.execute(select(Artifact.id, Artifact.object_key)) if aid not in discarded_artifacts)
    roots.update(
        key for rid, key in s.execute(select(Revision.id, Revision.external_content_hash).where(
            Revision.external_content_hash.is_not(None),
        )) if rid not in discarded_revisions
    )
    for column in (Evidence.external_excerpt_hash, Evidence.external_claim_hash):
        roots.update(s.scalars(select(column).where(column.is_not(None))))
    manifest = Artifact.metadata_json[MANIFEST_FIELD].as_string()
    roots.update(
        value
        for aid, value in s.execute(select(Artifact.id, manifest).where(manifest.is_not(None)))
        if aid not in discarded_artifacts and isinstance(value, str) and HASH.fullmatch(value)
    )
    roots.update(s.scalars(select(KnowledgeEvidencePack.object_key)))
    stamp = now()
    roots.update(
        key for aid, key, expires in s.execute(select(Upload.artifact_id, Upload.sha256, Upload.expires_at).where(
            Upload.complete.is_(True),
        )) if aid not in discarded_uploads or expires >= stamp
    )
    roots.update(protected_export_roots(s))
    roots.update(s.scalars(select(Job.result_json["object_key"].as_string()).where(
        Job.result_json["object_key"].as_string().is_not(None),
        (Job.input_json[FIXED]["exporter"].as_string().is_(None))
        | (Job.result_json["download_until"].as_string() >= now()),
    )))
    for checkpoint in s.scalars(select(Checkpoint.result_json)):
        if not (key := checkpoint.get("object_key")):
            continue
        roots.add(key)
        try:
            packet = json.loads(service.objects.read(key, session=s, limit=64 * 1024 * 1024))
        except (UnicodeError, json.JSONDecodeError):
            continue
        except ObjectLimitExceeded as exc:
            raise DomainError("VKS_STORAGE_GC_BLOCKED", "存在超出检查预算的任务检查点", 409) from exc
        if isinstance(packet, dict) and isinstance(packet.get("artifacts"), list):
            roots.update(
                value
                for item in packet["artifacts"]
                if isinstance(item, dict)
                and isinstance(value := item.get("content_ref"), str)
                and HASH.fullmatch(value)
            )
    return reachable(s, roots)


def _leased(s):
    return s.scalar(select(StorageLease.id).where(StorageLease.expires_at >= now()).limit(1)) is not None


def _owner(service, actor):
    if not actor.human or actor.id != service.owner_id:
        raise DomainError("VKS_FORBIDDEN", "存储维护需要实例所有者权限", 403)


def _expired():
    return DomainError("VKS_STORAGE_PLAN_EXPIRED", "存储计划已失效，请重新扫描", 409)


class StorageService:
    def __init__(self, service):
        self.service = service

    def observed_summary(self, actor, *, refresh=False, max_age=300):
        """Only for the owner's display. GC and backups never consult this observation."""
        from time import time

        _owner(self.service, actor)
        cache = self.service.projections
        key = [actor.id, str(self.service.data_dir), self.service.engine.url.database]
        with cache.building("disk", key):
            observed = None if refresh else cache.get("disk", key)
            if observed and 0 <= time() - observed["sampled_at"] < max_age:
                return observed
            report = {**self.summary(actor), "sampled_at": time()}
            if report.get("physical_status") == "observed":
                cache.put("disk", key, report)
            return report

    @stage("instance_storage")
    def summary(self, actor):
        _owner(self.service, actor)
        import os

        from sqlalchemy.engine import make_url

        url = make_url(self.service.engine.url)
        database = (
            url.database if url.get_backend_name() == "sqlite" and url.database not in {None, ":memory:"} else None
        )
        graph_dir = os.getenv("VKS_BUSINESS_GRAPH_DIR")
        if database and not Path(database).is_symlink() and Path(database).is_file():
            from ..storage_audit import sqlite_snapshot

            # observed_summary already coalesces scans and owns their freshness.
            # A manual refresh also needs current DB facts, even on a pooled connection.
            with ReadingService(self.service).db() as s:
                facts, states = sqlite_snapshot(s.connection().exec_driver_sql)
            report = summarize(self.service.data_dir, database=database, graph_dir=graph_dir, snapshot=facts)
            return {**report, "catalog_state": states}

        report = summarize(self.service.data_dir, database=database, graph_dir=graph_dir)
        with ReadingService(self.service).db() as s:
            report["catalog_state"] = {
                state: {"objects": count, "encoded_bytes": encoded}
                for state, count, encoded in s.execute(
                    select(ObjectCatalog.state, func.count(), func.sum(ObjectCatalog.stored_size)).group_by(
                        ObjectCatalog.state
                    )
                )
            }
            if url.get_backend_name() == "postgresql":
                report["database"] = {
                    "status": "exact",
                    "kind": "postgresql",
                    "file_bytes": s.scalar(text("SELECT pg_database_size(current_database())")),
                }
        return report

    def version_summary(self, actor, pid, *, commit_id=None, release_id=None, _prepare=False):
        from .service import VersionService

        versions = VersionService(self.service)
        if commit_id and release_id:
            raise DomainError("VKS_INVALID_SCOPE", "只能查询一个准确版本")
        with ReadingService(self.service).db() as s:
            from ..reading import prime_read_scope

            epoch = None
            if s.bind.dialect.name == "sqlite" and s.info.get("vks_read_only"):
                from sqlalchemy import column

                stamp = text("""SELECT e.token, c.seq, c.token AS marker,
                    NOT EXISTS (SELECT 1 FROM v5_object_edge) AS packed_only FROM storage_read_epoch e
                    CROSS JOIN retained_change c WHERE e.id=1 AND c.seq=(SELECT max(seq) FROM retained_change)
                    """).columns(column("token"), column("seq"), column("marker"), column("packed_only")).subquery()
                epoch, seq, marker, s.info["vks_packed_only"] = prime_read_scope(s, actor, pid, query=select(stamp).select_from(stamp))
                s.info["retained_marker"] = seq, marker
            versions._authorize(s, actor, pid)
            if release_id:
                release = versions._named(s, pid, release_id)
                if release.storage_format != "state_root":
                    mapping = s.get(LegacyReleaseRoot, release.id)
                    retained = s.get(RetentionRoot, ("legacy", release.id))
                    if not mapping or not retained or retained.root_hash != mapping.root_hash or (
                        mapping.manifest_sha256 != release.manifest_sha256
                    ):
                        raise DomainError("VKS_INVALID_SCOPE", "此旧保存版尚未登记可核验的对象闭包", 409)
                    roots = {mapping.root_hash}
                else:
                    commit_id = release.commit_id
            if commit_id:
                roots = {versions._commit(s, pid, commit_id).root_hash}
            elif release_id is None:
                commits = (
                    select(RetentionRoot.root_hash)
                    .join(ProjectCommit, ProjectCommit.id == RetentionRoot.owner_id)
                    .where(RetentionRoot.kind == "commit", ProjectCommit.project_id == pid)
                )
                legacy = (
                    select(RetentionRoot.root_hash)
                    .join(LegacyReleaseRoot, LegacyReleaseRoot.release_id == RetentionRoot.owner_id)
                    .join(Release, Release.id == LegacyReleaseRoot.release_id)
                    .where(
                        RetentionRoot.kind == "legacy", Release.project_id == pid,
                        Release.manifest_sha256 == LegacyReleaseRoot.manifest_sha256,
                        RetentionRoot.root_hash == LegacyReleaseRoot.root_hash,
                    )
                )
                roots = set(s.scalars(commits.union_all(legacy)))
            # The epoch is part of the same transaction as the authorized
            # roots. Unlike PRAGMA data_version it is comparable across the pool.
            key = (pid, epoch, _hash(sorted(roots)))
            previous = getattr(self.service, "_storage_projection", None)
            if epoch and previous and previous[0] == key:
                totals = previous[1]
            else:
                totals = self.service.projections.read(
                    "retained", key if epoch else None,
                    lambda: self._indexed_totals(s, key, roots)
                    if epoch and not commit_id and not release_id and self.service.projections.enabled
                    else self._object_totals(s, roots),
                )
                if epoch:
                    self.service._storage_projection = key, totals
            cache = self.service.projections
            if (_prepare and epoch and not commit_id and not release_id and cache.enabled
                    and not cache.running and not self.service.stop.is_set() and s.info.get("vks_packed_only")
                    and 64 <= len(roots) <= 4096 and totals["objects"] <= RETAINED_DISK_OBJECTS
                    and not cache.on_disk("closure", ["v2", pid])):
                # A valid SQL rollup can outlive the disposable membership
                # file. Build that file at idle, before an append needs it.
                s.info["vks_idle_interrupted"] = lambda: cache.running or self.service.stop.is_set()
                totals = self._retained_totals(s, pid, epoch, roots)
        if (_prepare and epoch and not commit_id and not release_id
                and self.service.projections.enabled and not self.service.projections.running):
            self._publish_totals(key, totals)
        return {**totals, "commit_id": commit_id, "release_id": release_id}

    def _indexed_totals(self, s, key, roots):
        # The caller already authorized this transaction and selected every
        # retained root. Never consult this display index for backup or GC.
        pid, epoch, root_hash = key
        row = s.execute(text("""SELECT totals, digest FROM retained_project_total
            WHERE project=:pid AND epoch=:epoch AND roots=:roots"""),
            {"pid": pid, "epoch": epoch, "roots": root_hash}).first()
        if row and row.digest == _hash([*key, row.totals]):
            totals = json.loads(row.totals)
            if totals["root_count"] == len(roots):
                return totals
        totals = self._retained_totals(s, pid, epoch, roots)
        # A foreground miss can happen outside the watched drafts. Publish
        # only after idle, using the same epoch guard as regular preparation.
        if self.service.projections.running:
            self.service.projections.defer(("rollup", pid), lambda: self._publish_idle(key, totals))
        return totals

    def _publish_idle(self, key, totals):
        from ..models import now
        from ..reading import ReadingService

        with ReadingService(self.service).db() as s:
            busy = s.scalar(text("""SELECT EXISTS(SELECT 1 FROM job WHERE state IN ('queued','running'))
                OR EXISTS(SELECT 1 FROM upload_session WHERE complete=0 AND expires_at>:now)"""), {"now": now()})
        if not busy and not self.service.projections.running and not self.service.stop.is_set():
            self._publish_totals(key, totals)

    def _publish_totals(self, key, totals):
        # Idle worker only, after releasing the read snapshot. A simultaneous
        # root change cannot match the old root hash; an epoch change cancels
        # publication. A stale row is harmless and replaced at the next pass.
        pid, epoch, root_hash = key
        payload = json.dumps(totals, sort_keys=True, separators=(",", ":"))
        with self.service.engine.begin() as connection:
            connection.execute(text("""INSERT INTO retained_project_total(project, epoch, roots, totals, digest)
                SELECT :pid, :epoch, :roots, :totals, :digest FROM storage_read_epoch
                WHERE id=1 AND token=:epoch AND EXISTS (SELECT 1 FROM project WHERE id=:pid)
                ON CONFLICT(project) DO UPDATE SET epoch=excluded.epoch, roots=excluded.roots,
                    totals=excluded.totals, digest=excluded.digest
                WHERE retained_project_total.digest!=excluded.digest
                   OR retained_project_total.totals!=excluded.totals"""),
                {"pid": pid, "epoch": epoch, "roots": root_hash, "totals": payload,
                 "digest": _hash([*key, payload])})

    def _retained_totals(self, s, pid, epoch, roots):
        """Extend only if all previously counted objects and their links remain intact."""
        with self.service.projections.accounting:
            return self._walk_retained(s, pid, epoch, roots)

    @stage("walk_retained")
    def _walk_retained(self, s, pid, epoch, roots):
        marker = s.info.get("retained_marker")
        cache = self.service.projections
        slot = ["v2" if len(roots) >= 64 else "v1", pid]
        prior = getattr(self.service, "_retained_closure", None)
        if marker and (not prior or prior[0] != pid):
            data = cache.get("closure", slot, binary=True)
            if data and len(data) >= 4:
                end = len(data) - 4 - int.from_bytes(data[-4:], "big")
                if 0 <= end < len(data) - 4 and end % 32 == 0:
                    saved_epoch, saved_roots, totals, saved_marker, *prefix = json.loads(bytes(data[end:-4]))
                    if set(saved_roots) <= roots:
                        from .object_links import packed_hashes

                        base = None
                        if prefix:
                            raw = cache.get("closure-base", [pid, prefix[0]], binary=True)
                            if raw and len(raw) % 32 == 0 and hashlib.sha256(raw).hexdigest() == prefix[0]:
                                base = _ClosureBase(prefix[0], raw)
                        if (not prefix or base) and totals["objects"] * 32 == end + (len(base.data) if base else 0):
                            restored = _DigestQueue(base=base)
                            for digest in packed_hashes(data[:end]):
                                restored.add(digest)
                            prior = pid, saved_epoch, frozenset(saved_roots), restored, totals, tuple(saved_marker)
            del data
        extend = prior and prior[0] == pid and prior[2] <= roots
        if extend and prior[1] != epoch:
            extend = marker and prior[5] and self._unchanged(s, prior[3], prior[5], marker)
        if extend and prior[2] == roots:
            self.service._retained_closure = prior if prior[4]["objects"] <= RETAINED_MEMORY_OBJECTS else None
            return dict(prior[4])
        # Exclusive accounting lock. A failed extension must not leave a
        # partially populated queue reachable by the next request.
        self.service._retained_closure = None
        prepared = None
        if not extend and marker and s.info.get("vks_packed_only") and 64 <= len(roots) <= 4096:
            prepared = _ClosureBase.build(s, roots)
        if prepared:
            base, delta = prepared
            cache.put("closure-base", [pid, base.identity], base.data)
            queue = _DigestQueue(base=base)
        else:
            queue = prior[3] if extend else _DigestQueue()
            delta = queue.extend_roots(s, roots - prior[2] if extend else roots, sizes=True, stream=True)
        result = {k: n + (prior[4][k] if extend else 0) for k, n in delta.items()}
        result["root_count"] = len(roots)
        if result["objects"] <= RETAINED_DISK_OBJECTS and len(roots) <= 4096:
            if result["objects"] <= RETAINED_MEMORY_OBJECTS:
                self.service._retained_closure = (pid, epoch, frozenset(roots), queue, result, marker)
            if marker:
                prefix = [queue.base.identity] if queue.base else []
                header = json.dumps([epoch, sorted(roots), result, marker, *prefix]).encode()
                # Write the queue without duplicating the entire digest buffer.
                queue.data.extend(header)
                queue.data.extend(len(header).to_bytes(4, "big"))
                try:
                    cache.put("closure", slot, queue.data)
                finally:
                    del queue.data[len(queue.links) * 32:]
        return result

    @staticmethod
    def _unchanged(s, queue, previous, current):
        if previous == current:
            return True
        start, token = previous
        if not 0 < current[0] - start < 4096:
            return False
        rows = s.execute(text("""SELECT seq,token,parent FROM retained_change
            WHERE seq>=:start ORDER BY seq"""), {"start": start})
        expected = start
        for seq, stamp, parent in rows:
            if seq != expected or (seq == start and stamp != token):
                return False
            if seq != start and (not parent or not HASH.fullmatch(parent) or queue.contains(bytes.fromhex(parent))):
                return False
            expected += 1
        return expected == current[0] + 1

    @staticmethod
    def _object_totals(s, roots):
        if s.get_bind().dialect.name == "sqlite":
            queue = _DigestQueue()
            totals = queue.extend_roots(s, roots, sizes=True)
        else:
            totals = StorageService._sizes(s, reachable(s, roots))
        return {**totals, "root_count": len(roots)}

    @staticmethod
    def _sizes(s, hashes, *, packed=False):
        totals = {"objects": 0, "raw_bytes": 0, "inline_encoded_bytes": 0, "file_encoded_bytes": 0}
        sqlite = s.get_bind().dialect.name == "sqlite"
        if packed:
            # The size scan aggregates in one pass without a temporary GROUP BY
            # tree, so it can consume a larger slice than the child frontier.
            batch_size = 65536 * 32
            batches = (memoryview(hashes)[i:i + batch_size] for i in range(0, len(hashes), batch_size))
        else:
            batches = batched(sorted(hashes) if sqlite else hashes, 32768 if sqlite else 500)
        for group in batches:
            if packed:
                count, raw, inline, files = s.execute(_PACKED_SIZES, {"keys": group}).one()
                totals["objects"] += count
                totals["raw_bytes"] += raw
                totals["inline_encoded_bytes"] += inline
                totals["file_encoded_bytes"] += files
                continue
            if not sqlite:
                statement = (
                    select(
                        ObjectCatalog.location,
                        func.count(),
                        func.sum(ObjectCatalog.raw_size),
                        func.sum(ObjectCatalog.stored_size),
                    )
                    .where(ObjectCatalog.hash.in_(group), ObjectCatalog.state == "available")
                    .group_by(ObjectCatalog.location)
                )
            else:
                # The covering index lets SQLite avoid the catalog BLOB pages.
                statement = text("""
                    SELECT location, count(*), sum(raw_size), sum(stored_size)
                    FROM json_each(:keys) AS k CROSS JOIN v5_object_catalog c INDEXED BY ix_vks_storage_sizes
                    ON c.hash = k.value WHERE c.state = 'available' GROUP BY location
                """).bindparams(keys=json.dumps(list(group)))
            for location, num, raw, encoded in s.execute(statement):
                totals["objects"] += num
                totals["raw_bytes"] += raw
                bucket = "inline_encoded_bytes" if location == "inline" else "file_encoded_bytes"
                totals[bucket] += encoded
        if totals["objects"] != (len(hashes) // 32 if packed else len(hashes)):
            raise DomainError("VKS_OBJECT_CORRUPT", "版本统计发现对象缺失", 409)
        return totals

    def _plan(self, s, actor, kind, payload, *, pid=None):
        expires_at = future(PLAN_LIFETIME)
        plan = StoragePlan(
            id=uid(),
            project_id=pid,
            actor_id=actor.id,
            kind=kind,
            state="planned",
            expires_at=expires_at,
            fingerprint=_hash(payload),
            payload=payload,
        )
        s.add(plan)
        return plan

    def _load_plan(self, s, actor, plan_id, fingerprint, kind, pid=None):
        plan = s.get(StoragePlan, plan_id)
        if not plan or plan.actor_id != actor.id or plan.project_id != pid or plan.kind != kind:
            raise DomainError("VKS_NOT_FOUND", "未找到存储计划", 404)
        if plan.fingerprint != fingerprint or _hash(plan.payload) != fingerprint or plan.expires_at < now():
            raise _expired()
        return plan

    def _candidates(self, s):
        if _leased(s):
            return []
        before = future(-AGE.total_seconds())
        protected = _protected(self.service, s)
        result = []
        for row in s.scalars(
            select(ObjectCatalog)
            .where(
                ObjectCatalog.state == "available",
                ObjectCatalog.location != "legacy",
                ObjectCatalog.created_at < before,
            )
            .order_by(ObjectCatalog.created_at, ObjectCatalog.hash)
        ):
            if row.hash not in protected:
                result.append([row.hash, row.storage_generation, row.stored_size])
                if len(result) == MAX_PLAN_OBJECTS:
                    break
        return result

    def _orphan_files(self, s):
        if _leased(s):
            return []
        directory = self.service.objects.directory / "sha256"
        if directory.is_symlink() or not directory.is_dir():
            return []
        cutoff = time() - AGE.total_seconds()

        def candidates():
            for shard in directory.iterdir():
                if not re.fullmatch("[0-9a-f]{2}", shard.name) or shard.is_symlink() or not shard.is_dir():
                    continue
                for path in shard.iterdir():
                    tail, separator, remainder = path.name.partition(".")
                    generation, _, codec = remainder.partition(".")
                    key = shard.name + tail
                    if not separator or not HASH.fullmatch(key) or not GENERATIONS.fullmatch(generation) or codec not in {"raw", "zstd"}:
                        continue
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                        yield key, generation, codec, info.st_size

        orphaned = []
        for part in batched(candidates(), 400):
            live = {
                (key, generation, codec) for key, generation, codec in s.execute(
                    select(ObjectCatalog.hash, ObjectCatalog.storage_generation, ObjectCatalog.codec).where(
                        ObjectCatalog.hash.in_({key for key, _, _, _ in part}),
                        ObjectCatalog.location == "file",
                    )
                )
            }
            orphaned.extend(item for item in part if item[:3] not in live)
            if len(orphaned) >= MAX_PLAN_OBJECTS:
                break
        return orphaned[:MAX_PLAN_OBJECTS]

    def prepare_gc(self, actor):
        _owner(self.service, actor)
        with self.service.db() as s:
            write_fence(s)
            items = self._candidates(s)
            orphans = self._orphan_files(s)
            leased = _leased(s)
            staging, staging_bytes, _ = (0, 0, 0) if leased else self.service.objects.stale_preparations(
                time() - AGE.total_seconds(), MAX_PLAN_OBJECTS,
            )
            plan = self._plan(s, actor, "gc", {"objects": items})
            return {
                "plan_id": plan.id,
                "fingerprint": plan.fingerprint,
                "expires_at": plan.expires_at,
                "objects": len(items),
                "encoded_bytes": sum(item[2] for item in items),
                "active_lease": leased,
                "quarantine_seconds": int(QUARANTINE.total_seconds()),
                "orphan_objects": len(orphans),
                "orphan_encoded_bytes": sum(item[3] for item in orphans),
                "staging_directories": staging,
                "staging_bytes": staging_bytes,
            }

    def quarantine(self, actor, plan_id, fingerprint):
        _owner(self.service, actor)
        with self.service.db() as s:
            write_fence(s)
            plan = self._load_plan(s, actor, plan_id, fingerprint, "gc")
            items = plan.payload["objects"]
            if plan.state == "quarantined":
                return {"objects": len(items), "state": plan.state}
            current = {tuple(item) for item in self._candidates(s)}
            if any(tuple(item) not in current for item in items):
                raise _expired()
            stamp = now()
            for key, _generation, _size in items:
                row = s.get(ObjectCatalog, key)
                row.state = "quarantined"
                row.quarantined_at = stamp
            plan.state = "quarantined"
            return {"objects": len(items), "state": plan.state}

    def _claim_deletions(self):
        with self.service.db() as s:
            write_fence(s)
            if _leased(s):
                return []
            s.execute(delete(RetentionRoot).where(RetentionRoot.expires_at < now()))
            protected = _protected(self.service, s)
            before = future(-QUARANTINE.total_seconds())
            rows = {
                row.hash: row
                for row in s.scalars(
                    select(ObjectCatalog).where(
                        (ObjectCatalog.state == "deleting")
                        | ((ObjectCatalog.state == "quarantined") & (ObjectCatalog.quarantined_at < before)),
                        ObjectCatalog.location != "legacy",
                    )
                ).all()
                if row.hash not in protected
            }
            if not rows:
                return []
            # An unreachable parent may still be in its quarantine window. Keep
            # its dependents until the complete unprotected subgraph is eligible.
            blocked = set()
            outgoing = defaultdict(set)
            for parent, child in dependency_edges(s):
                if child in rows:
                    if parent in rows:
                        outgoing[parent].add(child)
                    else:
                        blocked.add(child)
            pending = list(blocked)
            while pending:
                descendants = outgoing.pop(pending.pop(), set()) - blocked
                blocked.update(descendants)
                pending.extend(descendants)
            claimed = {key: row for key, row in rows.items() if key not in blocked}
            for batch in batched(claimed, 400):
                s.execute(delete(ObjectEdge).where(ObjectEdge.parent_hash.in_(batch)))
                s.execute(delete(ObjectLinkSet).where(ObjectLinkSet.parent_hash.in_(batch)))
            items = []
            for row in claimed.values():
                row.state = "deleting"
                row.delete_token = row.delete_token or uid()
                items.append((row.hash, row.storage_generation, row.delete_token))
            return items

    def sweep(self, actor):
        _owner(self.service, actor)
        deleted, released, retryable = 0, 0, 0
        for key, generation, token in self._claim_deletions():
            with self.service.db() as s:
                write_fence(s)
                row = s.get(ObjectCatalog, key)
                if row is None or (row.state, row.storage_generation, row.delete_token) != (
                    "deleting",
                    generation,
                    token,
                ):
                    continue
                try:
                    if row.location == "file":
                        self.service.objects.file_path(key, row.codec, generation).unlink(missing_ok=True)
                except OSError:
                    retryable += 1
                    continue
                s.delete(row)
                deleted += 1
                released += row.stored_size
        with self.service.db() as s:
            write_fence(s)
            for key, generation, codec, size in self._orphan_files(s):
                try:
                    self.service.objects.file_path(key, codec, generation).unlink()
                except FileNotFoundError:
                    continue
                except OSError:
                    retryable += 1
                    continue
                deleted += 1
                released += size
            if not _leased(s):
                staging, staging_bytes, staging_retries = self.service.objects.stale_preparations(
                    time() - AGE.total_seconds(), MAX_PLAN_OBJECTS, remove=True,
                )
                deleted += staging
                released += staging_bytes
                retryable += staging_retries
        return {"objects": deleted, "encoded_bytes_removed": released, "retries_pending": retryable}

    def _prunable(self, s, pid, keys):
        from .library_exports import protected_export_roots

        head = s.get(ProjectHead, pid)
        if head is None:
            return []
        named = set(s.scalars(select(Release.commit_id).where(Release.project_id == pid, Release.commit_id.in_(keys))))
        exports = protected_export_roots(s, pid)
        return [
            commit.id
            for commit in s.scalars(
                select(ProjectCommit).where(ProjectCommit.project_id == pid, ProjectCommit.id.in_(keys))
            )
            if commit.id not in named
            and commit.root_hash not in exports
            and commit.id != head.head_commit_id
            and s.get(RetentionRoot, ("commit", commit.id))
        ]

    def prepare_retention(self, actor, pid, keys):
        from .service import VersionService

        with self.service.db() as s:
            VersionService(self.service)._authorize(s, actor, pid, "knowledge:edit")
            write_fence(s)
            allowed = sorted(self._prunable(s, pid, keys))
            plan = self._plan(s, actor, "retention", {"commits": allowed}, pid=pid)
            return {
                "plan_id": plan.id,
                "fingerprint": plan.fingerprint,
                "expires_at": plan.expires_at,
                "commit_ids": allowed,
                "protected_count": len(set(keys)) - len(allowed),
            }

    def apply_retention(self, actor, pid, plan_id, fingerprint):
        from .service import VersionService

        with self.service.db() as s:
            VersionService(self.service)._authorize(s, actor, pid, "knowledge:edit")
            write_fence(s)
            plan = self._load_plan(s, actor, plan_id, fingerprint, "retention", pid)
            keys = plan.payload["commits"]
            if plan.state == "applied":
                return {"pruned_commits": len(keys)}
            if sorted(self._prunable(s, pid, keys)) != keys:
                raise _expired()
            for key in keys:
                s.delete(s.get(RetentionRoot, ("commit", key)))
            plan.state = "applied"
            self.service.audit(s, actor, pid, "version.retention", plan_id)
            return {"pruned_commits": len(keys)}
