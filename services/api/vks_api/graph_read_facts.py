"""SQLite indexes for immutable graph source selections and section maps."""

import json
import logging
import sqlite3
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from .service import canonical, sha

LOG = logging.getLogger(__name__)
# Workspaces can retain the same graph root across an upgrade. Never
# deserialize a prior policy's inspection, status or comparison as current.
_REVIEW_POLICY_VERSION = 5
_STATE = "vks_graph_read_facts"
_TOKEN = "SELECT token FROM graph_read_fact_epoch WHERE id=1"


def install_sqlite(connection):
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS graph_read_fact_epoch (
        id INTEGER PRIMARY KEY CHECK (id=1), token TEXT NOT NULL)""")
    connection.exec_driver_sql("INSERT OR IGNORE INTO graph_read_fact_epoch VALUES (1, lower(hex(randomblob(16))))")
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS graph_read_selection (
        project TEXT NOT NULL, root TEXT NOT NULL, entity TEXT NOT NULL, revision TEXT,
        PRIMARY KEY (project, root, entity)
    ) WITHOUT ROWID""")
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS graph_read_section_map (
        project TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY (project, fingerprint)
    ) WITHOUT ROWID""")
    # A deleted/replaced revision can invalidate a formerly complete document
    # mapping. Inserts cannot invalidate a mapping that already passed in full.
    for table in ("entity", "entity_revision"):
        for operation in ("UPDATE", "DELETE"):
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS graph_fact_{table}_{operation.lower()}
                AFTER {operation} ON {table} BEGIN
                DELETE FROM graph_read_section_map WHERE project=OLD.project_id;
                UPDATE graph_read_fact_epoch SET token=lower(hex(randomblob(16))) WHERE id=1;
            END""")
    # State objects are content addressed. Quarantine or physical deletion must
    # send readers back through the object integrity checks.
    for event, when in (
        ("DELETE", ""),
        ("UPDATE OF inline_data, state, storage_generation",
         "WHEN OLD.inline_data IS NOT NEW.inline_data OR OLD.state != NEW.state OR OLD.storage_generation != NEW.storage_generation"),
    ):
        kind = event.split()[0].lower()
        connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS graph_fact_object_{kind}
            AFTER {event} ON v5_object_catalog {when} BEGIN
            DELETE FROM graph_read_selection;
            UPDATE graph_read_fact_epoch SET token=lower(hex(randomblob(16))) WHERE id=1;
        END""")

    connection.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS graph_fact_manifest_update
        AFTER UPDATE OF manifest_json, manifest_sha256, storage_format ON knowledge_release BEGIN
        DELETE FROM graph_read_selection WHERE project=OLD.project_id AND root LIKE 'manifest:%';
        UPDATE graph_read_fact_epoch SET token=lower(hex(randomblob(16))) WHERE id=1;
    END""")

    # Workspace root and input_epoch cover selection changes. History
    # availability can change independently of both, including via raw SQL.
    # read_gen already updates BOTH projects when ownership moves. Remove
    # the legacy global triggers only where that project token is sufficient.
    # INSERT OR REPLACE can remove an old analysis by ID without firing DELETE.
    # Retire the old key once, including for an application rollback.
    connection.exec_driver_sql("""UPDATE graph_read_fact_epoch SET token=lower(hex(randomblob(16)))
        WHERE id=1 AND EXISTS (SELECT 1 FROM sqlite_master WHERE type='trigger'
                              AND name='graph_scope_analysis_set_update')""")
    for table in ("material_trash", "studio_workspace", "analysis_set", "prototype_settings"):
        for op in ("insert", "update", "delete"):
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS graph_scope_{table}_{op}")
    connection.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS graph_scope_analysis_replace
        BEFORE INSERT ON analysis_set WHEN EXISTS (
            SELECT 1 FROM analysis_set WHERE id=NEW.id AND project_id<>NEW.project_id
        ) BEGIN
            UPDATE graph_read_fact_epoch SET token=lower(hex(randomblob(16))) WHERE id=1;
        END""")
    connection.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS graph_scope_analysis_move
        BEFORE UPDATE OF id ON analysis_set WHEN EXISTS (
            SELECT 1 FROM analysis_set WHERE id=NEW.id AND project_id<>NEW.project_id
        ) BEGIN
            UPDATE graph_read_fact_epoch SET token=lower(hex(randomblob(16))) WHERE id=1;
        END""")
    for table in ("v5_retention_root", "project_commit", "knowledge_release"):
        for op in ("INSERT", "UPDATE", "DELETE"):
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS graph_scope_{table}_{op.lower()}
                AFTER {op} ON {table} BEGIN
                UPDATE graph_read_fact_epoch SET token=lower(hex(randomblob(16))) WHERE id=1;
            END""")


def sidecar_stamp(graphs, pid):
    from .business_graph_supplements import GraphSupplements

    # Both legacy links and coverage receipts can change outside the DB.
    # Receipt writers atomically replace files in the project directory.
    def stamp(path):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size

    return (
        stamp(GraphSupplements(graphs)._path(pid)),
        stamp(graphs.directory / "supplement-coverage" / pid),
        stamp(graphs.directory / "projects" / f"{pid}.json"),
    )


def workspace_key(graphs, s, actor, pid, aid):
    """Authorize this transaction first. Only the local full-access owner can reuse a projection."""
    from .versioning.graphs import graph_read_root

    service = graphs.links.service
    facts = active(s, pid)
    if not (facts and aid and actor.human and actor.id == service.owner_id and s.info.get("vks_read_only")):
        return None
    analysis, release = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
    if release or analysis.state == "frozen" or not all(graphs.reading.permissions(s, actor, pid)):
        return None

    s.info["vks_skip_provenance_prefetch"] = True
    try:
        sidecar = sidecar_stamp(graphs, pid)
    except OSError:
        return None
    root = graph_read_root(s, pid, None, aid)
    if root:
        return actor.id, actor.scopes, pid, aid, analysis.selection_version, root, facts.stamp, sidecar, _REVIEW_POLICY_VERSION
    return None


def active(s, project):
    facts = s.info.get(_STATE)
    return facts if facts and facts.project == project else None


@contextmanager
def read_facts(s, project, *, enabled=True, actor=None, aid=None):
    """Scope the immutable lookup cache to a single authorized snapshot."""
    if not enabled or s.bind.dialect.name != "sqlite":
        yield None
        return
    previous = s.info.get(_STATE)
    facts = active(s, project) or GraphReadFacts(s, project, actor=actor, aid=aid)
    s.info[_STATE] = facts
    try:
        yield facts
    finally:
        if previous is not facts:
            facts.review_blocks = None
        if previous is None:
            s.info.pop(_STATE, None)
        else:
            s.info[_STATE] = previous


def graph_scope(project, query=None):
    """Immutable generation keys and the current workspace in one statement."""
    from sqlalchemy import select, column, true
    from .materials import StudioWorkspace
    from .versioning.models import ProjectHead, ProjectCommit
    from .read_projections import generation_query

    tokens = generation_query(project).subquery()
    epoch = text("SELECT token FROM graph_read_fact_epoch WHERE id=1").columns(column("token")).subquery()
    if query is None:
        query = select(epoch).select_from(epoch)
    else:
        query = query.add_columns(epoch).join(epoch, true())
    return (query.add_columns(tokens, StudioWorkspace, ProjectHead, ProjectCommit)
            .join(tokens, true())
            .outerjoin(StudioWorkspace, StudioWorkspace.project_id == project)
            .outerjoin(ProjectHead, ProjectHead.project_id == StudioWorkspace.project_id)
            .outerjoin(ProjectCommit, (ProjectCommit.id == ProjectHead.head_commit_id)
                       & (ProjectCommit.project_id == project)))


class GraphReadFacts:
    def __init__(self, s, project, *, actor=None, aid=None):
        self.project = project
        if s.info.get("vks_read_only"):
            from .read_projections import remember_generation
            from .reading import prime_read_scope

            scope = s.info.get("vks_graph_scope", {}).get((project, aid))
            if scope is None:
                scope = prime_read_scope(s, actor, project, aid, query=graph_scope(project))
            self.token, material, storage, integrity, source, workspace, head, commit = scope
            remember_generation(s, project, (material, storage, integrity, source))
            if workspace:
                s.info.setdefault("vks_workspace_graph_roots", {})[project, workspace.analysis_set_id] = (
                    commit.root_hash if commit else None
                )
        else:
            material = None  # Non-read transactions never reuse workspace projections.
            self.token, source, storage = s.execute(text("""
                SELECT g.token, i.token, z.token FROM graph_read_fact_epoch g
                CROSS JOIN input_epoch i CROSS JOIN storage_read_epoch z
                WHERE g.id=1 AND i.id=1 AND z.id=1
            """)).one()
        self.stamp = self.token, source, storage, material
        self.selections = {}
        self.members = set()
        self.new_selections = {}
        self.new_members = set()
        self.new_outlines = {}
        self.new_evidence = set()
        self.releases = {}
        self.prefetched_roots = set()
        self.purged = set()
        self.trash_status = {}
        self.review_blocks = None
        self.revisions = {}
        self.witnesses = {}
        self.complete_roots = set()

    def remember_tree(self, service, actor_id, root, tree, *, directory=False):
        # Only immutable source facts; never retain ORM objects, grants or a rendered node.
        identity = (actor_id, self.project, root)
        keys = tree.read_keys()
        service._graph_tree_hint = identity, keys
        if directory and keys and actor_id == service.owner_id:
            service.projections.put("tree-hashes", identity, keys)
        if len(self.revisions) <= 8192 and sum(map(len, self.witnesses.values())) <= 32768:
            service._graph_evidence_hint = (
                (actor_id, self.project, self.stamp), dict(self.revisions),
                {key: frozenset(values) for key, values in self.witnesses.items()},
            )

    def prefetch_tree(self, service, s, actor_id, root):
        # The last overview contributes hashes only. Re-read the catalogue in
        # this transaction and let the object store verify each requested blob.
        from sqlalchemy import select
        from .object_store import ObjectCatalog

        proof = getattr(service, "_graph_evidence_hint", None)
        if proof and proof[0] == (actor_id, self.project, self.stamp):
            self.revisions.update(proof[1])
            self.witnesses.update(proof[2])
        previous, keys = getattr(service, "_graph_tree_hint", (None, ()))
        if not previous and actor_id == service.owner_id:
            previous = (actor_id, self.project, root)
            keys = service.projections.get("tree-hashes", previous)
            if not (isinstance(keys, list) and len(keys) <= 512
                    and all(isinstance(k, str) and len(k) == 64 for k in keys)):
                keys = ()
        if previous and previous[:2] == (actor_id, self.project) and keys:
            # A saved version shares immutable subtrees with its workspace.
            keys = (*keys, root)
            s.info["vks_graph_catalog"] = {row.hash: row for row in s.scalars(
                select(ObjectCatalog).where(ObjectCatalog.hash.in_(keys), ObjectCatalog.stored_size <= 65536)
            )}

    def prepare_history(self, s, release_ids, *, selections=True, include_manifests=False):
        """Retain the exact ORM rows used by baseline, _named and _commit.
        Purge status is valid only inside this read transaction.
        """
        from sqlalchemy import and_, select
        from sqlalchemy.orm import defer

        from .materials import MaterialTrash
        from .models import Release
        from .versioning.models import ProjectCommit, RetentionRoot

        stmt = (select(Release, ProjectCommit, RetentionRoot, MaterialTrash.target_id)
                .outerjoin(ProjectCommit, ProjectCommit.id == Release.commit_id)
                .outerjoin(RetentionRoot, and_(RetentionRoot.kind == "commit", RetentionRoot.owner_id == ProjectCommit.id))
                .outerjoin(MaterialTrash, and_(MaterialTrash.kind == "purged_version",
                                              MaterialTrash.project_id == Release.project_id,
                                              MaterialTrash.target_id == Release.id))
                # Resolve the requested identities in the primary-key index
                # first. Otherwise SQLite may read every large release row
                # for this project before applying a short JSON membership list.
                .where(Release.project_id == self.project, text("""
                    knowledge_release.rowid IN (
                        SELECT rowid FROM knowledge_release
                        WHERE id IN (SELECT value FROM json_each(:ids))
                    )
                """))
                .options(defer(Release.manifest_json)))
        requested = set(release_ids)
        known = requested & self.releases.keys()
        roots = {row.root_hash for rid in known if (row := self.releases[rid][0]).storage_format == "state_root"}
        missing = requested - known
        # Fetch small proof sets alongside their immutable roots. A partial
        # set is only a hint: _select still resolves every missing identity.
        if selections and 0 < len(missing) <= 48:
            from sqlalchemy import literal_column

            stmt = stmt.add_columns(literal_column("""(
                SELECT json_group_array(json_array(entity, revision)) FROM (
                    SELECT entity, revision FROM graph_read_selection
                    WHERE project=knowledge_release.project_id AND root=knowledge_release.root_hash
                    LIMIT 1024
                )
            )"""))
        # Many immutable roots share entity and revision IDs. Pool their
        # strings only for this bounded read, never across projects or actors.
        identifiers = {}

        def remember(root, entity, revision):
            entries = self.selections.setdefault(root, {})
            entries[identifiers.setdefault(entity, entity)] = identifiers.setdefault(revision, revision)

        rows = s.execute(stmt, {"ids": canonical(sorted(missing))}) if missing else ()
        for release, commit, retention, purged, *proof in rows:
            self.releases[release.id] = (release, commit, retention)
            if purged:
                self.purged.add(release.id)
            if release.storage_format == "state_root":
                roots.add(release.root_hash)
                if proof:
                    root = release.root_hash
                    entries = json.loads(proof[0])
                    self.selections.setdefault(root, {})
                    for entity, revision in entries:
                        remember(root, entity, revision)
                    self.prefetched_roots.add(root)
                    if len(entries) < 1024:
                        self.complete_roots.add(root)
        # Bound speculative memory. Missing pairs still go through _select,
        # which checks the index and then resolves the actual tree.
        # Legacy source manifests have the same immutable pair index but
        # no state root. Keep their keys out of the tree navigation result.
        manifests = {
            self._manifest_key(row) for rid in requested & self.releases.keys()
            if (row := self.releases[rid][0]).storage_format == "legacy_manifest"
        } if selections and include_manifests else set()
        if selections and (pending := (roots | manifests) - self.prefetched_roots):
            self.prefetched_roots.update(pending)
            loaded = 0
            for root, entity, revision in s.execute(text("""
                SELECT root, entity, revision FROM graph_read_selection
                WHERE project=:project AND root IN (SELECT value FROM json_each(:roots))
                LIMIT 50000
            """), {"project": self.project, "roots": canonical(sorted(pending))}):
                remember(root, entity, revision)
                loaded += 1
            if loaded < 50000:
                self.complete_roots.update(pending)
        return roots

    def prepare_graphs(self, service, s, pairs):
        """Warm exact historical graph paths. Callers still validate every projection."""
        from collections import defaultdict

        from sqlalchemy import select

        from .graph_progress_evidence import live_revisions, membership
        from .interactive_targets import package_root_ids
        from .object_store import ObjectCatalog
        from .service import DomainError
        from .versioning.graphs import graph_revision
        from .versioning.state_tree import StateTree

        if not s.info.get("vks_read_only") or not pairs or len(pairs) > 512:
            return
        pid = self.project
        if missing := {rid for rid, _ in pairs} - self.releases.keys():
            self.prepare_history(s, missing, selections=False)
        requests = defaultdict(set)
        for rid, key in pairs:
            if rid in self.releases and (root := self.releases[rid][0].root_hash):
                requests[root].add(key)
        if not requests:
            return
        tree = StateTree.for_read(service.objects, s)
        tree.prefetch_collections(pid, requests, {"workspace", "graphs"})
        refs = tree.find_across(pid, "graphs", requests)
        records = tree.record_values((ref for group in refs.values() for ref in group.values() if ref), batch_size=512)
        if not records:
            return
        if missing := {row["release_id"] for row in records.values()} - self.releases.keys():
            self.prepare_history(s, missing)
        hashes = {row["payload_hash"] for row in records.values()}
        s.scalars(select(ObjectCatalog).where(ObjectCatalog.hash.in_(hashes))).all()
        citations = defaultdict(set)
        for record in records.values():
            rid = record["release_id"]
            if rid not in self.releases:
                continue
            try:
                proposal = graph_revision(service, s, pid, record)
            except DomainError:
                # An unavailable graph is reported only if reached by its normal reader.
                continue
            for ref in [*proposal.inputs, *proposal.graph.evidence]:
                citations[rid].update((str(ref.document_revision_id), str(ref.section_revision_id)))
        rows = live_revisions(s, pid, {key for ids in citations.values() for key in ids})
        membership(s, pid, {key for key, row in rows.items() if row.kind == "document"}, self)
        packages = set(package_root_ids(service, s, pid))
        wanted = defaultdict(set)
        for rid, ids in citations.items():
            if root := self.releases[rid][0].root_hash:
                wanted[root].update(packages)
                wanted[root].update(rows[key].entity_id for key in ids if key in rows)
        paths = {root: keys - self.selections.get(root, {}).keys() for root, keys in wanted.items()}
        if sum(map(len, paths.values())) > 50000:
            return
        paths = tree.find_across(pid, "entities", {root: keys for root, keys in paths.items() if keys})
        values = tree.record_values((ref for group in paths.values() for ref in group.values() if ref), batch_size=1024)
        for root, group in paths.items():
            cache = self.selections.setdefault(root, {})
            for eid, ref in group.items():
                cache[eid] = self.new_selections[root, eid] = values[ref]["id"] if ref else None

    def _select(self, s, root, entity_ids, resolve):
        requested = list(dict.fromkeys(entity_ids))
        cache = self.selections.setdefault(root, {})
        missing = [key for key in requested if key not in cache]
        if missing and root not in self.complete_roots:
            cache.update(s.execute(text("""
                SELECT entity, revision FROM graph_read_selection
                WHERE project=:project AND root=:root AND entity IN (SELECT value FROM json_each(:ids))
            """), {"project": self.project, "root": root, "ids": canonical(missing)}).tuples().all())
            missing = [key for key in missing if key not in cache]
        if missing:
            selected = resolve(missing)
            found = {key: selected.get(key) for key in missing}
            cache.update(found)
            self.new_selections.update({(root, key): value for key, value in found.items()})
        return {key: cache[key] for key in requested if cache[key] is not None}

    def select(self, tree, root, entity_ids):
        def resolve(missing):
            refs = tree.find_many(self.project, root, "entities", missing)
            records = tree.record_values(key for key in refs.values() if key)
            return {key: records[ref]["id"] for key, ref in refs.items() if ref}

        return self._select(tree.session, root, entity_ids, resolve)

    @staticmethod
    def _manifest_key(release):
        return f"manifest:{release.id}:{release.manifest_sha256}"

    def manifest_selections(self, s, release, entity_ids, fallback):
        return self._select(s, self._manifest_key(release), entity_ids, lambda _: fallback())

    @staticmethod
    def fingerprint(key):
        return sha(canonical(key))

    def validated(self, s, keys):
        keys = {self.fingerprint(key): key for key in keys}
        missing = keys.keys() - self.members
        if missing:
            self.members.update(s.scalars(text("""
                SELECT fingerprint FROM graph_read_section_map
                WHERE project=:project AND fingerprint IN (SELECT value FROM json_each(:ids))
            """), {"project": self.project, "ids": canonical(sorted(missing))}))
        return [keys[sig] for sig in keys.keys() & self.members]

    def remember(self, key):
        sig = self.fingerprint(key)
        self.members.add(sig)
        self.new_members.add(sig)

    @property
    def dirty(self):
        return bool(self.new_selections or self.new_members or self.new_outlines or self.new_evidence)

    def persist(self, s):
        if not self.dirty or s.scalar(text(_TOKEN)) != self.token:
            return
        if self.new_selections:
            s.execute(text("""INSERT OR IGNORE INTO graph_read_selection
                (project, root, entity, revision) VALUES (:project, :root, :entity, :revision)"""),
                [{"project": self.project, "root": root, "entity": entity, "revision": revision}
                 for (root, entity), revision in self.new_selections.items()])
        if self.new_members:
            s.execute(text("""INSERT OR IGNORE INTO graph_read_section_map
                (project, fingerprint) VALUES (:project, :fingerprint)"""),
                [{"project": self.project, "fingerprint": sig} for sig in sorted(self.new_members)])

        if self.new_evidence:
            s.execute(text("""INSERT OR IGNORE INTO graph_read_evidence
                (project, document, section) VALUES (:project, :document, :section)"""),
                [{"project": self.project, "document": doc, "section": sec} for doc, sec in self.new_evidence])
        if self.new_outlines:
            from .graph_progress_outline import upsert

            upsert(s, self.new_outlines.values())

    def publish(self, service):
        if not self.dirty:
            return
        try:
            with service.Session.begin() as s:
                # An IMMEDIATE transaction serializes the freshness check with
                # invalidation triggers from other workers.
                s.connection().exec_driver_sql("BEGIN IMMEDIATE")
                self.persist(s)
        except OperationalError as error:
            if getattr(error.orig, "sqlite_errorcode", 0) & 0xff not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                LOG.warning("Could not populate graph read facts", exc_info=True)


def selections_for(tree, project, root, entity_ids):
    if facts := active(tree.session, project):
        return facts.select(tree, root, entity_ids)
    refs = tree.find_many(project, root, "entities", entity_ids)
    records = tree.record_values(key for key in refs.values() if key)
    return {entity: records[key]["id"] for entity, key in refs.items() if key}


def prime_inputs(service, s, release, proposals):
    """Index exact evidence from a graph save in its existing transaction."""
    root = getattr(release, "state_root_hash", None) or getattr(release, "root_hash", None)
    if s.bind.dialect.name != "sqlite" or not root:
        return
    from .documents import DocumentService
    from .models import Entity
    from .reading import ReadingService
    from .versioning.state_tree import StateTree

    project = release.project_id
    facts = GraphReadFacts(s, project)
    refs = {revision for proposal in proposals
            for ref in (*proposal.graph.evidence, *proposal.inputs)
            for revision in (str(ref.document_revision_id), str(ref.section_revision_id))}
    if not refs:
        return
    revisions = ReadingService(service).revision_rows(s, refs, metadata_only=True)
    rows = [row for row in revisions if row.project_id == project]
    selected = facts.select(StateTree(service.objects, s), root, [row.entity_id for row in rows])
    documents = [(s.get(Entity, row.entity_id), row) for row in rows if selected.get(row.entity_id) == row.id]
    previous = s.info.get(_STATE)
    s.info[_STATE] = facts
    try:
        DocumentService.prefetch_section_members(s, documents)
        facts.persist(s)
    finally:
        if previous is None:
            s.info.pop(_STATE, None)
        else:
            s.info[_STATE] = previous
