"""Package a verified project state as a self-contained offline library."""

from collections import OrderedDict
from collections.abc import Mapping
from functools import cached_property
from threading import RLock
from types import SimpleNamespace

from sqlalchemy import select

from ..document_references import RESOLVER_VERSION
from ..models import Evidence, relation_payload
from ..reading import FrozenIndex
from ..readonly_export import MAX_FILE_BYTES, capabilities, html_library, projection
from ..service import DomainError, sha
from .models import FrozenVersionView, ProjectCommit
from .state_tree import encode


def _compile(s, tree, pid, root, choices, scope, service, *, include_graphs=True, actor=None):
    def records(collection):
        return list(tree.records(pid, root, collection))

    state = dict(records("workspace"))
    source = state["settings"]
    commit = s.get(ProjectCommit, scope["commit_id"])
    identity = scope.get("release_id") or scope["commit_id"]
    references = [row["payload"] for _rid, row in records("references")]
    reference_scope = {
        "version": 1,
        "scope": {"project_id": pid, "release_id": identity},
        "generation": sha(encode(references)),
        "index_state": "ready",
        "generated_at": commit.created_at,
        "resolver_version": RESOLVER_VERSION,
        "references": [item["reference"] for item in references],
        "warnings": [],
    }
    embeds = dict(records("embeds"))
    views = []
    for _vid, record in records("shared_views"):
        if not record.get("archived"):
            views.append(
                {
                    "id": record["id"],
                    "name": record["name"],
                    "visibility": "project",
                    "owner_id": record["owner_id"],
                    "row_version": 1,
                    "definition": record["definition_json"],
                    "created_at": record["created_at"],
                }
            )
    if actor is not None:
        views = [
            row.definition
            for row in s.scalars(select(FrozenVersionView).where(FrozenVersionView.release_id == identity))
            if row.definition["visibility"] == "project" or row.definition["owner_id"] == actor.id
        ] if scope.get("release_id") else []
    relation_rows = dict(records("relations"))
    manifest = {
        "schema_version": "vks5.offline-projection.v1",
        "project_id": pid,
        "analysis_set_id": commit.analysis_set_id,
        "selection_version": commit.sequence,
        "state_root_hash": root,
        "sources": source["sources"],
        "selections": [
            {"entity_id": stable_id, "entity_revision_id": rid} for stable_id, rid in sorted(choices.items())
        ],
        "relations": [relation_payload(dict(row, row_version=1)) for row in relation_rows.values()],
        "reference_snapshot": reference_scope,
        "reference_snapshot_details": {item["reference"]["id"]: item["detail"] for item in references},
        "knowledge_property_schema": dict(records("properties")).get("definitions"),
        "knowledge_saved_views": views,
        "runtime_alignment": source["runtime_alignment"],
        "ruleset_version": source["ruleset_version"],
    }
    if embeds:
        from ..document_embeds import EMBED_VERSION

        manifest["embed_snapshot"] = {"version": EMBED_VERSION, "release_id": identity, "documents": embeds}
    if "presentation" in state:
        from ..document_presentation import KEY

        manifest[KEY] = state["presentation"]["settings"]
    compiled = SimpleNamespace(
        id=identity,
        project_id=pid,
        analysis_set_id=commit.analysis_set_id,
        published_by=commit.actor_id,
        manifest_json=manifest,
        manifest_sha256=sha(encode(manifest)),
        storage_format="legacy_manifest",
        release_no=scope.get("release_no") or f"记录 #{commit.sequence}",
        created_at=scope.get("created_at") or commit.created_at,
        state_tree=tree,
        state_root_hash=root,
        frozen_relations=relation_rows,
    )
    s.info.setdefault("vks_export_snapshot_indexes", {})[identity] = FrozenIndex.build(manifest)
    graphs = graphs_at_root(service, s, tree, pid, root) if include_graphs else {}
    if include_graphs:
        graphs.named_snapshot = bool(scope.get("release_id"))
    return compiled, graphs


class FrozenGraphs(dict):
    """Keep selection metadata separate from immutable, potentially shared archives."""

    def __init__(self):
        super().__init__()
        self.selections = {}
        self.named_snapshot = True


def graphs_at_root(service, s, tree, pid, root):
    from .graphs import graph_revision

    graphs = FrozenGraphs()
    for _, record in tree.records(pid, root, "graphs"):
        key = record["release_id"], record["graph_key"]
        graphs[key] = graph_revision(service, s, pid, record)
        graphs.selections[key] = record
    return graphs


def commit_projection(service, s, actor, pid, scope, *, include_graphs=True, graph_coverage_only=False):
    from .state_tree import StateTree

    tree = StateTree(service.objects, s)
    root = scope["root_hash"]
    if graph_coverage_only:
        commit = s.get(ProjectCommit, scope["commit_id"])
        compiled = _graph_commit_projection(
            service, tree, commit, scope.get("release_id") or commit.id, scope["name"], scope["created_at"],
        )
        return compiled, compiled.selections, graphs_at_root(service, s, tree, pid, root) if include_graphs else {}
    choices = {eid: row["id"] for eid, row in tree.records(pid, root, "entities")}
    compiled, graphs = _compile(
        s, tree, pid, root, choices, scope, service, include_graphs=include_graphs, actor=actor,
    )
    return compiled, choices, graphs


def release_projection(service, s, actor, pid, release, *, include_graphs=True, saved_views=False):
    """Compile a pinned compatibility view inside the caller's transaction."""
    from .service import VersionService, _release_dto

    versions = VersionService(service)
    versions.authorize_read_scope(s, actor, pid, release.id)
    release = versions._named(s, pid, release.id)
    commit = versions._commit(s, pid, release.commit_id)
    return commit_projection(
        service, s, actor if saved_views else None, pid, {**_release_dto(release), "root_hash": commit.root_hash},
        include_graphs=include_graphs,
    )


def snapshot_fact(service, tree, pid, root, name, read, *, cacheable=None):
    """Reuse verified state-root facts within a bounded process-local cache."""
    if not tree.session.info.get("vks_read_only"):
        return read()
    lock = service.__dict__.setdefault("_snapshot_fact_lock", RLock())
    key = (pid, root, name)
    with lock:
        cache = service.__dict__.setdefault("_snapshot_facts", OrderedDict())
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
    # Do not serialize unrelated snapshots while loading from the object store.
    value = read()
    if cacheable is not None and not cacheable(value):
        return value
    with lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > 8:
            cache.popitem(last=False)
    return value


def selected_entities(service, tree, pid, root):
    # A review may project many receipts against one immutable root during a
    # write transaction. Never promote those reads into the process cache.
    local = tree.session.info.get("vks_review_selection_facts")
    if local is not None and (pid, root) in local:
        return local[pid, root]
    result = snapshot_fact(service, tree, pid, root, "entities", lambda: {
        eid: (row["id"], row["entity_type"], row["name"], row["payload_hash"])
        for eid, row in tree.records(pid, root, "entities")
    })
    if local is not None and len(local) < 16:
        local[pid, root] = result
    return result


class _OriginSelections(Mapping):
    """Look up individual ancestors without expanding an entire historical project.

    Whole-document checks may enumerate the selection. They must see the full
    immutable mapping, including siblings which were never looked up by key.
    """

    def __init__(self, release):
        self.release = release
        self.state_root_hash = release.state_root_hash
        self._members = {}

    def prefetch(self, keys):
        missing = set(keys) - self._members.keys()
        if missing and "selections" not in vars(self.release):
            selected = self.release.selections_for(self.release.state_tree, missing)
            self._members.update((key, selected.get(key)) for key in missing)

    def for_revisions(self, ids):
        from ..business_graphs import _document_entities

        pairs = list(_document_entities(self.release.state_tree.session, self.release.project_id, ids))
        self.prefetch(eid for _, eid in pairs)
        return [(eid, rid) for rid, eid in pairs if self.get(eid) == rid]

    def __getitem__(self, key):
        if "selections" in vars(self.release):
            return self.release.selections[key]
        if key not in self._members:
            self.prefetch([key])
        if self._members[key] is None:
            raise KeyError(key)
        return self._members[key]

    def __iter__(self):
        return iter(self.release.selections)

    def __len__(self):
        return len(self.release.selections)


class _GraphRelease(SimpleNamespace):
    def _snapshot_fact(self, name, read):
        return snapshot_fact(self.service, self.state_tree, self.project_id, self.state_root_hash, name, read)

    def _records(self, name):
        return self.state_tree.records(self.project_id, self.state_root_hash, name)

    @cached_property
    def selections(self):
        return {eid: row[0] for eid, row in selected_entities(
            self.service, self.state_tree, self.project_id, self.state_root_hash,
        ).items()}

    def selections_for(self, tree, entity_ids):
        from ..graph_read_facts import selections_for

        return selections_for(tree, self.project_id, self.state_root_hash, entity_ids)

    @cached_property
    def origin_selections(self):
        return _OriginSelections(self)

    @cached_property
    def binding_edges(self):
        return self._snapshot_fact("bindings", lambda: tuple(
            relation_payload(dict(row, row_version=1)) for _, row in self._records("relations")
            if row["relation_type"] in {"has_business_point", "supported_by_section"}
        ))

    @cached_property
    def presentation_settings(self):
        from ..document_presentation import presentation_at_root

        return presentation_at_root(self.state_tree, self.project_id, self.state_root_hash)

    @cached_property
    def frozen_relations(self):
        return self._snapshot_fact("relations", lambda: dict(self._records("relations")))

    @cached_property
    def manifest_json(self):
        return {
            "project_id": self.project_id,
            "analysis_set_id": self.analysis_set_id,
            "selection_version": self.sequence,
            "selections": [{"entity_id": eid, "entity_revision_id": rid} for eid, rid in self.selections.items()],
            "relations": [relation_payload(dict(row, row_version=1)) for row in self.frozen_relations.values()],
        }

    @cached_property
    def index(self):
        return self._snapshot_fact("index", lambda: FrozenIndex.build(self.manifest_json))


def graph_release_projection(service, s, actor, pid, release):
    """Read the selected entities and bindings needed for a saved business graph."""
    from .service import VersionService
    from .state_tree import StateTree

    cached = s.info.setdefault("vks_graph_release_projections", {})
    versions = VersionService(service)
    versions.authorize_read_scope(s, actor, pid, release.id)
    release = versions._named(s, pid, release.id)
    if release.id in cached:
        return cached[release.id]
    commit = versions._commit(s, pid, release.commit_id)
    compiled = _graph_commit_projection(
        service, StateTree.for_read(service.objects, s), commit, release.id, release.release_no, release.created_at,
    )
    cached[release.id] = compiled
    return compiled


def _graph_commit_projection(service, tree, commit, identity, label, created_at):
    return _GraphRelease(
        service=service, sequence=commit.sequence,
        id=identity, project_id=commit.project_id, analysis_set_id=commit.analysis_set_id,
        published_by=commit.actor_id, manifest_sha256=commit.root_hash,
        storage_format="legacy_manifest", release_no=label, created_at=created_at,
        state_tree=tree, state_root_hash=commit.root_hash, graph_read=True,
    )


def dependency_scope(service, s, pid, root, relation_ids, evidence_ids):
    from .state_tree import StateTree

    tree = StateTree(service.objects, s)
    relations = tree.find_many(pid, root, "relations", relation_ids)
    if None in relations.values():
        raise DomainError("VKS_OBJECT_CORRUPT", "关联记录缺少固定版本出处", 409)
    evidence = tree.find_many(pid, root, "evidence", evidence_ids)
    values = tree.record_values(ref for ref in (*relations.values(), *evidence.values()) if ref)
    return SimpleNamespace(
        frozen_relations={rid: values[ref] for rid, ref in relations.items()},
        frozen_evidence={eid: SimpleNamespace(**values[ref]) for eid, ref in evidence.items() if ref},
    )


def export_evidence(s, release, eid):
    if (rows := getattr(release, "frozen_evidence", None)) is not None:
        return rows.get(eid)
    tree = getattr(release, "state_tree", None)
    if tree is None:
        return s.get(Evidence, eid)
    ref = tree.find(release.project_id, release.state_root_hash, "evidence", eid)
    return SimpleNamespace(**tree.record(ref)) if ref else None


def export_relation(release, relation):
    rows = getattr(release, "frozen_relations", None)
    return SimpleNamespace(**rows[relation["id"]]) if rows is not None else relation


def export_readonly(reader, actor, pid, commit_id, release_id, *, include_source=False):
    service = reader.service
    with reader.scope(actor, pid, commit_id, release_id) as (s, tree, root, choices, scope):
        caps = capabilities(
            service,
            s,
            actor,
            SimpleNamespace(
                project_id=pid,
                input_json={"include_source": include_source},
            ),
        )
        if root is None:
            payload, _, _ = projection(service, s, actor, pid, release_id, caps)
        else:
            compiled, graphs = _compile(s, tree, pid, root, choices, scope, service, actor=actor)
            payload, _, _ = projection(
                service,
                s,
                actor,
                pid,
                compiled.id,
                caps,
                explanation_cutoff=compiled.created_at,
                snapshot_override=(compiled, choices),
                frozen_graphs=graphs,
            )
            payload["schema_version"] = 2
            payload["snapshot"].update(storage_format="state_root", root_hash=root, commit_id=scope["commit_id"])
            payload["capabilities"] = {**payload.get("capabilities", {}), "state_root": True}
        html = html_library(payload)
        if len(html) > MAX_FILE_BYTES:
            raise DomainError("VKS_BUDGET_EXCEEDED", "成品库超过容量限制", 422)
        return html
