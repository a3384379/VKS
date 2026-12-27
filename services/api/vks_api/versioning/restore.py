"""Restore project or object content by appending an ordinary workspace commit."""

from __future__ import annotations

import hashlib
from collections import Counter
from contextlib import contextmanager, nullcontext
from time import monotonic

from sqlalchemy import select

from ..document_presentation import DocumentPresentation
from ..document_references import refresh_index
from ..documents import DocumentService
from ..knowledge import AnalysisSource
from ..materials import ROOT, MaterialService, MaterialTrash, StudioWorkspace, roots
from ..models import (
    Analysis,
    Artifact,
    DocumentReferenceIndex,
    Entity,
    Evidence,
    KnowledgePropertySchema,
    KnowledgeSavedView,
    PrototypeSettings,
    Relation,
    Revision,
    Selection,
    now,
    uid,
)
from ..object_store import ObjectCatalog
from ..reading import ReadingService, chunks
from ..relationships import RelationshipFeedback
from ..service import DomainError, future
from .commits import commit_dto, locked_head, publish, working_analysis
from .domains import same_property_definitions
from .material_history import base_members, package_changes, package_snapshot
from .models import GraphSelection, RestorePlan, RetentionRoot
from .projection import WorkspaceProjection, artifact_dependencies, revision_artifacts
from .state_tree import Change, StateTree, encode
from .storage import protected_read, reachable, write_fence

BACKGROUND_RECORDS = 2000
BACKGROUND_DEPENDENCY_BYTES = 128 * 1024 * 1024


def _conflict(message, details=None):
    return DomainError("VKS_DEPENDENCY_CONFLICT", message, 409, details)


def _entities(tree, project_id, root):
    return dict(tree.records(project_id, root, "entities"))


def _members(service, session, rows, identity, kind):
    if identity not in rows:
        return set()
    record = rows[identity]
    revision, entity = session.get(Revision, record["id"]), session.get(Entity, identity)
    if not revision or not entity or revision.entity_id != identity:
        raise _conflict("版本的对象身份或修订缺失")
    if kind == "document" and record["entity_type"] == "document":
        sections = DocumentService(service)._sections(session, entity, revision)
        members = {section.entity_id: section.id for section in sections}
    elif kind == "prototype" and record["metadata_json"].get(ROOT, {}).get("kind") == "prototype":
        selected = {eid: session.get(Revision, value["id"]) for eid, value in rows.items()}
        members = {eid: row.id for eid, row in MaterialService(service)._members(session, revision, selected).items()}
    else:
        raise _conflict("请选择对应类型的整份资料")
    if any(eid not in rows or rows[eid]["id"] != rid for eid, rid in members.items()):
        raise _conflict("历史对象的成员闭包不完整")
    return {identity, *members}


def _document_records(service, s, tree, project_id, root, identity):
    key = tree.find(project_id, root, "entities", identity)
    if key is None:
        return {}
    record = tree.record(key)
    entity, revision = s.get(Entity, identity), s.get(Revision, record["id"])
    if record["entity_type"] != "document":
        raise _conflict("请选择对应类型的整份资料")
    if not entity or not revision or revision.entity_id != identity:
        raise _conflict("版本的对象身份或修订缺失")
    chapters = DocumentService(service)._sections(s, entity, revision)
    return {
        identity: record,
        **{
            item: tree.record(ref)
            for item, ref in tree.find_many(
                project_id, root, "entities", (section.entity_id for section in chapters)
            ).items()
            if ref is not None
        },
    }


def _check_document_restore(s, tree, project_id, source_root, target, old, wanted):
    prior = old.get(target, {}).get("metadata_json", {})
    incoming = wanted.get(target, {}).get("metadata_json", {})
    active_locks = set(prior.get("locked_section_ids", []))
    incoming_locks = set(incoming.get("locked_section_ids", []))
    altered = active_locks ^ incoming_locks
    altered.update(
        key
        for key in active_locks & incoming_locks
        if old.get(key, {}).get("payload_hash") != wanted.get(key, {}).get("payload_hash")
    )
    if altered:
        raise _conflict("恢复会更改工作区的人工锁定章节", {"locked_sections": len(altered)})

    properties = incoming.get("knowledge_properties", {})
    if not properties:
        return
    from ..knowledge_properties import freeze_property_schema, normalize_value

    current_fields = {field["property_id"]: field for field in freeze_property_schema(s, project_id)["properties"]}
    old_schema = tree.find(project_id, source_root, "properties", "definitions")
    old_fields = {field["property_id"]: field for field in tree.record(old_schema)["properties"]} if old_schema else {}
    layers = [
        properties.get("document", {}),
        properties.get("imported", {}).get("document", {}),
        *properties.get("sections", {}).values(),
    ]
    incompatible = set()
    for layer in layers:
        for key, entry in layer.items():
            field = current_fields.get(key)
            if field is None or key in old_fields and old_fields[key]["type"] != field["type"]:
                incompatible.add(key)
            elif entry.get("value") is not None and field != old_fields.get(key):
                try:
                    normalize_value(field, entry["value"], allow_retired=True)
                except DomainError:
                    incompatible.add(key)
    if incompatible:
        raise _conflict("历史文档的属性值与当前项目定义不兼容", {"properties": sorted(incompatible)})


def _reference_endpoints(record):
    return {
        rid
        for name in (
            "source_document_revision_id",
            "source_section_revision_id",
            "target_document_revision_id",
            "target_section_revision_id",
        )
        if (rid := record[name]) is not None
    }


def _current_endpoints(s, tree, pid, root, revision_ids, replaced_entities):
    entities = set()
    for group in chunks(revision_ids):
        entities.update(
            entity_id
            for entity_id in s.scalars(
                select(Revision.entity_id).where(Revision.project_id == pid, Revision.id.in_(group))
            )
            if entity_id not in replaced_entities
        )
    return {
        record["id"]
        for ref in tree.find_many(pid, root, "entities", entities).values()
        if ref is not None and (record := tree.record(ref))["id"] in revision_ids
    }


def _project_changes(tree, pid, current, target, purged=()):
    for change in tree.compare(pid, current, target):
        if change.collection == "material_trash":
            kind, identity = change.stable_id.split("/", 1)
            if kind.startswith("purged_") or (kind, identity) in purged:
                continue
        if (
            change.collection == "properties" and change.stable_id == "definitions"
            and change.before and change.after and same_property_definitions(
                change.collection, change.stable_id, tree.record(change.before), tree.record(change.after),
            )
        ):
            continue
        yield change


def _guard_private_view_identity(s, pid, actor, changes):
    shared = {row.stable_id for row in changes if row.collection == "shared_views" and row.after is not None}
    conflicts = sum(len(list(s.scalars(
        select(KnowledgeSavedView.id).where(
            KnowledgeSavedView.project_id == pid,
            KnowledgeSavedView.visibility == "private",
            KnowledgeSavedView.owner_id != actor.id,
            KnowledgeSavedView.id.in_(part),
        )
    ))) for part in chunks(shared))
    if conflicts:
        raise _conflict(
            "历史共享视图的标识已被其他成员的个人视图使用，请由该成员处理后再恢复。",
            {"private_view_conflicts": conflicts},
        )


def _document_package_changes(service, s, tree, pid, current, source, target_id):
    old = package_snapshot(s, tree, pid, target_id, current.root_hash)
    wanted = package_snapshot(s, tree, pid, target_id, source.root_hash)
    if not old.refs or not wanted.refs:
        raise _conflict("局部恢复要求资料包在所选版本和工作区中均处于启用状态。请先找回或启用该资料包。")
    selected = list(package_changes(old, wanted))
    if not selected:
        return [], []
    changed = {change.stable_id for change in selected}
    # A stable member that belongs to another active package is out of scope,
    # even when the historical package used to own it.
    already_selected = tree.find_many(pid, current.root_hash, "entities", wanted.refs.keys() - old.refs.keys())
    if any(already_selected.values()):
        raise _conflict("部分历史成员已移至其他资料或工作区范围，请先解决归属冲突。")
    analysis = working_analysis(s, pid)
    for package in roots(s, pid, analysis.id):
        if package.entity_id == target_id:
            continue
        members = base_members(s, pid, package.metadata_json[ROOT].get("members", ()))
        if any(identity in changed for identity, _ in members.values()):
            raise _conflict("此次恢复会修改其他资料包共享的成员，请先解决共享归属。")
    for stable_id in sorted(changed):
        record = old.records.get(stable_id) or wanted.records[stable_id]
        if record["entity_type"] == "document":
            _check_document_restore(s, tree, pid, source.root_hash, stable_id, old.records, wanted.records)

    old_ids, new_ids = old.revisions(), wanted.revisions()
    removed, added = old_ids - new_ids, new_ids - old_ids
    shared_evidence = set()
    evidence_needed = set()
    changes = tree.compare(pid, current.root_hash, source.root_hash)
    for collection in ("references", "relations"):
        left = dict(tree.items(pid, current.root_hash, collection))
        right = dict(tree.items(pid, source.root_hash, collection))
        for identity in sorted(left.keys() | right.keys()):
            before, after = left.get(identity), right.get(identity)
            previous = tree.record(before) if before else None
            incoming = tree.record(after) if after and before != after else previous
            if collection == "relations":
                endpoints = lambda record: {record["from_revision_id"], record["to_revision_id"]}
                if previous and not endpoints(previous) <= old_ids:
                    shared_evidence.update(previous["evidence_ids"])
            else:
                endpoints = _reference_endpoints
            left_end = endpoints(previous) if previous else set()
            right_end = endpoints(incoming) if incoming else set()
            left_inside = bool(previous and left_end and left_end <= old_ids)
            right_inside = bool(incoming and right_end and right_end <= new_ids)
            if (left_end & removed and not left_inside) or (right_end & added and not right_inside):
                raise _conflict("此次恢复涉及包外引用或关联。请先处理关联，再重新预览。")
            if before == after or not (left_inside or right_inside):
                continue
            if (previous and not left_inside) or (incoming and not right_inside):
                raise _conflict("同一引用或关联在两个版本中的归属不同。请先处理关联。")
            selected.append(Change(collection, identity, before, after))
            if collection == "relations" and incoming:
                evidence_needed.update(incoming["evidence_ids"])

    for change in changes:
        if change.collection == "evidence" and change.stable_id in evidence_needed:
            if change.after is None or change.stable_id in shared_evidence:
                raise _conflict("所需的证据缺失或与其他资料共享。请先处理证据依赖。")
            selected.append(change)
    return selected, []


def _guard_package_projection(updates, intended, tree, pid, root, old, wanted):
    allowed = {}
    for change in intended:
        allowed.setdefault(change.collection, set()).add(change.stable_id)
    allowed["embeds"] = allowed.get("entities", set())
    allowed_artifacts = set()
    for snapshot in (old, wanted):
        for record in snapshot.records.values():
            allowed_artifacts.update(revision_artifacts(record["artifact_id"], record["metadata_json"]))
    pending = [identity for identity in allowed_artifacts if identity]
    while pending:
        art = tree.session.get(Artifact, pending.pop())
        if art:
            descendants = {identity for identity in artifact_dependencies(art) if identity}
            pending.extend(descendants - allowed_artifacts)
            allowed_artifacts.update(descendants)
    allowed["artifacts"] = allowed_artifacts
    unexpected = {
        collection: len(rows.keys() - allowed.get(collection, set()))
        for collection, rows in updates.items() if rows.keys() - allowed.get(collection, set())
    }
    if unexpected:
        raise _conflict("当前投影包含包外变更，已停止恢复。请先核对工作区状态。", {"collections": unexpected})
    # An unchanged selection has no row in the projection's delta.
    for change in intended:
        if (
            change.collection == "entities"
            and updates.get("entities", {}).get(change.stable_id) != change.after
            and tree.find(pid, root, "entities", change.stable_id) != change.after
        ):
            raise _conflict("恢复后的资料成员无法与目标版本准确对应。")


def _guard_purged_packages(s, tree, pid, source, scope, changes, purged):
    packages = [identity for (kind, identity) in purged if kind == "package"]
    active = tree.find_many(pid, source.root_hash, "entities", packages)
    active = {identity: key for identity, key in active.items() if key}
    if not active:
        return
    if scope != "project":
        restored = {change.stable_id for change in changes if change.collection == "entities" and change.after}
        if not restored.intersection(active):
            members = {
                rid for key in active.values()
                for rid in tree.record(key)["metadata_json"].get(ROOT, {}).get("members", [])
            }
            if not any(
                restored.intersection(s.scalars(select(Revision.entity_id).where(Revision.id.in_(batch))))
                for batch in chunks(members)
            ):
                return
    raise _conflict("此版本包含已永久清理的资料包，无法恢复所选范围。")


def _validate_graph_restore_proofs(record, graph, evidence):
    """Do not import orphaned proof mappings from older graph snapshots."""
    from ..business_graphs import graph_gap_key
    from ..graph_proofs import proof_map, visible_proof

    gaps = {graph_gap_key(graph.graph_key, gap) for gap in graph.gaps}
    identities = record.get("gap_ids")
    if identities is not None and (identities.keys() != gaps or len(set(identities.values())) != len(gaps)):
        raise _conflict("历史问题标识与图谱不一致")
    single = record.get("auto_resolved_gaps") or {}
    joint = record.get("gap_proof_sets") or {}
    for key, judgment in record.get("gap_judgments", {}).items():
        if key not in gaps or not visible_proof(judgment["inputs"], evidence):
            raise _conflict("历史核实所用的原文与当前资料不一致，请先核对补充资料")
    if single.keys() & joint.keys() or any(
        key not in gaps or not visible_proof(proof, evidence)
        for key, proof in proof_map(record).items()
    ):
        raise _conflict("历史图谱的核实依据不完整或与问题不匹配，请核对原版本后再恢复")


def _graph_changes(service, s, actor, tree, pid, current, source, target):
    from ..business_graphs import BusinessGraphService, review_evidence
    from .graphs import graph_origin, graph_revision, graph_workspace

    if not graph_workspace(tree, pid, current.root_hash):
        raise _conflict("请先将当前图谱接入版本管理")
    before = tree.find(pid, current.root_hash, "graphs", target)
    after = tree.find(pid, source.root_hash, "graphs", target)
    if after is None:
        raise DomainError("VKS_NOT_FOUND", "该版本没有此图谱的固定修订", 404)
    if before == after:
        return []
    record = tree.record(after)
    stored = graph_revision(service, s, pid, record)
    graphs = BusinessGraphService(service)
    _, release, source_choices = graph_origin(graphs, s, actor, pid, record["release_id"])
    from ..graph_gap_materials import composed

    graph = composed(stored.graph, record)
    active = {key: row["id"] for key, row in tree.records(pid, current.root_hash, "entities")}
    evidence = graphs._evidence(s, actor, pid, active, graph.evidence)
    original_menu = graphs._menu_page(s, actor, pid, source_choices, graph.menu)
    pages = graphs.previews._html_pages(s, actor, pid, active, package_key=str(graph.menu.package_key))
    menus = [page for page in pages if original_menu and graphs._same_menu_slot(page, original_menu)]
    if len(evidence) != len(graph.evidence) or len(menus) != 1:
        raise _conflict("图谱的原型或证据与当前资料版本不同，请核对依赖后再恢复", {
            "missing_evidence": len(graph.evidence) - len(evidence),
            "prototype_matches": len(menus),
            "source_release_id": release.id,
        })
    _validate_graph_restore_proofs(record, graph, review_evidence(graphs, s, actor, pid, active, record, evidence))
    return [Change("graphs", target, before, after)]


def _closure(service, s, tree, pid, current, source, kind, target_id, purged):
    if kind == "document_package":
        return _document_package_changes(service, s, tree, pid, current, source, target_id)
    if kind == "project":
        return list(_project_changes(tree, pid, current.root_hash, source.root_hash, purged)), []
    if kind == "document":
        old = _document_records(service, s, tree, pid, current.root_hash, target_id)
        wanted = _document_records(service, s, tree, pid, source.root_hash, target_id)
    else:
        old = _entities(tree, pid, current.root_hash)
        wanted = _entities(tree, pid, source.root_hash)
    identities = _members(service, s, old, target_id, kind) | _members(service, s, wanted, target_id, kind)
    if not identities:
        raise DomainError("VKS_NOT_FOUND", "指定版本没有这个可恢复对象", 404)
    if kind == "document" and any(old.get(key) != wanted.get(key) for key in identities):
        _check_document_restore(s, tree, pid, source.root_hash, target_id, old, wanted)
    old_revisions = {old[key]["id"] for key in identities if key in old}
    target_revisions = {wanted[key]["id"] for key in identities if key in wanted}
    available = target_revisions | {value["id"] for key, value in old.items() if key not in identities}
    revalidate = []
    if kind == "document" and (replaced := old_revisions - target_revisions):
        for identity, record in tree.records(pid, current.root_hash, "references"):
            if record["source_document_revision_id"] not in old_revisions and replaced & {
                record["target_document_revision_id"],
                record["target_section_revision_id"],
            }:
                revalidate.append(identity)
    selected = []
    required_evidence = set()
    evidence_changes = {}
    endpoints_needed = []
    for change in tree.compare(pid, current.root_hash, source.root_hash):
        if change.collection == "entities" and change.stable_id in identities:
            selected.append(change)
        elif change.collection == "evidence" and change.after is not None:
            evidence_changes[change.stable_id] = change
        elif change.collection in {"relations", "references"}:
            left = tree.record(change.before) if change.before else None
            right = tree.record(change.after) if change.after else None
            if kind == "document":
                if change.collection == "references" and not (
                    (left and left["source_document_revision_id"] in old_revisions)
                    or (right and right["source_document_revision_id"] in target_revisions)
                ):
                    continue
                # Derived relation rows follow the rebuilt index. Direct user
                # relations preserve the existing exact historical restore rules.
                if change.collection == "relations" and all(
                    record is None
                    or (
                        record["relation_type"] == "references"
                        and record["metadata_json"].get("origin") == "document_reference"
                    )
                    for record in (left, right)
                ):
                    continue
            endpoints = (
                _reference_endpoints
                if change.collection == "references"
                else (lambda record: {record["from_revision_id"], record["to_revision_id"]})
            )
            if not ((left and endpoints(left) & old_revisions) or (right and endpoints(right) & target_revisions)):
                continue
            if right:
                endpoints_needed.append((change.stable_id, endpoints(right)))
                if change.collection == "relations":
                    required_evidence.update(right["evidence_ids"])
            selected.append(change)
    if kind == "document":
        needed = {revision for _, endpoints in endpoints_needed for revision in endpoints} - available
        available.update(_current_endpoints(s, tree, pid, current.root_hash, needed, identities))
    conflicts = {identity for identity, endpoints in endpoints_needed if endpoints - available}
    if conflicts:
        raise _conflict("资料依赖不同版本中的对象，请恢复整个项目或先处理依赖", {"references": len(conflicts)})
    selected.extend(evidence_changes[key] for key in sorted(required_evidence & evidence_changes.keys()))
    return selected, sorted(revalidate)


def _projection_rows(s, model, where, identify, updates, extra=None, *, versioned=False, lookup=None):
    if not updates:
        return
    statement = select(model).where(*where)
    queries = (statement.where(lookup.in_(part)) for part in chunks(updates)) if lookup is not None else (statement,)
    existing = {identify(row): row for query in queries for row in s.scalars(query)}
    for identity, value in updates.items():
        row = existing.get(identity)
        if value is None:
            if row:
                s.delete(row)
            continue
        values = {**value, **(extra or {})}
        if row is None:
            s.add(model(**values))
        else:
            for key, item in values.items():
                setattr(row, key, item)
            if versioned:
                row.row_version += 1


def _dependency_closure(s, changes, *, verify_store=None, check_active=None):
    required = reachable(s, {change.after for change in changes if change.after is not None})
    count, total = 0, 0
    next_check = monotonic()
    for group in chunks(required):
        # Use exact catalogue keys for each page of the closure. Loading the
        # available-state index first can scan the whole catalogue on SQLite.
        if verify_store is None:
            rows = s.execute(select(ObjectCatalog.state, ObjectCatalog.raw_size).where(ObjectCatalog.hash.in_(group)))
            for state, raw_size in rows:
                if state == "available":
                    count += 1
                    total += raw_size
            continue
        records = s.scalars(select(ObjectCatalog).where(ObjectCatalog.hash.in_(group)))
        for row in records:
            if row.state != "available":
                continue
            count += 1
            total += row.raw_size
            try:
                for _ in verify_store.iter_bytes(row.hash, row=row):
                    if check_active is not None and monotonic() >= next_check:
                        check_active()
                        next_check = monotonic() + 1
            except OSError as exc:
                raise DomainError("VKS_OBJECT_CORRUPT", "恢复所需的对象已损坏或不可读取", 409) from exc
    if count != len(required):
        raise DomainError("VKS_OBJECT_CORRUPT", "恢复所需的对象不完整", 409)
    return count, total


class RestoreService:
    def __init__(self, versions):
        self.versions = versions
        self.service = versions.service

    def _plan(self, s, actor, pid, source_id, scope, target, generation):
        source = self.versions._commit(s, pid, source_id)
        head = locked_head(s, pid, generation)
        write_fence(s)
        if head is None:
            raise DomainError("VKS_INVALID_SCOPE", "先建立当前工作区版本", 409)
        current = self.versions._commit(s, pid, head.head_commit_id)
        analysis = working_analysis(s, pid)
        if not analysis:
            raise _conflict("当前工作区投影不可编辑")
        source_analysis = analysis
        if source.analysis_set_id != analysis.id and scope == "project":
            source_analysis = s.get(Analysis, source.analysis_set_id, with_for_update=True)
            if not source_analysis or source_analysis.project_id != pid or source_analysis.state != "draft":
                raise _conflict("历史工作区投影不可编辑")
        tree = StateTree(self.service.objects, s)
        purged = {
            (kind.removeprefix("purged_"), target_id)
            for kind, target_id in s.execute(select(MaterialTrash.kind, MaterialTrash.target_id).where(
                MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("purged_package", "purged_version")),
            ))
        }
        if scope == "graph":
            changes, revalidate = _graph_changes(self.service, s, actor, tree, pid, current, source, target), []
        else:
            changes, revalidate = _closure(self.service, s, tree, pid, current, source, scope, target, purged)
        _guard_purged_packages(s, tree, pid, source, scope, changes, purged)
        _guard_private_view_identity(s, pid, actor, changes)
        fingerprint = hashlib.sha256(
            encode(
                [
                    pid,
                    actor.id,
                    source.id,
                    current.id,
                    scope,
                    target,
                    [[change.collection, change.stable_id, change.before, change.after] for change in changes],
                    revalidate,
                ]
            )
        ).hexdigest()
        return tree, analysis, source_analysis, head, source, changes, revalidate, purged, fingerprint

    def prepare(self, actor, pid, source_id, scope, target, generation):
        with self.service.db() as s:
            self.versions._authorize(s, actor, pid, "knowledge:edit")
            _, _, _, head, source, changes, revalidate, _, fingerprint = self._plan(
                s, actor, pid, source_id, scope, target, generation
            )
            dependencies, dependency_bytes = _dependency_closure(s, changes)
            members = None
            if scope == "document_package":
                members = Counter(
                    "added" if change.before is None else "removed" if change.after is None else "modified"
                    for change in changes if change.collection == "entities" and change.stable_id != target
                )
            plan = RestorePlan(
                id=uid(),
                project_id=pid,
                actor_id=actor.id,
                source_commit_id=source.id,
                generation=head.workspace_generation,
                scope_kind=scope,
                target_id=target,
                fingerprint=fingerprint,
                expires_at=future(15 * 60),
            )
            s.add(plan)
            s.add(
                RetentionRoot(kind="restore", owner_id=plan.id, root_hash=source.root_hash, expires_at=plan.expires_at)
            )
            return {
                "plan_id": plan.id,
                "source": source.id,
                "workspace_generation": head.workspace_generation,
                "scope_kind": scope,
                "target_id": target,
                "expires_at": plan.expires_at,
                "fingerprint": fingerprint,
                "changes": Counter(change.collection for change in changes),
                "affected_references": {"revalidate": len(revalidate)},
                **({"affected_members": members} if members is not None else {}),
                "estimated_new_content_bytes": 0,
                "dependency_objects": dependencies,
                "dependency_bytes": dependency_bytes,
                "no_op": not changes,
            }

    def _apply_changes(self, s, tree, analysis, changes, *, actor_id, copied_scope=False, rebuild_references=False):
        aid, pid = analysis.id, analysis.project_id
        groups = {}
        for change in changes:
            groups.setdefault(change.collection, {})[change.stable_id] = (
                tree.record(change.after) if change.after else None
            )
        for stable_id, record in groups.get("entities", {}).items():
            selected = s.get(Selection, (aid, stable_id))
            if record is None:
                if selected:
                    s.delete(selected)
                continue
            revision = s.get(Revision, record["id"])
            if not revision or revision.project_id != pid or revision.entity_id != stable_id:
                raise _conflict("恢复需要的修订或准确身份不可用")
            self.service.objects.read(record["payload_hash"], session=s)
            if selected:
                selected.entity_revision_id = revision.id
            else:
                s.add(Selection(analysis_set_id=aid, entity_id=stable_id, entity_revision_id=revision.id))

        relation_values = groups.get("relations", {})
        changed_relations = set(relation_values)
        evidence_values = groups.get("evidence", {})
        # Remove selected relationship keys before changing endpoint pairs.
        removals = {identity for identity, value in relation_values.items() if value is None}
        feedback = {}
        for part in chunks(removals):
            for item in s.scalars(select(RelationshipFeedback).where(
                RelationshipFeedback.project_id == pid, RelationshipFeedback.relation_id.in_(part),
            )):
                feedback.setdefault(item.relation_id, []).append(item)
        for identity in removals:
            row = s.get(Relation, identity)
            if row is not None and row.analysis_set_id == aid:
                for item in feedback.get(identity, ()):
                    if "relation_snapshot" not in item.details:
                        item.details = {**item.details, "relation_snapshot": self.service.relation_dto(row)}
                s.delete(row)
        if copied_scope:
            # Evidence and relationship row IDs belong to their original SQL
            # projection. Retain the facts and create new rows in this one.
            evidence_ids = {key: uid() for key, value in evidence_values.items() if value is not None}
            evidence_values = {new: {**evidence_values[old], "id": new} for old, new in evidence_ids.items()}
            copied = {}
            for value in relation_values.values():
                if value is None:
                    continue
                identity = uid()
                citations = []
                for key in value["evidence_ids"]:
                    if key in evidence_ids:
                        citations.append(evidence_ids[key])
                    elif (proof := s.get(Evidence, key)) and proof.analysis_set_id == aid:
                        citations.append(key)
                    else:
                        raise _conflict("恢复所需的跨投影证据不可用")
                copied[identity] = {**value, "id": identity, "evidence_ids": citations}
            relation_values = copied
            changed_relations.update(copied)
        s.flush()
        scope = {"analysis_set_id": aid}
        _projection_rows(
            s,
            Evidence,
            [Evidence.analysis_set_id == aid],
            lambda row: row.id,
            evidence_values,
            scope,
            lookup=Evidence.id,
        )
        _projection_rows(
            s,
            Relation,
            [Relation.analysis_set_id == aid],
            lambda row: row.id,
            relation_values,
            scope,
            versioned=True,
            lookup=Relation.id,
        )
        shared = groups.get("shared_views", {})
        for part in chunks(key for key, record in shared.items() if record is not None):
            private_views = s.scalars(select(KnowledgeSavedView).where(
                KnowledgeSavedView.project_id == pid,
                KnowledgeSavedView.visibility == "private",
                KnowledgeSavedView.id.in_(part),
            ).with_for_update()).all()
            for view in private_views:
                if view.owner_id != actor_id:
                    raise _conflict("恢复涉及其他成员的个人视图，请重新读取恢复计划。")
                # Restore the historical identity while keeping the personal
                # definition and ownership as an independent view.
                s.add(KnowledgeSavedView(
                    id=uid(), project_id=pid, owner_id=view.owner_id, visibility="private",
                    name=view.name, definition_json=view.definition_json, archived=view.archived,
                    created_at=view.created_at, updated_at=view.updated_at, row_version=view.row_version,
                ))
                view.visibility = "project"
        s.flush()
        _projection_rows(
            s,
            KnowledgeSavedView,
            [KnowledgeSavedView.project_id == pid, KnowledgeSavedView.visibility == "project"],
            lambda row: row.id,
            groups.get("shared_views"),
            versioned=True,
            lookup=KnowledgeSavedView.id,
        )
        _projection_rows(
            s,
            MaterialTrash,
            [MaterialTrash.project_id == pid],
            lambda row: f"{row.kind}/{row.target_id}",
            groups.get("material_trash"),
        )
        _projection_rows(
            s,
            DocumentReferenceIndex,
            [DocumentReferenceIndex.analysis_set_id == aid],
            lambda row: row.reference_id,
            groups.get("references"),
            scope,
            lookup=DocumentReferenceIndex.reference_id,
        )

        from .graphs import GRAPH_WORKSPACE

        workspace = groups.get("workspace", {})
        if GRAPH_WORKSPACE not in workspace:
            _projection_rows(
                s,
                GraphSelection,
                [GraphSelection.project_id == pid],
                lambda row: f"{row.release_id}/{row.graph_key}",
                {key: value for key, value in groups.get("graphs", {}).items() if "/" in key},
            )
        if settings := workspace.get("settings"):
            for key in ("sources", "ruleset_version", "runtime_alignment"):
                setattr(analysis, key, settings[key])
            s.query(AnalysisSource).filter(AnalysisSource.analysis_set_id == aid).delete()
            for row in settings["analysis_sources"]:
                s.add(AnalysisSource(analysis_set_id=aid, **row))
        for name, model, pk, identity_key in (
            ("prototype", PrototypeSettings, pid, "project_id"),
            ("presentation", DocumentPresentation, aid, "analysis_set_id"),
        ):
            if name in workspace:
                _projection_rows(
                    s,
                    model,
                    [getattr(model, identity_key) == pk],
                    lambda _row, key=name: key,
                    {name: workspace[name]},
                    {identity_key: pk},
                    versioned=name == "prototype",
                )
        if properties := groups.get("properties", {}).get("definitions"):
            from ..knowledge_properties import _schema, property_schema_version

            version = property_schema_version(s, pid) + 1
            schema = _schema(version, properties["properties"])
            s.add(
                KnowledgePropertySchema(
                    project_id=pid,
                    schema_version=version,
                    definitions_json=schema["properties"],
                    sha256=schema["sha256"],
                    created_by=analysis.created_by,
                )
            )
        analysis.selection_version += 1
        s.flush()
        if rebuild_references:
            refresh_index(self.service, s, analysis, force=True, infer_bindings=False)
            return changed_relations
        references = list(
            s.scalars(
                select(DocumentReferenceIndex.payload)
                .where(DocumentReferenceIndex.analysis_set_id == aid)
                .order_by(DocumentReferenceIndex.reference_id)
            )
        )
        refresh_index(
            self.service,
            s,
            analysis,
            force=True,
            sync_relations=False,
            prepared=(
                [row["reference"] for row in references],
                {row["reference"]["id"]: row["detail"] for row in references},
                [],
            ),
        )
        return changed_relations

    def _confirmed_plan(self, s, actor, pid, plan_id, fingerprint):
        plan = s.get(RestorePlan, plan_id)
        if not plan or plan.actor_id != actor.id or plan.project_id != pid:
            raise DomainError("VKS_NOT_FOUND", "未找到恢复计划", 404)
        if plan.expires_at < now() or plan.fingerprint != fingerprint:
            raise DomainError("VKS_RESTORE_PLAN_EXPIRED", "恢复计划已失效，请重新预览", 409)
        computed = self._plan(s, actor, pid, plan.source_commit_id, plan.scope_kind, plan.target_id, plan.generation)
        if computed[-1] != fingerprint:
            raise DomainError("VKS_RESTORE_PLAN_EXPIRED", "恢复范围已变化，请重新预览", 409)
        return plan, computed

    @contextmanager
    def verify_for_job(self, actor, pid, plan_id, fingerprint, check_active):
        # The lease prevents reclamation between verification and publication.
        # Stream attachments without holding the project or database writer lock.
        with protected_read(self.service, kind="version_restore"):
            with self.service.db() as s:
                self.versions._authorize(s, actor, pid, "knowledge:edit")
                _, (_, _, _, _, _, changes, _, _, _) = self._confirmed_plan(s, actor, pid, plan_id, fingerprint)
            with ReadingService(self.service).db() as s:
                _dependency_closure(s, changes, verify_store=self.service.objects, check_active=check_active)
            check_active()
            yield

    def apply(
        self, actor, pid, plan_id, fingerprint, key, *, allow_background=False, session=None, dependencies_verified=False
    ):
        with nullcontext(session) if session is not None else self.service.db() as s:
            self.versions._authorize(s, actor, pid, "knowledge:edit")
            locked_head(s, pid)
            write_fence(s)

            def execute():
                plan, computed = self._confirmed_plan(s, actor, pid, plan_id, fingerprint)
                tree, analysis, source_analysis, head, source, changes, revalidate, purged, _ = computed
                if plan.scope_kind in {"graph", "document_package"} and not changes:
                    return {**commit_dto(self.versions._commit(s, pid, head.head_commit_id)), "no_op": True}
                if allow_background and changes and self._large_restore(s, changes):
                    job = self.service._new_job(
                        s, actor, pid, "version_restore", {"plan_id": plan_id, "fingerprint": fingerprint}
                    )
                    return {"project_id": pid, "job_id": job.id, "job_state": job.state}
                changed_relations = set()
                cross_workspace = source_analysis.id != analysis.id
                # An evidence record can be shared by relations outside the
                # restored object. Those records need their derivations checked too.
                rebuild_references = plan.scope_kind == "document" and (
                    bool(revalidate) or any(change.collection == "references" for change in changes)
                )
                refresh_all_relations = (
                    cross_workspace or rebuild_references or any(change.collection == "evidence" for change in changes)
                )
                if changes:
                    if not dependencies_verified:
                        _dependency_closure(s, changes, verify_store=self.service.objects)
                    if cross_workspace:
                        # The old editable projection may contain later changes.
                        # Reconcile its actual rows with the explicitly chosen root.
                        projection = WorkspaceProjection(self.service, s, source_analysis, None)
                        actual = tree.update(pid, None, projection.changes())
                        changes = list(_project_changes(tree, pid, actual, source.root_hash, purged))
                        _guard_private_view_identity(s, pid, actor, changes)
                        workspace = s.get(StudioWorkspace, pid)
                        workspace.analysis_set_id = source_analysis.id
                        workspace.row_version += 1
                        analysis = source_analysis
                    changed_relations = self._apply_changes(
                        s,
                        tree,
                        analysis,
                        changes,
                        actor_id=actor.id,
                        copied_scope=source.analysis_set_id != analysis.id,
                        rebuild_references=rebuild_references,
                    )
                from .graphs import GRAPH_WORKSPACE

                if plan.scope_kind == "graph":
                    updates = {}
                else:
                    projection = WorkspaceProjection(self.service, s, analysis, head)
                    updates = projection.changes(
                        relation_changes=None if refresh_all_relations else changed_relations,
                        evidence_additions=None if refresh_all_relations else set(),
                    )
                for change in changes:
                    if change.collection == "graphs" or (
                        change.collection == "workspace" and change.stable_id == GRAPH_WORKSPACE
                    ):
                        updates.setdefault(change.collection, {})[change.stable_id] = change.after
                if plan.scope_kind == "document_package":
                    current = self.versions._commit(s, pid, head.head_commit_id)
                    _guard_package_projection(
                        updates, changes, tree, pid, current.root_hash,
                        package_snapshot(s, tree, pid, plan.target_id, current.root_hash),
                        package_snapshot(s, tree, pid, plan.target_id, source.root_hash),
                    )
                receipt = publish(
                    s,
                    self.service.objects,
                    actor.id,
                    analysis,
                    updates,
                    expected=head.workspace_generation,
                    kind=f"restore.{plan.scope_kind}",
                    restore_source=source.id,
                    tree=tree if plan.scope_kind == "graph" else projection.tree,
                )
                s.info.setdefault("v5_captured_projects", set()).add(pid)
                self.service.audit(s, actor, pid, "version.restore", receipt["commit_id"])
                return receipt

            operation = "version.restore" if session is None else "version.restore.job"
            return self.service.idem(
                s, actor, pid, operation, key, {"plan_id": plan_id, "fingerprint": fingerprint}, execute
            )

    @staticmethod
    def _large_restore(s, changes):
        if len(changes) >= BACKGROUND_RECORDS:
            return True
        _, size = _dependency_closure(s, changes)
        return size >= BACKGROUND_DEPENDENCY_BYTES
