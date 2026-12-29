"""Disposable read models. No credentials, grants or HTTP responses are persisted."""

import gc
import hashlib
import json
import os
import tempfile
import threading
import time
import zlib
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager

from sqlalchemy import text

from .read_metrics import observe

MIB = 1024 * 1024
FORMAT = 1


def install(connection):
    """Scope invalidation to a project, including out-of-process writes and rollback."""
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS read_generation (
        project TEXT PRIMARY KEY, token TEXT NOT NULL
    ) WITHOUT ROWID""")
    # Only a complete, explicit document map can cross versions. A fresh
    # identity cannot change a verified row. Cover all UNIQUE conflicts before
    # REPLACE, even when SQLite's recursive delete triggers are disabled.
    connection.exec_driver_sql("""INSERT OR IGNORE INTO read_generation(project,token)
        VALUES ('@mapped-corpus', hex(randomblob(16)))""")
    identities = {
        "entity": ("project_id", "type", "stable_key"),
        "entity_revision": ("entity_id", "content_sha256"),
        "artifact": ("project_id", "snapshot_id", "relative_path"),
    }
    for table, fields in identities.items():
        conflict = " AND ".join(f"{field}=NEW.{field}" for field in fields)
        for op in ("INSERT", "UPDATE", "DELETE"):
            when = f"WHEN EXISTS (SELECT 1 FROM {table} WHERE id=NEW.id OR ({conflict}))" if op == "INSERT" else ""
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS mapped_corpus_{table}_{op}
                BEFORE {op} ON {table} {when} BEGIN
                UPDATE read_generation SET token=hex(randomblob(16)) WHERE project='@mapped-corpus';
                END""")
    connection.exec_driver_sql("""INSERT OR IGNORE INTO read_generation(project,token)
        VALUES ('@reference-rows', hex(randomblob(16)))""")
    for op in ("INSERT", "UPDATE", "DELETE"):
        connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS reference_rows_{op}
            AFTER {op} ON document_reference_index BEGIN
            UPDATE read_generation SET token=hex(randomblob(16)) WHERE project='@reference-rows';
            END""")
    # Named checkpoints also depend on payload bindings, relation membership
    # and evidence, including bulk SQL, REPLACE and writes by other processes.
    for table in ("relation", "evidence", "v5_revision_payload"):
        key = "@checkpoint-" + table
        connection.exec_driver_sql("INSERT OR IGNORE INTO read_generation(project,token) VALUES (?,hex(randomblob(16)))",
                                   (key,))
        for op in ("INSERT", "UPDATE", "DELETE"):
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS checkpoint_inputs_{table}_{op}
                AFTER {op} ON {table} BEGIN
                UPDATE read_generation SET token=hex(randomblob(16)) WHERE project='{key}';
                END""")
    # Dependencies for a successful text read cannot include a future object.
    # Unlike storage totals, those reads survive unrelated append-only writes.
    # BEFORE INSERT covers SQLite REPLACE even with recursive triggers disabled.
    connection.exec_driver_sql("""INSERT OR IGNORE INTO read_generation(project,token)
        VALUES ('@object-integrity', hex(randomblob(16)))""")
    for event, condition in (("BEFORE INSERT", "WHEN EXISTS (SELECT 1 FROM v5_object_catalog WHERE hash=NEW.hash)"),
                             ("AFTER UPDATE", ""), ("AFTER DELETE", "")):
        connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS read_integrity_{event.split()[1]}
            {event} ON v5_object_catalog {condition} BEGIN
            UPDATE read_generation SET token=hex(randomblob(16)) WHERE project='@object-integrity';
            END""")
    for table in ("entity", "entity_revision", "artifact", "source_snapshot", "analysis_set", "analysis_set_entity",
                  "document_presentation", "prototype_settings", "studio_workspace", "material_trash",
                  "document_diagram_count"):
        for operation in ("INSERT", "DELETE", "UPDATE"):
            records = ("OLD", "NEW") if operation == "UPDATE" else ("NEW" if operation == "INSERT" else "OLD",)
            actions = []
            for row in records:
                pid = f"{row}.project_id"
                if table in ("analysis_set_entity", "document_presentation"):
                    pid = f"(SELECT project_id FROM analysis_set WHERE id={row}.analysis_set_id)"
                elif table == "document_diagram_count":
                    pid = f"(SELECT project_id FROM entity_revision WHERE id={row}.revision_id)"
                actions.append(f"""INSERT INTO read_generation(project,token)
                    SELECT {pid}, hex(randomblob(16)) WHERE {pid} IS NOT NULL
                    ON CONFLICT(project) DO UPDATE SET token=excluded.token;""")
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS read_gen_{table}_{operation}
                AFTER {operation} ON {table} BEGIN {' '.join(actions)} END""")


def generation_query(pid):
    from sqlalchemy import column

    return text("""SELECT coalesce((SELECT token FROM read_generation WHERE project=:generation_project), i.token)
                             AS material_token, z.token AS storage_token,
                             (SELECT token FROM read_generation WHERE project='@object-integrity') AS integrity_token,
                             i.token AS source_token
                      FROM input_epoch i CROSS JOIN storage_read_epoch z WHERE i.id=1 AND z.id=1""").bindparams(
        generation_project=pid
    ).columns(*(column(k) for k in ("material_token", "storage_token", "integrity_token", "source_token")))


def remember_generation(s, pid, row):
    s.info.setdefault("vks_generation", {})[pid] = tuple(row)
    s.info["vks_source_token"] = row[3]


def generation(s, pid, *, material=False, scheduling=False):
    if s.bind.dialect.name != "sqlite" or not s.info.get("vks_read_only"):
        return None
    row = s.info.get("vks_generation", {}).get(pid)
    if row is None:
        row = s.execute(generation_query(pid)).one()
        remember_generation(s, pid, row)
    if material:
        return (row[0], row[2]) if row[2] else None
    return tuple(row[:3]) if scheduling else tuple(row[:2])


def owner(service, actor):
    return actor.human and actor.id == service.owner_id and not (actor.credential_id or "").startswith("oauth:")


def landing_module(modules):
    """Stable group and menu order, including unranked legacy entries."""
    groups = {}
    for module in modules:
        group = module.menu_group
        groups.setdefault(group.key if group else "", (group.order if group else None, []))[1].append(module)
    last = float("inf")
    for _, rows in sorted(groups.values(), key=lambda pair: last if pair[0] is None else pair[0]):
        available = (row for row in rows if row.has_graph)
        if first := min(available, key=lambda row: last if row.menu_order is None else row.menu_order, default=None):
            return first
    return None


class Projections:
    """Bounded compressed values and striped single-flight locks. Always validate scope before lookup."""

    def __init__(self, service):
        self.service = service
        self.watched = OrderedDict()
        self.restored = False
        self.next_check = 0
        self.next_storage = 0
        self.root = service.data_dir / "runtime" / "read-projections"
        self.enabled = service.engine.dialect.name == "sqlite" and os.getenv("VKS_READ_CACHE", "1") != "0"
        self.locks = [threading.RLock() for _ in range(32)]
        self.lock = threading.Lock()
        self.hot = OrderedDict()
        self.bytes = 0
        self.stats = Counter()
        self.pending = OrderedDict()
        self.samples = deque(maxlen=128) if os.getenv("VKS_READ_METRICS") == "1" else None
        self.scan_samples = deque(maxlen=128) if self.samples is not None else None
        self.inspections = {}
        self.running = 0
        self._idle_gc = False
        self._collect_after = None
        self.last_request = time.monotonic()
        self.disk = threading.Semaphore(1)
        # Keep a single writer to the bounded retained closure. Independent
        # physical observations are coalesced by their own projection key.
        self.accounting = threading.Lock()

    @contextmanager
    def preparing_dashboard(self, key):
        """Signal completion only. Waiters must acquire a fresh authorized snapshot."""
        if not key or self.on_disk("dashboard", key):
            yield None
            return
        slot = self._slot("dashboard", key)
        ready = threading.Event()
        with self.lock:
            self.inspections[slot] = ready
        try:
            yield ready
        finally:
            ready.set()
            with self.lock:
                self.inspections.pop(slot, None)

    def dashboard_waiter(self, key):
        if key:
            with self.lock:
                return self.inspections.get(self._slot("dashboard", key))

    def defer(self, key, action):
        with self.lock:
            self.pending[key] = action
            # Inspection and keyword preparation can discover more work after
            # the initial schedule. Keep the large membership walk behind
            # those interactive reads, without postponing another project.
            if isinstance(key, tuple) and key and key[0] in ("comparison", "document-statuses"):
                retained = ("retained", *key[1:])
                if retained in self.pending:
                    self.pending.move_to_end(retained)
            if len(self.pending) > 24:
                self.pending.popitem(last=False)

    def watch(self, actor, pid, aid):
        # Limit speculation to recently visited owner drafts, never retain sessions.
        if self.enabled and aid and owner(self.service, actor):
            with self.lock:
                if self.watched and next(reversed(self.watched)) == (pid, aid):
                    return
                self.watched.setdefault((pid, aid), None)
                self.watched.move_to_end((pid, aid))
                if len(self.watched) > 3:
                    self.watched.popitem(last=False)
            self.put("recent", actor.id, [pid, aid])

    def changed(self, pid, aid):
        """Signal only. Never read material or hold a database connection in the writer."""
        if not self.enabled:
            return
        with self.lock:
            self.watched[pid, aid] = None
            self.watched.move_to_end((pid, aid))
            if len(self.watched) > 3:
                self.watched.popitem(last=False)
            self.next_check = 0

    def _schedule(self):
        from .reading import ReadingService

        if not self.enabled:
            return
        if not self.restored:
            recent = self.get("recent", self.service.owner_id)
            # Recover the last committed material update even after an immediate
            # restart. Leave maintenance's processed marker entirely untouched.
            with ReadingService(self.service).db() as session:
                latest = session.execute(text("""
                    SELECT e.project_id, e.analysis_set_id FROM knowledge_origin_event e
                    JOIN studio_workspace w ON w.project_id=e.project_id AND w.analysis_set_id=e.analysis_set_id
                    WHERE e.kind IN ('documents_changed','source_imported')
                    ORDER BY e.created_at DESC, e.id DESC LIMIT 1
                """)).first()
            with self.lock:
                for item in (recent, latest):
                    if item and len(self.watched) < 3:
                        self.watched.setdefault(tuple(item), None)
                self.restored = True
        with self.lock:
            if not self.watched or time.monotonic() < self.next_check:
                return
            self.next_check = time.monotonic() + 30
            drafts = list(self.watched.items())
        with ReadingService(self.service).db() as session:
            from .business_graphs import BusinessGraphService
            from .graph_read_facts import sidecar_stamp

            graphs = BusinessGraphService(self.service)
            graph_epoch = session.scalar(text("SELECT token FROM graph_read_fact_epoch WHERE id=1"))
            for (pid, aid), last in reversed(drafts):
                try:
                    files = sidecar_stamp(graphs, pid)
                except (OSError, ValueError):
                    continue
                stamp = generation(session, pid, scheduling=True) + (graph_epoch, session.info["vks_source_token"], files)
                if last == stamp:
                    continue
                with self.lock:
                    if (pid, aid) not in self.watched:
                        continue
                    self.watched[pid, aid] = stamp
                stages = ("catalog", "inspection", "keywords", "retained")
                if last and last[0] == stamp[0] and last[2] == stamp[2] and stamp[2]:
                    stages = ("inspection",)
                    if last[4] != stamp[4]:
                        stages += ("keywords",)
                    if last[1] != stamp[1]:
                        stages += ("retained",)
                for stage in stages:
                    self._enqueue(stage, pid, aid)
        if time.monotonic() >= self.next_storage:
            self.next_storage = time.monotonic() + 240
            pid, aid = drafts[-1][0]
            self.defer("disk", lambda p=pid, a=aid: self._prepare("disk", p, a))

    def _enqueue(self, stage, pid, aid, *args):
        # Replace obsolete work for this stage rather than accumulating old versions.
        self.defer((stage, pid, aid), lambda: self._prepare(stage, pid, aid, *args))

    def _prepare(self, stage, pid, aid, *args):
        from .jobs import current_actor
        from .models import now
        from sqlalchemy import column, select
        from .reading import ReadingService, prime_read_scope
        from .service import Actor, DomainError

        service = self.service
        reader = ReadingService(service)
        try:
            with reader.db() as session:
                # Load only authorization inputs with the idle gate. The empty
                # scope principal is never used for a read or a grant decision.
                gate = text("""SELECT (SELECT EXISTS(SELECT 1 FROM job WHERE state IN ('queued','running'))
                        OR EXISTS(SELECT 1 FROM upload_session WHERE complete=0 AND expires_at>:now)
                        FROM studio_workspace WHERE project_id=:p AND analysis_set_id=:a) AS busy""").bindparams(
                    p=pid, a=aid, now=now()
                ).columns(column("busy")).subquery()
                busy, = prime_read_scope(session, Actor(service.owner_id, frozenset(), True), pid,
                                         query=select(gate).select_from(gate))
                if busy is None:
                    return
                if busy:
                    with self.lock:
                        if (pid, aid) in self.watched:
                            self.watched[pid, aid] = None
                            if stage == "disk":
                                self.next_storage = 0
                    return
                actor = current_actor(service, service.owner_id, pid, session)
                service.require(session, actor, pid)
                if not all(reader.permissions(session, actor, pid)):
                    return
            if self.running or self.service.stop.is_set():
                self._enqueue(stage, pid, aid, *args)
                return
            if stage == "disk":
                from .versioning.storage import StorageService
                StorageService(service).observed_summary(actor, max_age=240)
            elif stage == "catalog":
                from .interactive import InteractiveKnowledgeService
                InteractiveKnowledgeService(service).catalog(actor, pid, aid)
            elif stage == "keywords":
                from .knowledge_search import prepare_keyword_index
                prepare_keyword_index(reader, actor, pid, aid)
                # Separate idle slot so a foreground read can interrupt after
                # indexing. Recheck the workspace, permissions and busy gate.
                self._enqueue("document-statuses", pid, aid)
            elif stage == "document-statuses":
                from .knowledge_views import PropertyQuery, query_views

                query_views(service, actor, pid, PropertyQuery(
                    analysis_set_id=aid, limit=1, definition={"columns": ["references.resolution_status"]},
                ))
            elif stage == "inspection":
                from .business_graphs import BusinessGraphService, management_summary
                from .graph_read_facts import read_facts
                with reader.db() as session, read_facts(session, pid, actor=actor, aid=aid) as facts:
                    overview, _ = management_summary(BusinessGraphService(service), session, actor, pid, aid)
                    prepared = session.info.get("vks_prepared_landing")
                if facts and facts.dirty:
                    facts.publish(service)
                if overview.versioned and overview.available_count:
                    self._enqueue("comparison", pid, aid)
                    # Same default as the reader. Warm one module only, never all scenes.
                    module = landing_module(overview.modules)
                    if module and module.graph_key != prepared:
                        self._enqueue("canvas", pid, aid, module.graph_key)
            elif stage == "comparison":
                from .business_graphs import BusinessGraphService, workspace_comparison
                from .graph_read_facts import read_facts
                from .materials import MaterialService

                with reader.db() as session, read_facts(session, pid, actor=actor, aid=aid) as facts:
                    version = MaterialService(service).latest_visible_version(session, actor, pid)
                    if version:
                        workspace_comparison(BusinessGraphService(service), session, actor, pid, aid, version, facts)
                if facts and facts.dirty:
                    facts.publish(service)
            elif stage == "canvas":
                from .business_graphs import BusinessGraphService

                summary = BusinessGraphService(service).summary(actor, pid, None, args[0], aid=aid, canvas=True)
                scene = summary.initial_scene
                if scene and len(scene.main_path) > 1:
                    self._enqueue("next-node", pid, aid, args[0], scene.key, scene.main_path[1])
            elif stage == "next-node":
                from .business_graphs import BusinessGraphService

                BusinessGraphService(service).scenario(actor, pid, None, args[0], args[1], aid=aid,
                                                       node=args[2], compact=True)
            elif stage == "retained":
                from .versioning.storage import StorageService
                StorageService(service).version_summary(actor, pid, _prepare=True)
        except DomainError as exc:
            if stage in ("keywords", "retained") and exc.code == "VKS_CANCELLED" and not service.stop.is_set():
                # Completed partitions are immutable. Retry through the same
                # idle queue, rechecking permissions and generation on resume.
                self._enqueue(stage, pid, aid, *args)
                self.stats[stage, "yielded"] += 1
            else:
                self.stats[stage, "unavailable"] += 1

    @contextmanager
    def studio_gc(self):
        """Only tune the dedicated Studio process, never an embedded API or a test client."""
        from .jobs import dispatch_mode

        original = gc.get_threshold()
        if not (os.getenv("VKS_STUDIO_IDLE_GC") == "1" and os.getenv("VKS_LAUNCHER_INSTANCE")
                and dispatch_mode() == "local" and gc.isenabled() and original == (700, 10, 10)):
            yield
            return
        # Raise only the allocation threshold. Keep automatic collections as
        # the backstop during sustained traffic with no idle window.
        tuned = (8400, *original[1:])
        gc.set_threshold(*tuned)
        self._idle_gc = True
        try:
            yield
        finally:
            self._idle_gc = False
            self._collect_after = None
            if gc.get_threshold() == tuned:
                gc.set_threshold(*original)

    def graph_read_finished(self):
        # Called with the request counter lock. One pending collection per
        # burst. A full collection in the meantime satisfies this request.
        if self._idle_gc and gc.get_count()[2]:
            self._collect_after = gc.get_stats()[2]["collections"]

    def idle(self):
        with self.lock:
            if self.running or time.monotonic() - self.last_request < 3 or self.service.stop.is_set():
                return
            pending, self._collect_after = self._collect_after, None
        # Finalizers may re-enter application code. Never run them under the
        # projection lock, a database transaction or a request handler.
        if pending is not None and self._idle_gc and gc.isenabled() and gc.get_stats()[2]["collections"] == pending:
            start = time.monotonic()
            freed = gc.collect(2)
            self.stats["idle_gc", "runs"] += 1
            self.stats["idle_gc", "collected"] += freed
            self.stats["idle_gc", "ms"] += round((time.monotonic() - start) * 1000)
            return
        self._schedule()
        with self.lock:
            if self.running or not self.pending or time.monotonic() - self.last_request < 3:
                return
            key, action = self.pending.popitem(last=False)
        with self.disk:
            start = time.monotonic()
            try:
                action()
            except Exception:
                # Never poison the stamp after transient failures.
                with self.lock:
                    self.next_storage = 0
                    for draft in self.watched:
                        self.watched[draft] = None
                raise
            finally:
                if self.samples is not None:
                    stage = key[0] if isinstance(key, tuple) else key
                    self.samples.append((stage, round((time.monotonic() - start) * 1000)))

    def _slot(self, kind, key):
        raw = json.dumps([FORMAT, kind, key], ensure_ascii=False, sort_keys=True).encode()
        return hashlib.sha256(raw).hexdigest()

    def on_disk(self, kind, key):
        """A hint for memory eviction only. get() always verifies the checksum separately."""
        if not self.enabled or key is None:
            return False
        try:
            path = self.root / self._slot(kind, key)
            return not (self.root.parent.is_symlink() or self.root.is_symlink() or path.is_symlink()) and path.is_file()
        except OSError:
            return False

    def get(self, kind, key, *, binary=False):
        if not self.enabled or key is None:
            return None
        slot = self._slot(kind, key)
        with self.lock:
            value = self.hot.get(slot)
            if value:
                self.hot.move_to_end(slot)
        try:
            if not value:
                path = self.root / slot
                if path.is_symlink() or self.root.is_symlink() or self.root.parent.is_symlink():
                    return None
                with path.open("rb") as f:
                    value = f.read(24 * MIB + 1)
                digest = hashlib.sha256(slot.encode())
                digest.update(memoryview(value)[32:])
                if len(value) > 24 * MIB or value[:32] != digest.digest():
                    return None
                if not binary:
                    self._remember(slot, value)
            if binary:
                observe("cache_hits")
                self.stats[kind, "hit"] += 1
                return memoryview(value)[32:]
            decode = zlib.decompressobj()
            raw = decode.decompress(memoryview(value)[32:], 64 * MIB)
            if not decode.eof:
                return None
            result = json.loads(raw)
            observe("cache_hits")
            self.stats[kind, "hit"] += 1
            return result
        except (OSError, ValueError, zlib.error, RecursionError):
            observe("cache_misses")
            self.stats[kind, "miss"] += 1
            return None

    def _remember(self, slot, value):
        with self.lock:
            self.bytes -= len(self.hot.pop(slot, b""))
            self.hot[slot] = value
            self.bytes += len(value)
            while self.bytes > 24 * MIB or len(self.hot) > 96:
                self.bytes -= len(self.hot.popitem(last=False)[1])

    def put(self, kind, key, value):
        if not self.enabled or key is None:
            return
        slot = self._slot(kind, key)
        temporary = None
        try:
            binary = isinstance(value, (bytes, bytearray, memoryview))
            if binary:
                data = value
            else:
                raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
                if len(raw) > 64 * MIB:
                    return
                data = zlib.compress(raw, 1)
            digest = hashlib.sha256(slot.encode())
            digest.update(data)
            if len(data) + digest.digest_size > 24 * MIB:
                return
            if not binary:
                self._remember(slot, digest.digest() + data)
            if self.root.parent.is_symlink() or self.root.is_symlink():
                return
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as f:
                temporary = f.name
                f.write(digest.digest())
                f.write(data)
            os.replace(temporary, self.root / slot)
            temporary = None
            files = sorted((x for x in self.root.iterdir() if len(x.name) == 64 and not x.is_symlink()),
                           key=lambda x: x.stat().st_mtime_ns, reverse=True)
            size = 0
            for i, path in enumerate(files):
                size += path.stat().st_size
                if (i >= 96 or size > 192 * MIB) and all(c in "0123456789abcdef" for c in path.name):
                    path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError, RecursionError):
            self.stats[kind, "skipped"] += 1
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    @contextmanager
    def building(self, kind, key, *, wait=True):
        if key is None or not self.enabled:
            yield True
            return
        lock = self.locks[hash(self._slot(kind, key)) % len(self.locks)]
        acquired = lock.acquire(blocking=wait)
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()

    def read(self, kind, key, compute):
        if not self.enabled or key is None:
            return compute()
        with self.building(kind, key):
            result = self.get(kind, key)
            if result is None:
                result = compute()
                self.put(kind, key, result)
            return result
