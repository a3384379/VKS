"""Package a verified project state as a self-contained offline library."""

from types import SimpleNamespace

from sqlalchemy import select

from ..business_graph_generation import read_graph_object
from ..document_references import RESOLVER_VERSION
from ..models import Evidence, Release, relation_payload
from ..reading import FrozenIndex
from ..readonly_export import MAX_FILE_BYTES, capabilities, html_library, projection
from ..service import DomainError, sha
from .models import FrozenVersionView, ProjectCommit
from .state_tree import encode


def _compile(s, tree, pid, root, choices, scope, service, *, include_graphs=True, actor=None):
    def records(collection):
        return [(stable_id, tree.record(key)) for stable_id, key in tree.items(pid, root, collection)]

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
    return compiled, graphs_at_root(service, s, tree, pid, root) if include_graphs else {}


def graphs_at_root(service, s, tree, pid, root):
    graphs = {}
    for _, record in tree.records(pid, root, "graphs"):
        origin = s.get(Release, record["release_id"])
        if origin is None or origin.project_id != pid:
            raise DomainError("VKS_OBJECT_CORRUPT", "图谱来源与固定版本范围不一致", 409)
        graphs[(origin.id, record["graph_key"])] = read_graph_object(
            service.objects, s, origin, record["graph_key"], record["revision_id"], record["payload_hash"],
        )
    return graphs


def commit_projection(service, s, actor, pid, scope, *, include_graphs=True):
    from .state_tree import StateTree

    tree = StateTree(service.objects, s)
    root = scope["root_hash"]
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


def dependency_scope(service, s, pid, root, relation_ids):
    from .state_tree import StateTree

    tree = StateTree(service.objects, s)
    rows = {}
    for rid in relation_ids:
        ref = tree.find(pid, root, "relations", rid)
        if ref is None:
            raise DomainError("VKS_OBJECT_CORRUPT", "关联记录缺少固定版本出处", 409)
        rows[rid] = tree.record(ref)
    return SimpleNamespace(project_id=pid, state_tree=tree, state_root_hash=root, frozen_relations=rows)


def export_evidence(s, release, eid):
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
