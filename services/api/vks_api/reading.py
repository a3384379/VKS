"""Bounded fixed-baseline reads with per-transaction authorization only.

The shared cache contains immutable release facts, never actors, grants, artifact
policies, or permission decisions. Those are re-read for each transaction.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from heapq import merge
from itertools import batched, chain, groupby, repeat
from operator import itemgetter
from threading import RLock

from sqlalchemy import Text, case, cast, func, inspect, literal, literal_column, or_, select
from sqlalchemy.orm import Bundle, defer, load_only, undefer

from .read_metrics import stage
from .models import Analysis, Artifact, Entity, Evidence, Relation, Release, Revision, Selection
from .object_store import ObjectCatalog

UNKNOWN = [
    "尚未接入真实业务环境；运行与源码版本未核对",
    "静态候选和单次采集不能证明全部业务行为；知识来源与因果可单独核对",
]
PUBLIC_FIELDS = (
    "entity_id",
    "entity_revision_id",
    "type",
    "name",
    "content_sha256",
    "semantic_content_sha256",
    "schema_version",
)
LEGACY_MODEL_RELATION_PREFIX = "AI 语义候选："
FULL_RELATION_POLICY = {"requires_source_read": True, "requires_trace_read": True}


def iter_analysis_evidence(s, aid):
    """Keep the original SQLite scan order for a workspace and its clones.

    An index grouping sources changes which rows precede the model's input
    limit. Callers still have to filter visibility before applying any limit.
    """
    query = select(Evidence).where(Evidence.analysis_set_id == aid)
    if s.bind.dialect.name == "sqlite":
        query = query.order_by(literal_column("evidence.rowid"))
    return s.scalars(query)


def prototype_surface(s, pid, artifact_id, state):
    """Resolve a declared PNG against the exact source artifact registry."""
    surface = state.get("surface")
    if not isinstance(surface, dict) or surface.get("kind") != "raster" or not artifact_id:
        return None
    path, digest = surface.get("artifactPath"), surface.get("sha256")
    if not isinstance(path, str) or not isinstance(digest, str):
        return None
    cache = s.info.setdefault("vks_prototype_surfaces", {})
    key = (pid, artifact_id)
    if key not in cache:
        origin = s.get(Artifact, artifact_id)
        surfaces = {}
        if origin and origin.project_id == pid:
            for batch in chunks(origin.metadata_json.get("prototype_surface_artifact_ids") or []):
                for row in s.scalars(
                    select(Artifact).where(
                        Artifact.id.in_(batch),
                        Artifact.project_id == pid,
                        Artifact.snapshot_id == origin.snapshot_id,
                        Artifact.kind == "screenshot",
                        Artifact.media_type == "image/png",
                    )
                ):
                    surfaces[(row.relative_path, row.sha256)] = row
        cache[key] = surfaces
    return cache[key].get((path, digest))


def project_prototype_metadata(s, pid, entities):
    actions = {
        (row["metadata"].get("page_key"), row["stable_key"])
        for row in entities
        if row["type"] == "action"
        and row["metadata"].get("prototype_action")
        and row["metadata"].get("status") != "removed"
    }
    for row in entities:
        manifest = row["metadata"].get("prototype_manifest")
        if row["type"] != "page" or not manifest:
            continue
        states = []
        for state in manifest["states"]:
            projected = {
                **state,
                "anchors": [
                    anchor for anchor in state["anchors"] if (row["stable_key"], anchor["actionKey"]) in actions
                ],
            }
            if "surface" in state and not prototype_surface(s, pid, row["artifact_id"], state):
                projected.pop("surface")
            states.append(projected)
        row["metadata"] = {**row["metadata"], "prototype_manifest": {**manifest, "states": states}}
    return entities


def relation_is_visible(
    row, revision_ids, evidence_ids, *, s=None, policy=None, source_allowed=False, trace_allowed=False,
):
    visible = (
        row["from_revision_id"] in revision_ids
        and row["to_revision_id"] in revision_ids
        and bool(set(row["evidence_ids"]) & evidence_ids)
    )
    if visible and (s is not None or policy is not None) and not (source_allowed and trace_allowed):
        if policy is None:
            policy = relation_policy(s, row)
        visible = (not policy["requires_source_read"] or source_allowed) and (
            not policy["requires_trace_read"] or trace_allowed
        )
    return visible


def scenario_trace_required(metadata):
    graph = (metadata or {}).get("dsl", {}).get("explanation_graph", {})
    return any(
        item.get("evidenceOrigin") == "observed" for item in [*graph.get("states", []), *graph.get("transitions", [])]
    )


def capture_source_required(s, pid, capture_ids):
    if not capture_ids:
        return False
    rows = s.scalars(select(Artifact).where(Artifact.project_id == pid, Artifact.snapshot_id.in_(capture_ids)))
    return any(
        art.kind == "source"
        or art.sensitivity == "confidential"
        or (art.metadata_json or {}).get("requires_source_read")
        for art in rows
    )


def scenario_source_required(s, pid, metadata):
    graph = (metadata or {}).get("dsl", {}).get("explanation_graph", {})
    ids = {
        row["captureRef"]
        for row in [*graph.get("states", []), *graph.get("transitions", [])]
        if row.get("evidenceOrigin") == "observed" and row.get("captureRef")
    }
    return capture_source_required(s, pid, ids)


@contextmanager
def review_policy_scope(s):
    """One non-mutating projection within a locked review or snapshot.

    Never carry loaded rows or decisions across a retry, model call, write
    or transaction boundary.
    """
    keys = ("vks_policy_traversal", "vks_review_policy_rows", "vks_review_selection_facts",
            "vks_draft_witnesses", "vks_relation_policy_records")
    prior = {key: s.info[key] for key in keys if key in s.info}
    try:
        for key in keys:
            s.info[key] = {}
        s.info["vks_policy_traversal"] = _PolicyWalk(share=True)
        yield
    finally:
        for key in keys:
            s.info.pop(key, None)
        s.info.update(prior)


def _policy_record(s, model, key, pid):
    if not isinstance(key, str):
        return None
    records = s.info.get("vks_relation_policy_records", {})
    cache_key = (pid, model, key)
    if cache_key in records:
        return records[cache_key]
    rows = s.info.get("vks_review_policy_rows")
    if rows is None:
        return s.get(model, key)
    if cache_key not in rows:
        rows[cache_key] = s.get(model, key)
    return rows[cache_key]


def _provenance_requirements(s, pid, provenance, active):
    source, trace = False, False
    if not isinstance(provenance, list) or not provenance:
        return True, True
    for row in provenance:
        if (
            not isinstance(row, dict)
            or not {"artifact_id", "evidence_id", "sha256", "requires_source_read", "requires_trace_read"} <= set(row)
            or type(row["requires_source_read"]) is not bool
            or type(row["requires_trace_read"]) is not bool
        ):
            source, trace = True, True
            continue
        target = _policy_record(s, Artifact, row["artifact_id"], pid)
        evidence = _policy_record(s, Evidence, row["evidence_id"], pid)
        if (
            not target
            or target.project_id != pid
            or target.sha256 != row["sha256"]
            or not evidence
            or evidence.project_id != pid
            or evidence.artifact_id != target.id
        ):
            source, trace = True, True
            continue
        current = artifact_policy(s, target, active)
        source = source or row["requires_source_read"] or current.get("requires_source_read", False)
        trace = trace or row["requires_trace_read"] or current.get("requires_trace_read", False)
    return bool(source), bool(trace)


def revision_policy(s, row, active=None):
    if not row:
        return {"requires_source_read": True, "requires_trace_read": True}
    entity = _policy_record(s, Entity, row.entity_id, row.project_id)
    art = _policy_record(s, Artifact, row.artifact_id, row.project_id) if row.artifact_id else None
    policy = artifact_policy(s, art, active) if art else {}
    source = not entity or entity.type in ("symbol", "sql", "table") or bool(policy.get("requires_source_read"))
    trace = bool(policy.get("requires_trace_read"))
    if entity and entity.type == "scenario":
        trace = trace or scenario_trace_required(row.metadata_json)
        source = source or scenario_source_required(s, row.project_id, row.metadata_json)
    return {"requires_source_read": bool(source), "requires_trace_read": bool(trace)}


def _revision_input_requirements(s, pid, entries, active):
    if not isinstance(entries, list):
        return True, True
    source, trace = False, False
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or not {"revision_id", "entity_id", "sha256", "artifact_id", "requires_source_read", "requires_trace_read"}
            <= entry.keys()
        ):
            return True, True
        row = _policy_record(s, Revision, entry["revision_id"], pid)
        if (
            not row
            or row.project_id != pid
            or row.entity_id != entry["entity_id"]
            or row.content_sha256 != entry["sha256"]
            or row.artifact_id != entry["artifact_id"]
            or type(entry["requires_source_read"]) is not bool
            or type(entry["requires_trace_read"]) is not bool
        ):
            return True, True
        policy = revision_policy(s, row, active)
        source = source or entry["requires_source_read"] or policy["requires_source_read"]
        trace = trace or entry["requires_trace_read"] or policy["requires_trace_read"]
    return bool(source), bool(trace)


def permits_project_model(s, pid, artifact, *, allow_source):
    """After caller checks project model and read access, enforce material restrictions."""
    if not artifact or artifact.project_id != pid or artifact.sensitivity == "confidential":
        return False
    if s.info.get("vks_read_only") and s.info.get("vks_graph_read_facts"):
        # An omitted annotation can depend on many sibling documents. Load
        # their exact policy inputs together, then follow the usual checks.
        ReadingService._preload_policy_records(s, pid, {artifact.id})
    policy = artifact_policy(s, artifact)
    # Unset flags inherit the project settings. Never reinterpret explicit denials
    # (including those inherited from an earlier revision) as missing values.
    return (
        not policy.get("requires_trace_read")
        and not policy.get("requires_confidential_read")
        and (allow_source or not policy.get("requires_source_read"))
        and all(policy.get(key) is None or policy[key] is True for key in ("allow_external", "allow_platform_llm"))
    )


def inherited_input_policy(parent, current):
    """Keep both the original access floor and later restrictions on copied text."""
    restrictions = {
        "requires_source_read": current["requires_source_read"],
        "requires_trace_read": current["requires_trace_read"],
        "requires_confidential_read": bool(parent.sensitivity == "confidential"
                                           or current.get("requires_confidential_read")),
    }
    for key in ("allow_external", "allow_platform_llm"):
        if current.get(key) is not None and current[key] is not True:
            restrictions[key] = False
    return restrictions


def artifact_policy(s, artifact, _active=None):
    # One immutable read snapshot may contain thousands of chapters sharing an
    # artifact. Cache only top-level policy evaluation inside that transaction;
    # recursive traversal keeps its cycle guard and write-side checks stay fresh.
    if _active is None and artifact is not None and s.info.get("vks_read_only") and not (s.dirty or s.new or s.deleted):
        cache = s.info.setdefault("vks_artifact_policy", {})
        if artifact.id not in cache:
            cache[artifact.id] = _traverse_policy(s, artifact, _active)
        return dict(cache[artifact.id])
    return _traverse_policy(s, artifact, _active)


class _PolicyWalk:
    """Reuse a complete branch only if neither traversal guard can change.

    A path through an acyclic branch is at most as long as its set of
    visited artifacts. Keep the exact ancestry key for truncated, cyclic
    or large branches, and propagate that restriction to every parent.
    """

    def __init__(self, *, share):
        self.paths = {}
        self.branches = {} if share else None
        self.visited = None

    def evaluate(self, s, artifact, active):
        key = artifact.id, active
        entry = self.paths.get(key)
        if entry is None and self.branches:
            candidate = self.branches.get(artifact.id)
            if candidate:
                members = candidate[1]
                if len(members) + len(active) < 64 and members.isdisjoint(active):
                    entry = candidate
        if entry is None:
            parent = self.visited
            self.visited = {artifact.id} if self.branches is not None and artifact.id not in active else None
            try:
                result = _artifact_policy(s, artifact, active or None)
                members = None
                if self.visited and len(active) + len(self.visited) < 64:
                    members = frozenset(self.visited)
                entry = self.paths[key] = result, members
                if members and len(self.branches) < 2048:
                    self.branches[artifact.id] = entry
            finally:
                self.visited = parent
        result, members = entry
        if self.visited is not None:
            if members and len(self.visited) < 64:
                self.visited.update(members)
            else:
                self.visited = None
        return dict(result)


def _traverse_policy(s, artifact, _active):
    if artifact is None:
        return _artifact_policy(s, artifact, _active)
    bucket = "vks_policy_traversal"
    active = frozenset(_active or ())
    if bucket in s.info:
        return s.info[bucket].evaluate(s, artifact, active)
    share = s.info.get("vks_read_only") and not (s.dirty or s.new or s.deleted)
    walk = s.info[bucket] = _PolicyWalk(share=share)
    try:
        return walk.evaluate(s, artifact, active)
    finally:
        s.info.pop(bucket, None)


def _artifact_policy(s, artifact, _active=None):
    """Read-time quarantine for legacy model outputs with unknown input scope."""
    active = frozenset() if _active is None else _active
    if not artifact or artifact.id in active or len(active) >= 64:
        return {"requires_source_read": True, "requires_trace_read": True}
    active = active | {artifact.id}
    metadata = dict(artifact.metadata_json or {})
    base_source = bool(
        metadata.get("requires_source_read") or artifact.kind == "source" or artifact.sensitivity == "confidential"
    )
    base_trace = bool(metadata.get("requires_trace_read") or artifact.kind in ("trace", "capture"))
    if (
        artifact.kind == "markdown"
        and artifact.relative_path.startswith("documents/")
        and not metadata.get("prototype_input_artifact_ids")
    ):
        from .knowledge import SourceSnapshot

        snapshot = _policy_record(s, SourceSnapshot, artifact.snapshot_id, artifact.project_id)
        if snapshot and snapshot.project_id == artifact.project_id and snapshot.source_key.startswith("material."):
            # Earlier material imports retained the exact uploads beside their
            # extracted Markdown without writing the provenance reference. Read
            # that immutable source closure, never the newest installed package.
            # Images remain separate: hiding one attachment must not hide text.
            cache = s.info.setdefault("vks_material_source_inputs", {})
            key = (artifact.project_id, artifact.snapshot_id)
            if key not in cache:
                cache[key] = list(
                    s.scalars(
                        select(Artifact.id).where(
                            Artifact.project_id == artifact.project_id,
                            Artifact.snapshot_id == artifact.snapshot_id,
                            Artifact.relative_path.startswith("inputs/"),
                        )
                    )
                )
            if cache[key]:
                metadata["prototype_input_artifact_ids"] = cache[key]
            else:
                base_source, base_trace = True, True
    if artifact.kind == "fixture" and artifact.relative_path == "offline/original.html":
        from packages.analyzers.vks_ingest import MAX_FILES, source_digest

        from .knowledge import SourceSnapshot

        snapshot = _policy_record(s, SourceSnapshot, artifact.snapshot_id, artifact.project_id)
        if snapshot and snapshot.source_key in ("charge-offline-handbook", "charge-offline-prototype"):
            members = list(
                s.scalars(
                    select(Artifact)
                    .where(
                        Artifact.project_id == artifact.project_id,
                        Artifact.snapshot_id == artifact.snapshot_id,
                        Artifact.id != artifact.id,
                        (
                            (Artifact.kind == "markdown") & Artifact.relative_path.startswith("handbook/")
                            if snapshot.source_key == "charge-offline-handbook"
                            else (Artifact.kind == "fixture") & (Artifact.relative_path == "offline/prototype.json")
                        ),
                    )
                    .limit(MAX_FILES)
                )
            )
            closure = [
                {"path": row.relative_path, "sha256": row.sha256, "size_bytes": row.size_bytes}
                for row in [artifact, *members]
            ]
            if not members or len(closure) > MAX_FILES or source_digest(closure) != snapshot.content_sha256:
                return dict(metadata, requires_source_read=True, requires_trace_read=True, offline_archive_invalid=True)
            for member in members:
                current = artifact_policy(s, member, active)
                base_source = base_source or current["requires_source_read"]
                base_trace = base_trace or current["requires_trace_read"]
    if "input_revision_provenance" in metadata:
        input_source, input_trace = _revision_input_requirements(
            s, artifact.project_id, metadata["input_revision_provenance"], active
        )
        base_source, base_trace = base_source or input_source, base_trace or input_trace
    if artifact.relative_path.startswith(("journeys/", "task-reports/")):
        source, trace = False, False
        for rid in metadata.get("journey_binding_revisions", []):
            revision = _policy_record(s, Revision, rid, artifact.project_id)
            if not revision or revision.project_id != artifact.project_id:
                source, trace = True, True
                continue
            target = _policy_record(s, Artifact, revision.artifact_id, artifact.project_id) if revision.artifact_id else None
            policy = artifact_policy(s, target, active) if target else {}
            source = (
                source
                or _policy_record(s, Entity, revision.entity_id, artifact.project_id).type in ("symbol", "sql", "table")
                or bool(target and (target.kind == "source" or target.sensitivity == "confidential"))
                or policy.get("requires_source_read", False)
            )
            trace = (
                trace
                or bool(target and target.kind in ("trace", "capture"))
                or policy.get("requires_trace_read", False)
            )
            if _policy_record(s, Entity, revision.entity_id, artifact.project_id).type == "scenario":
                trace = trace or scenario_trace_required(revision.metadata_json)
                source = source or scenario_source_required(s, revision.project_id, revision.metadata_json)
        for aid in metadata.get("journey_capture_artifacts", []):
            target = _policy_record(s, Artifact, aid, artifact.project_id)
            trace = True
            source = (
                source
                or not target
                or target.project_id != artifact.project_id
                or target.sensitivity == "confidential"
                or target.kind == "source"
                or (target.metadata_json or {}).get("requires_source_read", False)
            )
        input_artifacts = metadata.get("journey_input_artifacts", [])
        if metadata.get("generation_kind") == "model" and not input_artifacts:
            # Known generated wording without a provable input list is quarantined.
            source, trace = True, True
        for aid in input_artifacts:
            target = _policy_record(s, Artifact, aid, artifact.project_id)
            if not target or target.project_id != artifact.project_id:
                source, trace = True, True
                continue
            policy = artifact_policy(s, target, active)
            source = (
                source
                or target.kind == "source"
                or target.sensitivity == "confidential"
                or policy.get("requires_source_read", False)
            )
            trace = trace or target.kind in ("trace", "capture") or policy.get("requires_trace_read", False)
        if "input_provenance" in metadata:
            declared_source, declared_trace = _provenance_requirements(
                s, artifact.project_id, metadata["input_provenance"], active
            )
            source, trace = source or declared_source, trace or declared_trace
        return dict(
            metadata,
            requires_source_read=bool(source or base_source),
            requires_trace_read=bool(trace or base_trace),
        )
    source, trace = base_source, base_trace
    provenance = metadata.get("input_provenance")
    if "input_provenance" in metadata:
        declared_source, declared_trace = _provenance_requirements(s, artifact.project_id, provenance, active)
        source, trace = source or declared_source, trace or declared_trace
    elif metadata.get("generation_kind") == "model" or artifact.relative_path.startswith("model-relations/"):
        source, trace = True, True
    elif artifact.relative_path.startswith("documents/generated-"):
        if s.scalar(
            select(Revision.id)
            .where(
                Revision.artifact_id == artifact.id,
                Revision.metadata_json["source_kind"].as_string().in_(["ai_generated", "generated"]),
            )
            .limit(1)
        ):
            source, trace = True, True
    for aid in metadata.get("prototype_surface_artifact_ids", []):
        target = _policy_record(s, Artifact, aid, artifact.project_id)
        current = (
            artifact_policy(s, target, active)
            if target and target.project_id == artifact.project_id and target.snapshot_id == artifact.snapshot_id
            else {"requires_source_read": True, "requires_trace_read": True}
        )
        source = source or current["requires_source_read"]
        trace = trace or current["requires_trace_read"]
    for aid in metadata.get("prototype_input_artifact_ids", []):
        target = _policy_record(s, Artifact, aid, artifact.project_id)
        current = (
            artifact_policy(s, target, active)
            if target and target.project_id == artifact.project_id
            else {
                "requires_source_read": True,
                "requires_trace_read": True,
            }
        )
        source = source or current["requires_source_read"]
        trace = trace or current["requires_trace_read"]
    original = metadata.get("original_artifact_id")
    if artifact.relative_path.startswith("prototype-explanations/") and (
        original or "repaired_from" in metadata or "lecture_input_sha256" in metadata
    ):
        original = original or metadata.get("repaired_from")
        parent = _policy_record(s, Artifact, original, artifact.project_id)
        if (not parent or parent.project_id != artifact.project_id or parent.kind != "generated"
                or not parent.relative_path.startswith("prototype-explanations/")
                or parent.id in active or len(active) >= 64
                or metadata.get("repaired_from", original) != parent.id
                or metadata.get("lecture_input_sha256", parent.sha256) != parent.sha256):
            return dict(metadata, requires_source_read=True, requires_trace_read=True,
                        requires_confidential_read=True, allow_external=False, allow_platform_llm=False)
        inherited = inherited_input_policy(parent, artifact_policy(s, parent, active))
        for key, value in inherited.items():
            if value or key.startswith("allow_"):
                metadata[key] = value
        return dict(metadata, requires_source_read=bool(source or inherited["requires_source_read"]),
                    requires_trace_read=bool(trace or inherited["requires_trace_read"]))
    draft = metadata.get("source_kind") == "platform_draft"
    if original or draft:
        target = _policy_record(s, Artifact, original, artifact.project_id)
        current = (
            artifact_policy(s, target, active)
            if target and target.project_id == artifact.project_id
            else {"requires_source_read": True, "requires_trace_read": True}
        )
        source = source or current.get("requires_source_read", False)
        trace = trace or current.get("requires_trace_read", False)
        if draft:
            from .draft_policy import inherit_draft

            metadata = inherit_draft(s, artifact, metadata, active, target, current)
    return dict(metadata, requires_source_read=bool(source), requires_trace_read=bool(trace))


def preload_relation_policies(s, *, rows, source_allowed, trace_allowed):
    """Keep candidate relations and their policy inputs in the current transaction."""
    if source_allowed and trace_allowed:
        return
    retained = s.info.setdefault("vks_prefetched", {})
    ids = {row["id"] if isinstance(row, dict) else row.id for row in rows}
    missing = [rid for rid in ids if (Relation, rid) not in retained]
    for batch in chunks(missing):
        for relation in s.scalars(select(Relation).where(Relation.id.in_(batch)).options(
            load_only(Relation.id, Relation.project_id, Relation.reason, Relation.metadata_json)
        )):
            retained[(Relation, relation.id)] = relation
    artifact_ids = {
        aid for rid in ids if (relation := retained.get((Relation, rid))) is not None
        for aid in (relation.metadata_json or {}).get("model_provenance_artifact_ids", [])
    }
    for batch in chunks(aid for aid in artifact_ids if (Artifact, aid) not in retained):
        for artifact in s.scalars(select(Artifact).where(Artifact.id.in_(batch))):
            retained[(Artifact, artifact.id)] = artifact


def relation_policy(s, relation):
    """Provenance protects derived wording independently of selected citations."""
    if isinstance(relation, dict):
        relation = s.get(Relation, relation["id"])
    if relation is None:
        return dict(FULL_RELATION_POLICY)
    metadata = relation.metadata_json or {}
    return _relation_policy(
        s,
        relation.project_id,
        metadata.get("model_provenance_artifact_ids"),
        metadata.get("generation_kind") == "model" or relation.reason.startswith(LEGACY_MODEL_RELATION_PREFIX),
    )


def _relation_policy(s, project_id, artifact_ids, model_generated):
    source, trace = False, False
    if artifact_ids:
        for aid in artifact_ids:
            artifact = _policy_record(s, Artifact, aid, project_id)
            policy = (
                artifact_policy(s, artifact)
                if artifact and artifact.project_id == project_id
                else FULL_RELATION_POLICY
            )
            source = source or policy.get("requires_source_read", False)
            trace = trace or policy.get("requires_trace_read", False)
    elif model_generated:
        source, trace = True, True
    return {"requires_source_read": bool(source), "requires_trace_read": bool(trace)}


def explanation_relation(row, policy):
    if row["excluded"]:
        return False
    if policy == "valid":
        return row["validity_status"] == "valid"
    if policy == "outdated":
        return row["validity_status"] != "valid"
    if policy == "all":
        return True
    raise ValueError("Unknown explanation relation policy")


def lookup_batches(session, values, *, limit=10000):
    """Bound IN lists for scalar lookups, respecting older SQLite builds."""
    size = 500
    if session.bind.dialect.name == "sqlite":
        import sqlite3

        db = session.connection().connection.driver_connection
        size = max(1, min(limit, db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 100))
    return chunks(values, size)


def lookup_ids(s, batch):
    """Use one stable statement for large SQLite lists, including the final short page."""
    if len(batch) <= 500 or s.bind.dialect.name != "sqlite":
        return batch
    values = func.json_each(json.dumps(batch, separators=(",", ":"))).table_valued("value")
    return select(values.c.value)


def revision_batch_filter(s, batch):
    """For unordered bulk reads, gather SQLite rowids before visiting body pages."""
    if len(batch) <= 500 or s.bind.dialect.name != "sqlite":
        return Revision.id.in_(batch)
    from sqlalchemy import literal_column

    source = Revision.__table__.alias("corpus")
    return literal_column("entity_revision.rowid").in_(
        select(literal_column("corpus.rowid")).select_from(source).where(source.c.id.in_(lookup_ids(s, batch)))
    )


def cached_read(s, slot, key, compute):
    """One bounded, serialized projection per connection and slot, after authorization."""
    import json

    if not s.info.get("vks_read_only") or s.bind.dialect.name != "sqlite":
        return compute()
    connection = s.connection()
    stamp = sqlite_read_stamp(connection)
    entry = connection.info.get(slot)
    if entry and entry[:2] == (stamp, key):
        return json.loads(entry[2])
    result = compute()
    encoded = json.dumps(result, ensure_ascii=False)
    if len(encoded.encode()) <= 1024 * 1024 and stamp == sqlite_read_stamp(connection):
        connection.info[slot] = stamp, key, encoded
    return result


def sqlite_read_stamp(connection):
    """Only compare on one physical connection, inside an established read transaction."""
    return (
        connection.exec_driver_sql("PRAGMA main.data_version").scalar_one(),
        connection.connection.driver_connection.total_changes,
    )


def chunks(values, size=500):
    values = list(values)
    for start in range(0, len(values), size):
        yield values[start : start + size]


@dataclass
class FrozenIndex:
    selections: dict
    outgoing: dict
    incoming: dict
    evidence_ids: set
    neighbors_by_policy: dict
    binding_edges: tuple
    reference_snapshot: dict | None
    reference_details: dict
    reference_maps: dict | None
    embed_by_document: dict | None
    embed_by_reference: dict
    embed_incoming: dict
    portable_release_no: str | None
    knowledge_property_schema: dict | None
    knowledge_saved_views: list

    @classmethod
    def build(cls, manifest):
        selections = {row["entity_id"]: row["entity_revision_id"] for row in manifest["selections"]}
        outgoing = defaultdict(dict)
        incoming = defaultdict(dict)
        evidence = set()
        binding_edges = []
        neighbors = {policy: defaultdict(set) for policy in (None, "valid", "outdated", "all")}
        from .models import relation_payload

        for value in manifest["relations"]:
            value = relation_payload(value)
            row = dict(value, evidence_ids=tuple(value["evidence_ids"]))
            if row["relation_type"] in {"has_business_point", "supported_by_section"}:
                binding_edges.append(row)
            outgoing[row["from_revision_id"]].setdefault(row["to_revision_id"], []).append(row)
            incoming[row["to_revision_id"]].setdefault(row["from_revision_id"], []).append(row)
            evidence.update(row["evidence_ids"])
            if row["evidence_ids"]:
                for policy, adjacent in neighbors.items():
                    if policy is None or explanation_relation(row, policy):
                        adjacent[row["from_revision_id"]].add(row["to_revision_id"])
                        adjacent[row["to_revision_id"]].add(row["from_revision_id"])
        snapshot = manifest.get("reference_snapshot")
        details = manifest.get("reference_snapshot_details") or {}
        references = snapshot.get("references") if isinstance(snapshot, dict) else None
        maps = None
        if isinstance(references, list) and isinstance(details, dict):
            maps = {(end, kind): defaultdict(list) for end in ("source", "target") for kind in ("document", "section")}
            document_incoming = defaultdict(list)
            selected_revisions = set(selections.values())
            reference_ids = set()
            try:
                for row in references:
                    rid = row["id"]
                    if rid in reference_ids or row["source"]["document_revision_id"] not in selected_revisions:
                        raise ValueError("Invalid frozen reference identity")
                    reference_ids.add(rid)
                    for (end, kind), index in maps.items():
                        if key := row[end][kind + "_revision_id"]:
                            if key not in selected_revisions:
                                raise ValueError("Reference leaves its frozen selection")
                            index[key].append(row)
                    target = row["target"]
                    if target["document_revision_id"] and target["section_revision_id"] is None:
                        document_incoming[target["document_revision_id"]].append(row)
                    for candidate in details.get(rid, {}).get("candidate_endpoints", []):
                        if any(
                            candidate[key] and candidate[key] not in selected_revisions
                            for key in ("document_revision_id", "section_revision_id")
                        ):
                            raise ValueError("Reference candidate leaves its frozen selection")
            except (AttributeError, KeyError, TypeError, ValueError):
                maps = None
            else:
                maps["target", "document_level"] = document_incoming
        embeds = manifest.get("embed_snapshot")
        embed_map, embed_refs = None, {}
        if isinstance(embeds, dict) and embeds.get("version") == 1 and isinstance(embeds.get("documents"), dict):
            try:
                embed_refs = {
                    did: {row["reference"]["id"]: row for row in records}
                    for did, records in embeds["documents"].items()
                }
                embed_map = embeds["documents"]
            except (KeyError, TypeError):
                pass
        embed_incoming = defaultdict(list)
        if maps is not None and embed_refs:
            for row in references:
                record = embed_refs.get(row["source"]["document_revision_id"], {}).get(row["id"])
                declaration = record.get("declaration") if record else None
                if not (
                    record and record.get("resolution_status") == "resolved"
                    and isinstance(declaration, dict) and declaration.get("mode") == "follow_scope"
                    and not record.get("origin")
                    and isinstance(record.get("target"), dict)
                ):
                    continue
                target = record["target"]
                for kind in ("document", "section"):
                    key = target.get(kind + "_revision_id")
                    if isinstance(key, str) and key and key != row["target"][kind + "_revision_id"]:
                        embed_incoming[kind, key].append(row)
                whole_document = target.get("document_revision_id")
                if (
                    isinstance(whole_document, str) and whole_document and target.get("section_revision_id") is None
                    and (whole_document != row["target"]["document_revision_id"]
                         or row["target"]["section_revision_id"] is not None)
                ):
                    embed_incoming["document_level", whole_document].append(row)
        origin = manifest.get("portable_embed_origin")
        return cls(
            selections, dict(outgoing), dict(incoming), evidence, {p: {rid: tuple(sorted(adjacent)) for rid, adjacent in v.items()} for p, v in neighbors.items()},
            tuple(binding_edges), snapshot, details, maps, embed_map,
            embed_refs, dict(embed_incoming), origin.get("release_no") if isinstance(origin, dict) else None,
            manifest.get("knowledge_property_schema"), manifest.get("knowledge_saved_views", []),
        )


@dataclass(frozen=True, slots=True)
class InspectionRevision:
    """Transaction-local chapter projection. Open external text only after membership validation."""
    id: str
    entity_id: str
    name: str
    artifact_id: str | None
    metadata_json: dict
    inline_content: str
    external_content_hash: str | None
    session: object

    @property
    def content(self):
        from .models import external_text

        if self.external_content_hash is None:
            return self.inline_content
        return external_text(self.session, self.external_content_hash)


def join_analysis(stmt, aid):
    from .models import Project

    if aid:
        stmt = (stmt.add_columns(Analysis, Release)
                .outerjoin(Analysis, (Analysis.project_id == Project.id) & (Analysis.id == aid))
                .outerjoin(Release, Release.analysis_set_id == Analysis.id)
                .options(load_only(Release.id, Release.project_id, Release.analysis_set_id, Release.release_no,
                                   Release.manifest_sha256, Release.storage_format, Release.published_by, Release.created_at)))
    return stmt


def prefetch_artifact_inputs(s, pid, artifacts, extra=()):
    """Prime existing policy/index lookups, never substitute a derived grant."""
    wanted = {key for key in extra if isinstance(key, str)}
    for artifact in artifacts:
        if artifact is None or artifact.project_id != pid:
            continue
        meta = artifact.metadata_json
        original = meta.get("original_artifact_id")
        if isinstance(original, str):
            wanted.add(original)
        for name in ("prototype_input_artifact_ids", "prototype_surface_artifact_ids"):
            ids = meta.get(name)
            if isinstance(ids, list):
                wanted.update(k for k in ids if isinstance(k, str))
    if len(wanted) > 500:
        return
    missing = {key for key in wanted if (Artifact, (key,), None) not in s.identity_map}
    if missing:
        s.scalars(select(Artifact).where(Artifact.project_id == pid, Artifact.id.in_(missing))).all()


def prime_read_scope(s, actor, pid, aid=None, *, query=None, credential=False):
    """Load ORM inputs, never permission decisions, alongside a one-row SQLite read."""
    from sqlalchemy import literal
    from .identity import UserIdentity
    from .models import Member, Project, Credential

    if not (actor and actor.human and s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite"
            and not (actor.credential_id or "").startswith("oauth:")):
        return s.execute(query).one() if query is not None else None
    key = s.get_transaction(), actor.id, pid
    grants = s.info.setdefault("vks_grant_rows", {})
    if (query is None and key in grants and not credential
            and (not aid or aid in s.info.get("vks_analysis_releases", {}))):
        return
    prime_generation = query is None and aid and s.info.get("vks_read_batch")
    if prime_generation:
        from .read_projections import generation_query, remember_generation

        tokens = generation_query(pid).subquery()
        query = select(tokens).select_from(tokens)
    elif query is None:
        query = select(literal(1)).select_from(select(literal(1)).subquery())
    width = len(query.column_descriptions)
    stmt = (query.add_columns(Project, Member, UserIdentity)
            .outerjoin(Project, Project.id == pid)
            .outerjoin(Member, (Member.project_id == Project.id) & (Member.user_id == actor.id))
            .outerjoin(UserIdentity, UserIdentity.id == actor.id))
    stmt = join_analysis(stmt, aid)
    if credential:
        stmt = stmt.add_columns(Credential).outerjoin(Credential, Credential.id == actor.credential_id)
    row = s.execute(stmt.limit(1)).one()
    if prime_generation:
        remember_generation(s, pid, row[:width])
    if row._mapping[Project] is not None:
        grants[key] = (row._mapping[Project], row._mapping[Member], row._mapping[UserIdentity])
    if aid and row._mapping[Analysis] is not None:
        s.info.setdefault("vks_analysis_releases", {})[aid] = row._mapping[Release]
    return row[:width]


class ReadingService:
    def __init__(self, service):
        self.service = service

    @contextmanager
    def db(self, *, bound=None):
        # A bounded preparation batch shares one current read snapshot.
        from .inference_pipeline import READ_SESSION

        shared = READ_SESSION.get()
        if bound is None and shared is not None and shared[0] is self.service:
            yield shared[1]
            return
        # Reads do not take the process mutation lock or SQLite's write lock.
        from contextlib import ExitStack
        from .owner_snapshot import take

        with ExitStack() as lifetime:
            snapshot = take(self.service) if bound is None else None
            if snapshot:
                lifetime.callback(snapshot.close)
                session = snapshot.session
            elif bound is not None:
                # Closing this short-lived session always rolls back the read
                # transaction before reusing the connection as a writer.
                session = lifetime.enter_context(self.service.Session(bind=bound))
            else:
                session = lifetime.enter_context(self.service.Session.begin())
            from sqlalchemy import event

            retained = set()

            def keep_row(_session, row):
                retained.add(row)

            event.listen(session, "loaded_as_persistent", keep_row)
            try:
                session.info["vks_read_only"] = True
                session.info["vks_retained_rows"] = retained
                if self.service.engine.dialect.name == "postgresql":
                    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                elif self.service.engine.dialect.name == "sqlite" and not snapshot:
                    session.connection().exec_driver_sql("BEGIN")
                with self.service.objects.bound(session):
                    yield session
            finally:
                # Permission cache -> transaction -> session is a cycle. Do not
                # retain the entire prefetched corpus until a later GC pass.
                session.info.clear()
                retained.clear()
                event.remove(session, "loaded_as_persistent", keep_row)

    @staticmethod
    def release_overview_rows(s):
        """Drop strong references after projection, without detaching any live ORM object."""
        rows = s.info.get("vks_retained_rows")
        if not (rows and s.info.get("vks_inspection_batch") and s.info.get("vks_read_only")):
            return
        s.info.pop("vks_graph_catalog", None)
        s.info.pop("vks_prefetched", None)
        rows.difference_update([r for r in rows if isinstance(r, (ObjectCatalog, Artifact, Revision, Entity))])

    def baseline(self, s, actor, pid, analysis_set_id=None, release_id=None, *, versioned=False, graph=False):
        from .service import DomainError

        if analysis_set_id and not release_id and analysis_set_id not in s.info.get("vks_analysis_releases", {}):
            prime_read_scope(s, actor, pid, analysis_set_id)
        project = self.service.require(s, actor, pid)
        if analysis_set_id and release_id:
            raise DomainError("VKS_INVALID_INPUT", "release_id 与 analysis_set_id 只能选择一个")
        release_query = select(Release).options(
            load_only(
                Release.id,
                Release.project_id,
                Release.analysis_set_id,
                Release.release_no,
                Release.manifest_sha256,
                Release.storage_format,
                Release.published_by,
                Release.created_at,
            )
        )
        if release_id:
            facts = s.info.get("vks_graph_read_facts") if graph else None
            prior = facts.releases.get(release_id) if facts and facts.project == pid else None
            release = prior[0] if prior else None
            if not release and graph and s.info.get("vks_read_only"):
                # The same origin can register pages for many supplements.
                # Only reuse its raw row within this authorized read snapshot.
                release = s.identity_map.get((Release, (release_id,), None))
            if not release:
                release = s.scalar(release_query.where(Release.id == release_id, Release.project_id == pid))
            if not release or release.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到发布版", 404)
            if release.storage_format == "state_root":
                if graph:
                    from .versioning.export import graph_release_projection

                    compiled = graph_release_projection(self.service, s, actor, pid, release)
                    return s.get(Analysis, compiled.analysis_set_id), compiled
                if versioned:
                    from .versioning.export import release_projection

                    compiled, _, _ = release_projection(self.service, s, actor, pid, release, include_graphs=False)
                    return s.get(Analysis, compiled.analysis_set_id), compiled
                raise DomainError("VKS_VERSION_FORMAT_UNSUPPORTED", "请使用支持 5.0 状态根的读取入口", 409)
            return s.get(Analysis, release.analysis_set_id), release
        if analysis_set_id:
            if (s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite"
                    and analysis_set_id not in s.info.get("vks_analysis_releases", {})):
                pair = s.execute(
                    release_query.add_columns(Analysis).select_from(Analysis)
                    .outerjoin(Release, Release.analysis_set_id == Analysis.id)
                    .where(Analysis.id == analysis_set_id, Analysis.project_id == pid).limit(1)
                ).first()
                if not pair:
                    raise DomainError("VKS_NOT_FOUND", "未找到分析集合", 404)
                s.info.setdefault("vks_analysis_releases", {})[analysis_set_id] = pair[0]
                analysis = pair[1]
            else:
                analysis = s.get(Analysis, analysis_set_id)
            if not analysis or analysis.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到分析集合", 404)
            batched = (s.info.get("vks_completion_batch") or s.info.get("vks_read_batch") or s.info.get("vks_read_only")) and s.bind.dialect.name == "sqlite"
            releases = s.info.setdefault("vks_analysis_releases", {}) if batched else {}
            if analysis.id not in releases:
                releases[analysis.id] = s.scalar(release_query.where(Release.analysis_set_id == analysis.id))
            release = releases[analysis.id]
            if not release:
                self.service.require(s, actor, pid, "knowledge:edit")
            return analysis, release
        if self.service._can(s, actor, pid, "knowledge:edit"):
            from .portable_embed_scope import normal_analysis

            analysis = s.scalar(select(Analysis).where(
                Analysis.project_id == pid, normal_analysis(),
            ).order_by(Analysis.created_at.desc()))
            return analysis, s.scalar(release_query.where(Release.analysis_set_id == analysis.id)) if analysis else None
        if project.current_release_id:
            release = s.scalar(release_query.where(Release.id == project.current_release_id, Release.project_id == pid))
            if release:
                if release.storage_format == "state_root":
                    raise DomainError("VKS_VERSION_FORMAT_UNSUPPORTED", "请使用支持 5.0 状态根的读取入口", 409)
                return s.get(Analysis, release.analysis_set_id), release
        return None, None

    def index(self, s, release):
        if getattr(release, "graph_read", False):
            return release.index
        if scoped := s.info.get("vks_export_snapshot_indexes", {}).get(release.id):
            return scoped
        if release.storage_format == "state_root":
            from .service import DomainError

            raise DomainError("VKS_VERSION_FORMAT_UNSUPPORTED", "请使用支持 5.0 状态根的读取入口", 409)
        lock = self.service.__dict__.setdefault("_read_release_lock", RLock())
        with lock:
            cache = self.service.__dict__.setdefault("_read_release_cache", OrderedDict())
            metrics = self.service.__dict__.setdefault("_read_cache_metrics", {"hits": 0, "misses": 0})
            key = (release.id, release.manifest_sha256)
            if key in cache:
                metrics["hits"] += 1
                cache.move_to_end(key)
                return cache[key]
            from .service import DomainError, canonical, sha

            manifest = s.scalar(select(Release.manifest_json).where(Release.id == release.id))
            if sha(canonical(manifest)) != release.manifest_sha256:
                raise DomainError("VKS_INTEGRITY_ERROR", "发布清单摘要不匹配", 409)
            index = FrozenIndex.build(manifest)
            cache[key] = index
            metrics["misses"] += 1
            while len(cache) > 2:
                cache.popitem(last=False)
            return index

    @stage("selections")
    def selections(self, s, analysis, release):
        if not analysis:
            return {}, None
        if getattr(release, "graph_read", False):
            return dict(release.selections), None
        if release:
            index = self.index(s, release)
            return index.selections, index
        if s.bind.dialect.name == "sqlite":
            maps = s.info.setdefault("vks_selection_maps", {}) if (
                s.info.get("vks_completion_batch") or s.info.get("vks_read_batch") or s.info.get("vks_read_only")
            ) else {}
            if analysis.id in maps:
                return dict(maps[analysis.id]), None
            # SQLite serializes the same fresh scalar mapping in C. Avoid
            # hydrating thousands of SQLAlchemy rows in every parallel reader.
            pairs = func.json_group_object(Selection.entity_id, Selection.entity_revision_id)
            if s.info.get("vks_catalog_inputs"):
                # Capture the narrow catalog inputs while walking the selection once.
                owned = self._owned_selection(analysis.project_id)
                from .materials import COMPOSITION

                page = Entity.type == "page"
                composition_page = page & (Entity.stable_key == "studio.composition")
                # Keep the selection walk on its covering indexes. Fetch JSON
                # only for the actual composition, never for all chapters.
                from sqlalchemy.orm import aliased
                item = aliased(Revision)
                primary_value = select(item.metadata_json[COMPOSITION]).where(
                    item.id == Selection.entity_revision_id, item.entity_id == Entity.id,
                    item.project_id == analysis.project_id
                ).correlate(Selection, Entity).scalar_subquery()
                value, allowed, documents, composition, roots, primary = s.execute(
                    select(pairs, pairs.filter(owned), func.json_group_array(Entity.id).filter(Entity.type == "document"),
                           func.min(Entity.id).filter(composition_page),
                           select(func.json_group_array(Entity.id)).where(
                               Entity.project_id == analysis.project_id, page, Entity.stable_key.startswith("material.")
                           ).correlate(None).scalar_subquery(),
                           func.min(primary_value).filter(composition_page & owned))
                    .select_from(Selection).outerjoin(Entity, (Entity.id == Selection.entity_id)
                                                     & (Entity.project_id == analysis.project_id))
                    .outerjoin(Revision, Revision.id == Selection.entity_revision_id)
                    .outerjoin(Artifact, Artifact.id == Revision.artifact_id)
                    .where(Selection.analysis_set_id == analysis.id)
                ).one()
                self._remember_selection(s, analysis, value, allowed)
                s.info["vks_catalog_documents"] = set(json.loads(documents))
                s.info["vks_catalog_composition"] = composition
                s.info["vks_catalog_roots"] = (analysis.project_id, tuple(json.loads(roots)))
                if composition and isinstance(primary, dict):
                    s.info["vks_primary_composition"] = (analysis.project_id, composition, primary)
            else:
                value = s.scalar(select(pairs).where(Selection.analysis_set_id == analysis.id))
            choices = json.loads(value or "{}")
            maps[analysis.id] = choices
            return dict(choices), None
        return dict(
            s.execute(
                select(Selection.entity_id, Selection.entity_revision_id).where(
                    Selection.analysis_set_id == analysis.id
                )
            ).all()
        ), None

    def prototype_artifact_visible(self, s, actor, artifact, can_edit):
        """A raw manifest needs a readable version containing every unfiltered anchor."""
        pid = artifact.project_id
        pages = defaultdict(set)
        action_pages = {}
        for revision, entity in s.execute(
            select(Revision, Entity)
            .join(Entity, Entity.id == Revision.entity_id)
            .where(Revision.artifact_id == artifact.id, Revision.project_id == pid, Entity.type == "page")
        ):
            manifest = revision.metadata_json.get("prototype_manifest")
            if not manifest:
                continue
            pages[entity.id].add(revision.id)
            for state in manifest["states"]:
                if "surface" in state and not prototype_surface(s, pid, artifact.id, state):
                    return False
                for anchor in state["anchors"]:
                    action_pages[anchor["actionKey"]] = entity.stable_key
        if not pages:
            return "prototype_surface_artifact_ids" not in artifact.metadata_json
        action_ids = {}
        for batch in chunks(action_pages):
            action_ids.update(
                s.execute(
                    select(Entity.stable_key, Entity.id).where(
                        Entity.project_id == pid, Entity.type == "action", Entity.stable_key.in_(batch)
                    )
                ).all()
            )
        if action_ids.keys() != action_pages.keys():
            return False

        def action_visible(key, choices):
            rid = choices.get(action_ids[key])
            revision = s.get(Revision, rid) if rid else None
            return (
                revision
                and revision.entity_id == action_ids[key]
                and revision.metadata_json.get("prototype_action")
                and revision.metadata_json.get("page_key") == action_pages[key]
                and revision.metadata_json.get("status") != "removed"
                and self.service._visible_revision(s, actor, pid, revision)
            )

        candidates = set()
        for batch in chunks(next(iter(pages.values()))):
            candidates.update(
                s.scalars(select(Selection.analysis_set_id).where(Selection.entity_revision_id.in_(batch)))
            )
        for aid in candidates:
            analysis = s.get(Analysis, aid)
            if not analysis or analysis.project_id != pid:
                continue
            release = s.scalar(select(Release).where(Release.analysis_set_id == aid, Release.project_id == pid))
            if not release and not can_edit:
                continue
            choices, _ = self.selections(s, analysis, release)
            if all(choices.get(eid) in revisions for eid, revisions in pages.items()) and all(
                action_visible(key, choices) for key in action_ids
            ):
                return True
        return False

    def permissions(self, s, actor, pid):
        return (self.service._can(s, actor, pid, "source:read"), self.service._can(s, actor, pid, "trace:read"))

    @staticmethod
    def policy_visible(kind, sensitivity, metadata, source_allowed, trace_allowed, entity_type=None):
        from .service import SOURCE_TYPES

        metadata = metadata or {}
        return (
            source_allowed
            or not (
                entity_type in SOURCE_TYPES
                or kind == "source"
                or sensitivity == "confidential"
                or metadata.get("requires_source_read")
            )
        ) and (trace_allowed or not (kind in ("trace", "capture") or metadata.get("requires_trace_read")))

    @staticmethod
    def _owned_revisions(pid):
        return (
            select(Revision.id, Revision.entity_id)
            .join(Entity, Revision.entity_id == Entity.id)
            .outerjoin(Artifact, Revision.artifact_id == Artifact.id)
            .where(Revision.project_id == pid, Entity.project_id == pid,
                   or_(Revision.artifact_id.is_(None), Artifact.project_id == pid))
        )

    def inspection_history(self, s, actor, pid, ids):
        """Read the projected source identity and text, without hydrating sidecars."""
        if not (s.info.get("vks_inspection_batch") and s.info.get("vks_read_only")
                and s.bind.dialect.name == "sqlite" and all(self.permissions(s, actor, pid))):
            return self.revision_rows(s, ids)
        query = self._owned_revisions(pid).add_columns(
            Revision.name, Revision.artifact_id, Revision.inline_content, Revision.external_content_hash,
        )
        return [
            InspectionRevision(rid, eid, name, artifact, {}, content, external, s)
            for batch in lookup_batches(s, ids)
            for rid, eid, name, artifact, content, external in s.execute(
                query.where(Revision.id.in_(batch)).execution_options(yield_per=64)
            )
        ]

    def inspection_rows(self, s, actor, pid, selections, *, documents_only=False):
        """Read just the selected text corpus. Restricted scopes use the policy reader."""
        from types import SimpleNamespace

        if not (s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite"
                and all(self.permissions(s, actor, pid))):
            return None
        corpus = s.info.get("vks_corpus_rows")
        if corpus and not documents_only and pid == corpus[0] and selections == corpus[1]:
            return [corpus[2][eid] for eid in selections if eid in corpus[2]]
        query = self._owned_revisions(pid).add_columns(
            Entity.type, Entity.stable_key, Revision.name, Revision.artifact_id,
            Revision.metadata_json["status"].as_string(), Revision.metadata_json["document_key"].as_string(),
            case((Entity.type == "document", Revision.metadata_json["section_revision_ids"])),
            case((Entity.type == "document", Revision.metadata_json["section_count"].as_integer())),
            case((Entity.type == "section", Revision.inline_content), else_=""), Revision.external_content_hash,
        ).where(Entity.type.in_(("document", "section")))
        if documents_only:
            query = query.where(Entity.type == "document").add_columns(
                Revision.metadata_json["material_path"].as_string(),
                Revision.metadata_json["material_purpose"].as_string(),
                Revision.locator["relative_path"].as_string(),
            )
        result = {}
        for batch in lookup_batches(s, selections.values(), limit=20000):
            rows = s.execute(query.where(revision_batch_filter(s, batch)).execution_options(yield_per=128))
            for rid, eid, kind, key, name, artifact, status, doc_key, members, count, inline, external, *paths in rows:
                if selections.get(eid) != rid or (not documents_only and status == "removed"):
                    continue
                if kind == "document" and members is None:
                    return None
                metadata = ({"document_key": doc_key} if kind == "section" else
                            {"section_revision_ids": members, "section_count": count})
                if documents_only:
                    metadata.update(material_path=paths[0], material_purpose=paths[1])
                    revision = SimpleNamespace(id=rid, entity_id=eid, name=name, artifact_id=artifact,
                                               metadata_json=metadata, locator={"relative_path": paths[2]})
                else:
                    revision = InspectionRevision(rid, eid, name, artifact, metadata, inline, external, s)
                entity = SimpleNamespace(id=eid, project_id=pid, type=kind, stable_key=key)
                result[eid] = entity, revision
        return [result[eid] for eid in selections if eid in result]

    def visible_ids(self, s, actor, pid, selections, *, scope=None):
        source, trace = self.permissions(s, actor, pid)
        if s.info.get("vks_read_only") and not (source and trace):
            artifact_ids = set()
            for batch in lookup_batches(s, selections.values()):
                artifact_ids.update(s.scalars(select(Revision.artifact_id).where(
                    Revision.id.in_(batch), Revision.project_id == pid, Revision.artifact_id.is_not(None),
                )))
            self._preload_policy_records(s, pid, artifact_ids)
        visible = {}
        policies = {}
        prototype_pages, prototype_actions = set(), {}
        ownership = self._owned_revisions(pid)
        for batch in lookup_batches(s, selections.values(), limit=20000):
            query = ownership.where(Revision.id.in_(batch))
            if source and trace:
                for rid, eid in s.execute(query):
                    if selections.get(eid) == rid:
                        visible[eid] = rid
                continue
            rows = s.execute(query.add_columns(
                Entity.type, Entity.stable_key, Artifact,
                case((Entity.type.in_(("scenario", "page", "action")), Revision.metadata_json)),
            ))
            for rid, eid, kind, key, artifact, revision_metadata in rows:
                if selections.get(eid) != rid:
                    continue
                art_kind = artifact.kind if artifact else None
                sensitivity = artifact.sensitivity if artifact else None
                metadata = {}
                if artifact:
                    if artifact.id not in policies:
                        policies[artifact.id] = artifact_policy(s, artifact)
                    metadata = policies[artifact.id]
                if kind == "scenario" and scenario_trace_required(revision_metadata):
                    metadata = dict(
                        metadata or {},
                        requires_trace_read=True,
                        requires_source_read=scenario_source_required(s, pid, revision_metadata),
                    )
                if self.policy_visible(art_kind, sensitivity, metadata, source, trace, kind):
                    visible[eid] = rid
                    if kind == "page" and revision_metadata.get("prototype_manifest"):
                        prototype_pages.add(key)
                    if kind == "action" and revision_metadata.get("prototype_action"):
                        prototype_actions[eid] = revision_metadata.get("page_key")
        if scope is not None:
            for batch in chunks({key for key in prototype_actions.values() if key} - prototype_pages):
                pages = s.execute(
                    select(Entity.id, Entity.stable_key).where(
                        Entity.project_id == pid, Entity.type == "page", Entity.stable_key.in_(batch)
                    )
                )
                for eid, key in pages:
                    page = s.get(Revision, scope[eid]) if eid in scope else None
                    if (
                        page
                        and page.metadata_json.get("prototype_manifest")
                        and self.service._visible_revision(s, actor, pid, page)
                    ):
                        prototype_pages.add(key)
        for eid, key in prototype_actions.items():
            if key not in prototype_pages:
                del visible[eid]
        return visible

    def visible_evidence(self, s, actor, pid, aid, ids=None):
        source, trace = self.permissions(s, actor, pid)
        if source and trace:
            query = select(Evidence.id).where(Evidence.project_id == pid, Evidence.analysis_set_id == aid)
            if ids is None or len(ids) >= 500:
                found = set(s.scalars(query))
                return found if ids is None else found & set(ids)
            found = set()
            for batch in chunks(ids):
                found.update(s.scalars(query.where(Evidence.id.in_(batch))))
            return found
        visible = set()
        batches = chunks(ids) if ids is not None else [None]
        for batch in batches:
            query = (
                select(
                    Evidence.id,
                    Artifact.kind,
                    Artifact.sensitivity,
                    Artifact.metadata_json,
                    Artifact.id,
                    Artifact.relative_path,
                )
                .join(Artifact, Artifact.id == Evidence.artifact_id)
                .where(Evidence.project_id == pid, Evidence.analysis_set_id == aid)
            )
            if batch is not None:
                query = query.where(Evidence.id.in_(batch))
            for eid, kind, sensitivity, metadata, artifact_id, path in s.execute(query):
                if (
                    path.startswith("documents/generated-")
                    or kind == "markdown"
                    and path.startswith("documents/")
                    or metadata.get("original_artifact_id")
                    or "input_revision_provenance" in metadata
                    or metadata.get("prototype_surface_artifact_ids")
                    or metadata.get("prototype_input_artifact_ids")
                ):
                    metadata = artifact_policy(s, s.get(Artifact, artifact_id))
                if self.policy_visible(kind, sensitivity, metadata, source, trace):
                    visible.add(eid)
        return visible

    def preload_document_bodies(self, s, revisions):
        revisions = list(revisions)
        retained = s.info.setdefault("vks_prefetched", {})
        deferred = [row.id for row in revisions if not row.external_content_hash and
                    not isinstance(row, InspectionRevision) and "inline_content" in inspect(row).unloaded]
        if deferred and s.info.get("vks_catalog_only") and len(revisions) <= 500:
            # Hydrate only the native documents, not every document in the directory.
            from sqlalchemy.orm.attributes import set_committed_value

            pending = {r.id: r for r in revisions}
            for rid, content, descriptor in s.execute(
                select(Revision.id, Revision.inline_content, ObjectCatalog)
                .select_from(Revision).outerjoin(ObjectCatalog, ObjectCatalog.hash == Revision.external_content_hash)
                .where(Revision.id.in_(pending.keys())).execution_options(yield_per=32)
            ):
                if descriptor:
                    retained[(ObjectCatalog, descriptor.hash)] = descriptor
                if not pending[rid].external_content_hash:
                    set_committed_value(pending[rid], "inline_content", content)
            return
        for batch in chunks(deferred):
            s.scalars(select(Revision).options(undefer(Revision.inline_content)).where(Revision.id.in_(batch))).all()
        keys = {
            row.external_content_hash for row in revisions
            if row.external_content_hash and (ObjectCatalog, row.external_content_hash) not in retained
        }
        for batch in chunks(keys):
            for row in s.scalars(select(ObjectCatalog).where(ObjectCatalog.hash.in_(batch))):
                retained[(ObjectCatalog, row.hash)] = row

    def preload(self, s, revisions=(), evidence=()):
        revisions = list(revisions)
        evidence = list(evidence)
        retained = s.info.setdefault("vks_prefetched", {})
        # Keep actual rows alive for this transaction. SQLAlchemy's identity
        # map is weak: dropping the last local reference caused repeated loads
        # of the same chapter in policy/citation checks.
        retained.update({(Revision, row.id): row for row in revisions if isinstance(row, Revision)})
        entities = {r.entity_id for r in revisions}
        artifacts = {r.artifact_id for r in revisions if r.artifact_id} | {e.artifact_id for e in evidence}
        for model, ids in ((Entity, entities), (Artifact, artifacts)):
            retained.update({(model, key): row for key in ids
                             if (row := s.identity_map.get((model, (key,), None))) is not None})
            missing = [key for key in ids if (model, key) not in retained]
            for batch in lookup_batches(s, missing):
                for row in s.scalars(select(model).where(model.id.in_(batch))):
                    retained[(model, row.id)] = row

        # These full-source readers still validate each direct artifact. If
        # provenance is needed later, the policy reader resolves it on demand.
        if s.info.get("vks_read_only") and s.info.get("vks_skip_provenance_prefetch"):
            return

        # Policy provenance frequently points every document at the same raw
        # upload. Keep that bounded closure alive in this transaction instead
        # of issuing one weak-identity-map lookup for every artifact policy.
        frontier = [retained[(Artifact, aid)] for aid in artifacts if (Artifact, aid) in retained]
        for _ in range(64):
            dependencies = set()
            for artifact in frontier:
                metadata = artifact.metadata_json or {}
                for name in (
                    "prototype_input_artifact_ids",
                    "prototype_surface_artifact_ids",
                    "journey_input_artifacts",
                ):
                    dependencies.update(
                        v
                        for v in (metadata.get(name) if isinstance(metadata.get(name), list) else [])
                        if isinstance(v, str)
                    )
                for name in ("input_provenance", "input_revision_provenance"):
                    dependencies.update(
                        v["artifact_id"]
                        for v in (metadata.get(name) if isinstance(metadata.get(name), list) else [])
                        if isinstance(v, dict) and isinstance(v.get("artifact_id"), str)
                    )
                original = metadata.get("original_artifact_id")
                if isinstance(original, str):
                    dependencies.add(original)
            missing = [aid for aid in dependencies if (Artifact, aid) not in retained]
            if not missing or len(missing) > 5000:
                break
            frontier = []
            for batch in lookup_batches(s, missing):
                for artifact in s.scalars(select(Artifact).where(Artifact.id.in_(batch))):
                    retained[(Artifact, artifact.id)] = artifact
                    frontier.append(artifact)
            if not frontier:
                break

    @staticmethod
    def preload_reference_metadata(s, revisions):
        """Hydrate complete metadata for embed/receipt checks, including declarations."""
        if not (s.info.get("vks_graph_read_facts") and s.info.get("vks_read_only")):
            return
        deferred = {row.id for row in revisions if isinstance(row, Revision) and "metadata_json" not in vars(row)}
        for batch in lookup_batches(s, deferred):
            s.scalars(select(Revision).where(Revision.id.in_(batch)).options(load_only(Revision.metadata_json))).all()

    def revision_rows(self, s, ids, *, metadata_only=False, joined=False, graph_documents=False):
        ids = list(dict.fromkeys(ids))
        retained = s.info.get("vks_prefetched", {})
        known = {rid: row for rid in ids if isinstance(
            row := s.identity_map.get((Revision, (rid,), None)) or retained.get((Revision, rid)), Revision
        )}
        rows = list(known.values())
        batch_projection = joined or s.info.get("vks_read_batch") or s.info.get("vks_completion_batch")
        options = (defer(Revision.inline_content),) if metadata_only else ()
        facts = s.info.get("vks_graph_read_facts")
        graph_batch = facts and facts.releases and s.info.get("vks_read_only")
        structure = graph_documents and graph_batch and s.bind.dialect.name == "sqlite"
        if structure or (metadata_only and s.info.get("vks_catalog_only")) or (
            s.info.get("vks_inspection_batch") and s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite"
        ):
            from sqlalchemy import type_coerce
            from sqlalchemy.orm import with_expression

            # Reference sidecars belong to detail/edge reads. They may dwarf
            # the combined titles, paths and section membership of a package.
            meta = Revision.metadata_json
            slim = type_coerce(func.json_remove(meta, "$.reference_sidecar", "$.reference_native_anchors"), meta.type)
            if structure:
                options += (defer(meta), with_expression(Revision._graph_structure, slim))
            else:
                options += (with_expression(meta, slim),)
        for batch in lookup_batches(s, (rid for rid in ids if rid not in known)):
            if batch_projection:
                query = (
                    select(Revision, Entity)
                    .outerjoin(Entity, Entity.id == Revision.entity_id)
                    .where(Revision.id.in_(batch))
                    .options(*options)
                )
                # Large graph batches contain many chapters of the same
                # artifact. Let preload fetch each artifact once in that case.
                if graph_batch and (len(batch) > 500 or structure):
                    if not structure:
                        query = query.options(defer(Revision.locator))
                else:
                    query = query.add_columns(Artifact).outerjoin(Artifact, Artifact.id == Revision.artifact_id)
                    if graph_batch:
                        query = (query.add_columns(ObjectCatalog)
                                 .outerjoin(ObjectCatalog, ObjectCatalog.hash == Revision.external_content_hash))
                retained = s.info.setdefault("vks_prefetched", {})
                if graph_batch:
                    query = query.execution_options(yield_per=64)
                elif metadata_only:
                    # Repeated joined artifact JSON can dominate memory on a large reference frontier.
                    query = query.execution_options(yield_per=32)
                for revision, entity, *related in s.execute(query):
                    rows.append(revision)
                    if entity:
                        retained[(Entity, entity.id)] = entity
                    if related and (artifact := related[0]):
                        retained[(Artifact, artifact.id)] = artifact
                    if len(related) > 1 and (descriptor := related[1]):
                        retained[(ObjectCatalog, descriptor.hash)] = descriptor
            else:
                rows.extend(s.scalars(select(Revision).where(Revision.id.in_(batch)).options(*options)))
        self.preload(s, rows)
        return rows

    def edge_rows(self, s, aid, index, frontier=None, selected=None, *, outgoing=False):
        if index:
            output = []
            if selected is not None:
                for source in selected:
                    targets = index.outgoing.get(source, {})
                    candidates = targets.keys() & selected
                    for target in candidates:
                        output.extend(targets[target])
            else:
                seen = set()
                directions = (index.outgoing,) if outgoing else (index.outgoing, index.incoming)
                for node in frontier:
                    for direction in directions:
                        for rows in direction.get(node, {}).values():
                            for row in rows:
                                if row["id"] not in seen:
                                    seen.add(row["id"])
                                    output.append(row)
            # Callers may add display names or project permitted evidence fields. Never hand out
            # the shared immutable release fact dictionaries themselves.
            return [dict(row, evidence_ids=list(row["evidence_ids"])) for row in output]
        query = select(Relation).where(Relation.analysis_set_id == aid)
        if selected is not None:
            if len(selected) <= 400:
                query = query.where(Relation.from_revision_id.in_(selected), Relation.to_revision_id.in_(selected))
            else:
                # SQLite and PostgreSQL both bound bind parameters. A whole-workspace
                # selection is already materialized and can filter the scoped relation scan.
                return [
                    self.service.relation_dto(row)
                    for row in s.scalars(query)
                    if row.from_revision_id in selected and row.to_revision_id in selected
                ]
        elif frontier is not None:
            starts = Relation.from_revision_id.in_(frontier)
            query = query.where(starts if outgoing else or_(starts, Relation.to_revision_id.in_(frontier)))
        return [self.service.relation_dto(row) for row in s.scalars(query)]

    def _visible_relation_ids(self, s, pid, aid, ids, source_allowed, trace_allowed):
        ids = set(ids)
        if source_allowed and trace_allowed:
            return ids
        # Only the current source policy is mutable for a frozen relation. Read
        # its narrow fields from the project and analysis that own the edge.
        cache = s.info.setdefault("vks_relation_visibility", {}).setdefault(
            (pid, aid, source_allowed, trace_allowed), {}
        )
        missing = ids - cache.keys()
        prefix = LEGACY_MODEL_RELATION_PREFIX
        for batch in chunks(missing):
            query = select(
                Relation.id,
                Relation.metadata_json["model_provenance_artifact_ids"],
                Relation.metadata_json["generation_kind"].as_string(),
                func.substr(Relation.reason, 1, len(prefix)) == prefix,
            ).where(Relation.project_id == pid, Relation.analysis_set_id == aid, Relation.id.in_(batch))
            rows = list(s.execute(query))
            self._preload_policy_records(s, pid, {
                artifact_id for _, provenance, _, _ in rows for artifact_id in (provenance or ())
                if isinstance(artifact_id, str)
            })
            cache.update(dict.fromkeys(batch, False))
            for key, provenance, generation_kind, legacy_model in rows:
                policy = _relation_policy(s, pid, provenance, generation_kind == "model" or legacy_model)
                cache[key] = self.policy_visible("knowledge", "internal", policy, source_allowed, trace_allowed)
        return {key for key in ids if cache[key]}

    @staticmethod
    def _preload_policy_records(s, pid, artifact_ids):
        from .knowledge import SourceSnapshot

        records = s.info.setdefault("vks_relation_policy_records", {})
        graph_read = s.info.get("vks_read_only") and s.info.get("vks_graph_read_facts")
        pending = {Artifact: artifact_ids}
        # Explicit dependencies may be shared across related and selected revisions.
        # Leave legacy snapshot-based discovery to the same policy evaluator.
        for _ in range(64):
            following = defaultdict(set)
            for model, keys in pending.items():
                missing = {key for key in keys if isinstance(key, str) and (pid, model, key) not in records}
                for batch in chunks(missing):
                    records.update({(pid, model, key): None for key in batch})
                    query = select(model).where(model.id.in_(batch))
                    if model is Revision:
                        # Preload quote identity in graph reads. Provenance
                        # checks use the artifact, while scenario policy can
                        # still fetch the original metadata on demand.
                        extra = (
                            (Revision.name, Revision.semantic_content_sha256, Revision.external_content_hash)
                            if graph_read else (Revision.metadata_json,)
                        )
                        query = query.options(load_only(
                            Revision.id, Revision.project_id, Revision.entity_id, Revision.artifact_id,
                            Revision.content_sha256, *extra,
                        ))
                    rows = s.scalars(query)
                    for row in rows:
                        records[(pid, model, row.id)] = row
                        if model is Revision:
                            following[Entity].add(row.entity_id)
                            following[Artifact].add(row.artifact_id)
                        if model is not Artifact:
                            continue
                        metadata = row.metadata_json or {}
                        # Resolve the raw legacy snapshot rows together. The
                        # policy evaluator still checks ownership, type and
                        # provenance for each artifact in its own traversal.
                        if (graph_read and row.project_id == pid and row.kind == "markdown"
                                and row.relative_path.startswith("documents/")
                                and not metadata.get("prototype_input_artifact_ids")):
                            following[SourceSnapshot].add(row.snapshot_id)
                        for field in ("prototype_surface_artifact_ids", "prototype_input_artifact_ids",
                                      "journey_input_artifacts", "journey_capture_artifacts"):
                            keys = metadata.get(field)
                            if isinstance(keys, list):
                                following[Artifact].update(key for key in keys if isinstance(key, str))
                        if isinstance(original := metadata.get("original_artifact_id"), str):
                            following[Artifact].add(original)
                        if isinstance(revisions := metadata.get("journey_binding_revisions"), list):
                            following[Revision].update(key for key in revisions if isinstance(key, str))
                        for field, dependent, identifier in (
                            ("input_provenance", Evidence, "evidence_id"),
                            ("input_revision_provenance", Revision, "revision_id"),
                        ):
                            if isinstance(entries := metadata.get(field), list):
                                for entry in entries:
                                    if isinstance(entry, dict):
                                        if isinstance(key := entry.get("artifact_id"), str):
                                            following[Artifact].add(key)
                                        if isinstance(key := entry.get(identifier), str):
                                            following[dependent].add(key)
            if not following:
                break
            pending = following

    def _graph_candidates(self, s, pid, aid, index, frontier, selected, allowed, valid_evidence,
                          relation_types, explanation_policy):
        """Group admissible edge IDs by unselected neighbor, in revision ID order."""
        if index:
            neighbors = index.neighbors_by_policy[explanation_policy]
            adjacent = merge(*(zip(neighbors.get(node, ()), repeat(node)) for node in frontier))

            def incident_edges(nodes, neighbor):
                for node in nodes:
                    for row in chain(index.outgoing.get(node, {}).get(neighbor, ()),
                                     index.incoming.get(node, {}).get(neighbor, ())):
                        if ((not relation_types or row["relation_type"] in relation_types)
                            and (explanation_policy is None or explanation_relation(row, explanation_policy))
                            and any(eid in valid_evidence for eid in row["evidence_ids"])):
                            yield row["id"]

            for neighbor, pairs in groupby(adjacent, itemgetter(0)):
                if neighbor in allowed and neighbor not in selected:
                    yield neighbor, incident_edges(tuple(node for _, node in pairs), neighbor)
            return

        starts, ends = Relation.from_revision_id.in_(frontier), Relation.to_revision_id.in_(frontier)
        neighbor_id = case((starts, Relation.to_revision_id), else_=Relation.from_revision_id).label("neighbor_id")
        query = select(neighbor_id, Relation.id, Relation.evidence_ids).where(
            Relation.project_id == pid,
            Relation.analysis_set_id == aid,
            or_(starts & Relation.to_revision_id.not_in(selected), ends & Relation.from_revision_id.not_in(selected)),
        )
        if relation_types:
            query = query.where(Relation.relation_type.in_(relation_types))
        if explanation_policy is not None:
            query = query.where(Relation.excluded.is_(False))
            if explanation_policy == "valid":
                query = query.where(Relation.validity_status == "valid")
            elif explanation_policy == "outdated":
                query = query.where(Relation.validity_status != "valid")
        collation = "C" if s.bind.dialect.name == "postgresql" else "BINARY"
        rows = s.execute(query.order_by(neighbor_id.collate(collation)), execution_options={"yield_per": 128})
        with closing(rows):
            for neighbor, group in groupby(rows, itemgetter(0)):
                if neighbor in allowed:
                    candidates = (key for _, key, evidence in group if any(eid in valid_evidence for eid in evidence))
                    yield neighbor, iter(tuple(candidates))

    def _eligible_neighbors(self, candidates, wanted, visible=None):
        if visible is None:
            for neighbor, edge_ids in candidates:
                if next(edge_ids, None) is not None:
                    yield neighbor
            return
        def extra_edges(batch, accepted):
            for node, rows in batch:
                if len(accepted) >= wanted and node >= sorted(accepted)[wanted - 1]:
                    break
                while node not in accepted and (key := next(rows, None)) is not None:
                    yield node, key

        # Try the first eligible edge from each neighbor together. A neighbor
        # with parallel edges needs a second check only if its first was hidden.
        for batch in batched(candidates, min(max(wanted, 16), 128)):
            first_edges = {node: key for node, rows in batch if (key := next(rows, None)) is not None}
            permitted = visible(first_edges.values())
            accepted = {node for node, key in first_edges.items() if key in permitted}

            for alternatives in batched(extra_edges(batch, accepted), 500):
                permitted = visible(key for node, key in alternatives if node not in accepted)
                accepted.update(node for node, key in alternatives if key in permitted)
            yield from (node for node, _ in batch if node in accepted)
            wanted -= len(accepted)
            if wanted <= 0:
                break

    def _graph(
        self,
        s,
        actor,
        pid,
        eid,
        analysis_set_id,
        release_id,
        depth,
        max_nodes,
        relation_types,
        extended,
        explanation_policy=None,
    ):
        from .service import DomainError

        if not 1 <= depth <= 3 or not 1 <= max_nodes <= 200:
            raise DomainError("VKS_INVALID_INPUT", "图谱深度须为 1–3，节点上限为 200")
        analysis, release = self.baseline(s, actor, pid, analysis_set_id, release_id)
        choices, index = self.selections(s, analysis, release)
        visible = self.visible_ids(s, actor, pid, choices)
        seed = visible.get(eid) or (eid if eid in visible.values() else None)
        if not seed:
            raise DomainError("VKS_NOT_FOUND", "未找到当前版本实体", 404)
        allowed = set(visible.values())
        valid_evidence = self.visible_evidence(s, actor, pid, analysis.id, index.evidence_ids if index else None)
        selected = {seed}
        frontier = {seed}
        truncated = False
        source_allowed, trace_allowed = self.permissions(s, actor, pid)

        def usable(row):
            return (
                (not relation_types or row["relation_type"] in relation_types)
                and (explanation_policy is None or explanation_relation(row, explanation_policy))
                and relation_is_visible(row, allowed, valid_evidence)
            )

        for _ in range(depth):
            available = max_nodes - len(selected)
            candidates = self._graph_candidates(
                s, pid, analysis.id, index, frontier, selected, allowed, valid_evidence, relation_types, explanation_policy
            )
            with closing(candidates):
                permitted = None
                if not (source_allowed and trace_allowed):
                    permitted = lambda ids: self._visible_relation_ids(
                        s, pid, analysis.id, ids, source_allowed, trace_allowed
                    )
                neighbors = next(batched(self._eligible_neighbors(candidates, available + 1, permitted), available + 1), ())
            frontier = set(neighbors[:available])
            selected.update(frontier)
            if len(neighbors) > available:
                truncated = True
            if truncated or not frontier:
                break
        rows = self.revision_rows(s, selected)
        nodes = project_prototype_metadata(s, pid, [self.service.entity_dto(s, row, True) for row in rows])
        nodes.sort(key=lambda row: row["entity_revision_id"])
        if not extended:
            nodes = [{key: node[key] for key in PUBLIC_FIELDS} for node in nodes]
        candidates = [row for row in self.edge_rows(s, analysis.id, index, selected=selected) if usable(row)]
        permitted = self._visible_relation_ids(
            s, pid, analysis.id, [row["id"] for row in candidates], source_allowed, trace_allowed
        )
        edges = [
            dict(row, evidence_ids=[e for e in row["evidence_ids"] if e in valid_evidence])
            for row in candidates if row["id"] in permitted
        ]
        edges.sort(key=lambda row: row["id"])
        return {"nodes": nodes, "edges": edges, "truncated": truncated, "unknowns": list(UNKNOWN)}, analysis, release

    def graph(
        self,
        actor,
        pid,
        eid,
        analysis_set_id=None,
        release_id=None,
        depth=2,
        max_nodes=50,
        relation_types=None,
        extended=False,
    ):
        with self.db() as s:
            return self._graph(
                s, actor, pid, eid, analysis_set_id, release_id, depth, max_nodes, relation_types, extended
            )[0]

    def action_context(
        self, actor, pid, eid, analysis_set_id=None, release_id=None, depth=2, max_nodes=50, relation_policy="valid"
    ):
        from collections import deque

        from .service import DomainError, sha
        from .workbench_v2 import KNOWLEDGE_TYPES, TECHNICAL_TYPES, technical_adjacency

        with self.db() as s:
            if relation_policy not in ("valid", "outdated", "all"):
                raise DomainError("VKS_INVALID_INPUT", "讲解关系策略无效")
            graph, analysis, release = self._graph(
                s,
                actor,
                pid,
                eid,
                analysis_set_id,
                release_id,
                depth,
                max_nodes,
                TECHNICAL_TYPES,
                True,
                relation_policy,
            )
            action = next(
                (node for node in graph["nodes"] if node["entity_id"] == eid and node["type"] == "action"), None
            )
            if not action:
                raise DomainError("VKS_NOT_FOUND", "未找到当前版本操作", 404)
            seed = action["entity_revision_id"]
            nodes, adjacent = technical_adjacency(graph)
            reached, included, frontier = {seed}, set(), deque([(seed, 0)])
            while frontier:
                current, distance = frontier.popleft()
                if current != seed and nodes[current]["type"] in ("document", "section"):
                    continue
                if distance >= depth:
                    if any(target not in reached for target, _ in adjacent[current]):
                        graph["truncated"] = True
                    continue
                for target, edge in adjacent[current]:
                    if nodes[target]["type"] not in KNOWLEDGE_TYPES:
                        continue
                    included.add(edge["id"])
                    if target not in reached:
                        reached.add(target)
                        frontier.append((target, distance + 1))
            graph["nodes"] = [row for row in graph["nodes"] if row["entity_revision_id"] in reached]
            graph["edges"] = [row for row in graph["edges"] if row["id"] in included]
            graph["unknowns"].append("只沿技术关系方向展开，排除结构成员边；共享文档不串联其他动作。")
            if graph["truncated"]:
                graph["unknowns"].append(f"技术上下文范围已截断：最多{depth}跳、{max_nodes}节点；未返回部分未知。")
            evidence_ids = {eid for row in graph["edges"] for eid in row["evidence_ids"]}
            evidence = []
            for batch in chunks(evidence_ids):
                evidence.extend(
                    self.service.evidence_dto(row) for row in s.scalars(select(Evidence).where(Evidence.id.in_(batch)))
                )
            public = lambda node: {key: node[key] for key in PUBLIC_FIELDS}
            apis = []
            for node in graph["nodes"]:
                if node["type"] != "api":
                    continue
                metadata = node["metadata"]
                apis.append(
                    {
                        "entity_revision_id": node["entity_revision_id"],
                        "service_key": metadata.get("service_key", "demo"),
                        "method": metadata.get("method", "GET"),
                        "normalized_route": metadata.get(
                            "normalized_route", metadata.get("path", metadata.get("route", "/"))
                        ),
                        "condition_fingerprint": metadata.get("condition_fingerprint", sha("{}")),
                        "resolution_state": metadata.get("resolution_state", "resolved"),
                    }
                )
            result = {
                "project_id": pid,
                "analysis_set_id": analysis.id,
                "baseline_kind": "published" if release else "draft",
                "action": public(action),
                "api_endpoints": apis,
                "entities": [public(node) for node in graph["nodes"]],
                "relations": graph["edges"],
                "evidence": evidence,
                "unknowns": graph["unknowns"],
                "runtime_alignment": analysis.runtime_alignment,
            }
            if release:
                result["release_id"] = release.id
            return result

    def selection_workspace(self, actor, pid, analysis_set_id=None, release_id=None):
        with self.db() as s:
            analysis, release = self.baseline(s, actor, pid, analysis_set_id, release_id)
            choices, _ = self.selections(s, analysis, release)
            visible = self.visible_ids(s, actor, pid, choices)
            revisions = self.revision_rows(s, visible.values())
            return {
                "entities": project_prototype_metadata(
                    s, pid, [self.service.entity_dto(s, row, True) for row in revisions]
                ),
                "sources": self.service._visible_sources(s, actor, pid, analysis.sources) if analysis else [],
                "selected_analysis_set": self.service.analysis_dto(analysis) if analysis else None,
                "selected_release": self.service.release_dto(release) if release else None,
            }

    @staticmethod
    def _owned_selection(pid):
        return ((Revision.project_id == pid) & (Revision.entity_id == Selection.entity_id)
                & (Entity.project_id == pid)
                & (Revision.artifact_id.is_(None) | (Artifact.project_id == pid)))

    @staticmethod
    def _selection_key(s, analysis):
        from .read_projections import generation

        stamp = generation(s, analysis.project_id, material=True)
        if stamp:
            return [analysis.project_id, analysis.id, analysis.selection_version, stamp, s.info["vks_source_token"]]

    def _remember_selection(self, s, analysis, raw, owned):
        """Persist only a complete, ownership-checked mapping, never an ACL or a filtered view."""
        cache = self.service.projections
        if not cache.enabled or len(raw) > 2 * 1024 * 1024:
            return
        key = self._selection_key(s, analysis)
        if key:
            cache.last_selection = (key, raw, raw if raw == owned else owned)
            if raw == owned:
                from .read_blocks import BlockEncoder

                # The mapping is already JSON. Avoid quoting it as a JSON
                # string a second time and then decoding it twice on restart.
                cache.put("owned-selection-v2", key, BlockEncoder().compress(raw.encode()))

    def _draft_selection(self, s, actor, analysis):
        from .read_projections import owner

        if not self.service or not owner(self.service, actor) or not self.service.projections.enabled:
            return
        cache = self.service.projections
        key = self._selection_key(s, analysis)
        if not key:
            return
        previous, raw, allowed = getattr(cache, "last_selection", (None, None, None))
        if previous != key:
            import zstandard

            packed = cache.get("owned-selection-v2", key, binary=True)
            if not packed:
                return
            try:
                if not 0 < zstandard.frame_content_size(packed) <= 2 * 1024 * 1024:
                    return
                raw = zstandard.decompress(packed).decode()
            except (zstandard.ZstdError, UnicodeError):
                return
            allowed = raw
        if raw == allowed:
            s.info["vks_owned_selection_raw"] = analysis.id, raw
        choices = json.loads(raw)
        if previous != key:
            cache.last_selection = key, raw, allowed
        hints = getattr(cache, "reference_inputs", None)
        if raw == allowed and (not hints or hints[0] != key):
            from .document_references import RESOLVER_VERSION

            saved = cache.get("reference-endpoints", [RESOLVER_VERSION, key])
            if saved:
                fingerprint, exceptions = saved
                hints = key, fingerprint, set(choices.values()).difference(exceptions)
                cache.reference_inputs = hints
        if hints and hints[0] == key and raw == allowed:
            s.info["vks_reference_inputs"] = analysis.id, hints[1], hints[2]
        s.info.setdefault("vks_selection_maps", {})[analysis.id] = choices
        return dict(choices), dict(choices) if raw == allowed else json.loads(allowed)

    def _selected_visibility(self, s, actor, pid, analysis, release):
        if (analysis and not release and s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite"
                and all(self.permissions(s, actor, pid))):
            # Keep the entire selection for baseline checks, even when a selected
            # revision has an invalid owner. Only the verified subset may be read.
            if pair := self._draft_selection(s, actor, analysis):
                return pair[0], None, pair[1]
            owned = self._owned_selection(pid)
            pairs = func.json_group_object(Selection.entity_id, Selection.entity_revision_id)
            raw, allowed = s.execute(
                select(pairs, pairs.filter(owned)).select_from(Selection)
                .outerjoin(Revision, Revision.id == Selection.entity_revision_id)
                .outerjoin(Entity, Entity.id == Revision.entity_id)
                .outerjoin(Artifact, Artifact.id == Revision.artifact_id)
                .where(Selection.analysis_set_id == analysis.id)
            ).one()
            from .read_projections import owner

            if owner(self.service, actor):
                self._remember_selection(s, analysis, raw, allowed)
            if raw == allowed:
                s.info["vks_owned_selection_raw"] = analysis.id, raw
            choices = json.loads(raw)
            s.info.setdefault("vks_selection_maps", {})[analysis.id] = choices
            return dict(choices), None, (dict(choices) if raw == allowed else json.loads(allowed))
        choices, index = self.selections(s, analysis, release)
        return choices, index, self.visible_ids(s, actor, pid, choices)

    def _search_context(self, s, actor, pid, payload):
        from .knowledge import SourceConnector, SourceSnapshot
        from .modules import BusinessModule, ModuleConnector, ModuleEntity, ModuleSource
        from .service import DomainError

        # Search also traverses references, so load the frozen index along with the selected revisions.
        analysis, release = self.baseline(
            s, actor, pid, payload.get("analysis_set_id"), payload.get("release_id"), versioned=True,
        )
        choices, index, visible = self._selected_visibility(s, actor, pid, analysis, release)
        visible_endpoints = set(visible.values())
        if payload.get("module_id"):
            module = s.get(BusinessModule, payload["module_id"])
            if not module or module.project_id != pid:
                raise DomainError("VKS_NOT_FOUND", "未找到业务模块", 404)
            mids = {module.id}
            frontier = set(mids)
            while frontier and payload.get("include_descendants", True):
                children = (
                    set(
                        s.scalars(
                            select(BusinessModule.id).where(
                                BusinessModule.project_id == pid, BusinessModule.parent_id.in_(frontier)
                            )
                        )
                    )
                    - mids
                )
                mids.update(children)
                frontier = children
            allowed = set(s.scalars(select(ModuleEntity.entity_id).where(ModuleEntity.module_id.in_(mids))))
            snapshots = set(
                s.scalars(select(ModuleSource.source_snapshot_id).where(ModuleSource.module_id.in_(mids)))
            )
            connectors = list(
                s.scalars(
                    select(SourceConnector.key)
                    .join(ModuleConnector, ModuleConnector.connector_id == SourceConnector.id)
                    .where(ModuleConnector.module_id.in_(mids), SourceConnector.project_id == pid)
                )
            )
            if connectors:
                snapshots.update(
                    s.scalars(
                        select(SourceSnapshot.id).where(
                            SourceSnapshot.project_id == pid, SourceSnapshot.source_key.in_(connectors)
                        )
                    )
                )
            if snapshots:
                for batch in lookup_batches(s, visible.values()):
                    allowed.update(
                        s.scalars(
                            select(Revision.entity_id)
                            .join(Artifact, Revision.artifact_id == Artifact.id)
                            .where(Revision.id.in_(batch), Artifact.snapshot_id.in_(snapshots))
                        )
                    )
            visible = {eid: rid for eid, rid in visible.items() if eid in allowed}
        return analysis, release, choices, index, visible, visible_endpoints

    def _search_rows(self, s, pid, visible, payload, query=None, *, check=None):
        from sqlalchemy import case

        from .knowledge import SourceSnapshot

        content_column = (
            Revision.inline_content
            if query is not None
            else case((Entity.type == "document", ""), else_=Revision.inline_content)
        )
        kinds = set(payload.get("kinds") or ())
        source_keys = (
            dict(
                s.execute(
                    select(SourceSnapshot.id, SourceSnapshot.service_key).where(SourceSnapshot.project_id == pid)
                ).all()
            )
            if payload.get("service_key")
            else {}
        )
        search_metadata = Revision.metadata_json
        documents_only = query is None and s.bind.dialect.name == "sqlite" and bool(kinds) and kinds <= {
            "section", "document",
        }
        if documents_only:
            from sqlalchemy import type_coerce

            # Match _search_metadata, without constructing private sidecar
            # dictionaries for every document in the authorized corpus.
            search_metadata = type_coerce(func.json_remove(
                search_metadata, "$.reference_sidecar", "$.document_embeds", "$.knowledge_properties"
            ), Revision.metadata_json.type)
        for batch in lookup_batches(s, visible.values(), limit=20000):
            if check:
                check()
            selected = revision_batch_filter(s, batch) if query is None else Revision.id.in_(batch)
            statement = (
                select(
                    Revision.id,
                    Revision.entity_id,
                    Revision.name,
                    content_column,
                    Revision.content_sha256,
                    Revision.semantic_content_sha256,
                    literal("1.0"),
                    search_metadata,
                    Revision.locator,
                    Entity.stable_key,
                    Entity.type.label("entity_type"),
                    Artifact.relative_path,
                    Artifact.snapshot_id,
                    Revision.project_id,
                    Entity.project_id,
                    Artifact.project_id,
                    Revision.external_content_hash,
                )
                .join(Entity, Revision.entity_id == Entity.id)
                .outerjoin(Artifact, Revision.artifact_id == Artifact.id)
                .where(selected)
            )
            if documents_only:
                # Keep the revision-ID plan, even if SQLite also has an index
                # on entity type. Corpus observers need BOTH kinds to validate
                # membership. Unobserved IDs retain the full embed checks.
                statement = statement.where(cast(Entity.type, Text).in_(("document", "section")))
            if query is not None:
                statement = statement.where(
                    Revision.project_id == pid,
                    Entity.project_id == pid,
                    or_(Artifact.id.is_(None), Artifact.project_id == pid),
                )
                if kinds:
                    statement = statement.where(Entity.type.in_(kinds))
            if query is not None and s.bind.dialect.name == "sqlite":
                text_fields = (Revision.name, Entity.stable_key, Revision.inline_content, Artifact.relative_path)
                json_fields = (cast(Revision.metadata_json, Text), cast(Revision.locator, Text))
                candidate = or_(
                    *(func.vks_casefold(column).contains(query, autoescape=True) for column in text_fields),
                    *(func.vks_json_casefold(column).contains(query, autoescape=True) for column in json_fields),
                )
                if re.fullmatch(r"[a-z0-9_./-]+", query):
                    fields = (*text_fields, *json_fields)
                    # Printable ASCII text has the same casefold under native
                    # LIKE. Escapes, non-ASCII and JSON numbers still use the
                    # exact normalization (including legacy JSON encodings).
                    needs_casefold = or_(
                        *(column.op("GLOB")("*[^ -~]*") for column in fields),
                        *(column.op("GLOB")("*[0-9]*") for column in json_fields),
                        *(func.instr(column, "\\") > 0 for column in json_fields),
                    )
                    candidate = case(
                        (needs_casefold, candidate),
                        else_=or_(*(func.lower(column).contains(query, autoescape=True) for column in fields)),
                    )
                statement = statement.where(or_(Revision.external_content_hash.is_not(None), candidate))
            elif (
                query is not None
                and self.service.engine.dialect.name == "postgresql"
                and re.fullmatch(r"[A-Za-z0-9_./-]+", query)
            ):
                # Conservative SQL candidates only. Unicode/escaped JSON
                # always falls back to the exact Python casefold below.
                columns = (
                    Revision.name,
                    Entity.stable_key,
                    Revision.inline_content,
                    Artifact.relative_path,
                    cast(Revision.metadata_json, Text),
                    cast(Revision.locator, Text),
                )
                statement = statement.where(
                    or_(
                        Revision.external_content_hash.is_not(None),
                        *(
                            clause
                            for column in columns
                            for clause in (
                                func.lower(column).contains(query, autoescape=True),
                                column.op("~")(r"[^\x20-\x7e]"),
                                column.contains("\\u", autoescape=True),
                            )
                        )
                    )
                )
            # Read the object descriptor in the same snapshot as its revision.
            # Stream the corpus so a larger ID batch doesn't retain every body.
            key = Revision.external_content_hash
            if query is None:
                key = case((Entity.type != "document", key))
            # A read transaction retains all ORM identities until it closes.
            # Stream descriptor tuples so inline bytes leave with each batch.
            descriptor_fields = Bundle("object_descriptor", *ObjectCatalog.read_fields())
            embeds = (func.json_type(Revision.metadata_json, "$.document_embeds")
                      if s.info.get("vks_collect_corpus") else literal(None))
            statement = statement.add_columns(Revision.artifact_id, embeds, descriptor_fields).outerjoin(
                ObjectCatalog, ObjectCatalog.hash == key
            )
            rows = s.execute(statement.execution_options(yield_per=64))
            for (
                rid,
                eid,
                name,
                content,
                content_hash,
                semantic_hash,
                schema,
                metadata,
                locator,
                stable_key,
                kind,
                path,
                snapshot_id,
                revision_project,
                entity_project,
                artifact_project,
                external_hash,
                artifact_id,
                embed_type,
                descriptor,
            ) in rows:
                if s.info.get("vks_collect_corpus") and embed_type is None:
                    s.info["vks_no_embeds"].add(rid)
                if s.info.get("vks_collect_corpus") and kind in {"document", "section"}:
                    from .read_corpus import observe

                    if revision_project != pid or entity_project != pid or (artifact_id is not None and artifact_project != pid):
                        s.info.pop("vks_collect_corpus")
                    else:
                        observe(s, (rid, eid, kind, stable_key, name, artifact_id, metadata, locator,
                                    content, external_hash))
                # The exact revision IDs anchor the modern corpus query. A
                # project/kind SQL predicate can invite SQLite to scan every
                # section per batch. Filter ownership before yielding rows.
                if query is None and (
                    revision_project != pid
                    or entity_project != pid
                    or artifact_project not in (None, pid)
                    or kinds and kind not in kinds
                ):
                    continue
                path = path or ""
                service_key = metadata.get("service_key") or source_keys.get(snapshot_id)
                if payload.get("service_key") and payload["service_key"] != service_key:
                    continue
                if external_hash and (query is not None or kind != "document"):
                    content = self.service.objects.read(
                        external_hash, session=s, row=descriptor if descriptor.hash else None,
                    ).decode("utf-8")
                yield (rid, eid, name, content, content_hash, semantic_hash, schema, metadata, locator, stable_key, kind, path)

    @staticmethod
    def _search_match(query, name, stable_key, path, content, metadata, locator, canonical):
        direct = (name, stable_key, path)
        if any(query in value.casefold() for value in direct):
            return "exact"
        if query in content.casefold():
            return "fulltext"
        if any(query in value.casefold() for value in ReadingService._search_metadata(metadata, locator, canonical)):
            return "fulltext"
        return None

    @staticmethod
    def _search_metadata(metadata, locator, canonical):
        private_sidecars = {
            "reference_sidecar", "reference_sidecar_sha256", "document_embeds", "document_embeds_sha256",
            "knowledge_properties",
        }
        searchable = {key: value for key, value in metadata.items() if key not in private_sidecars}
        if prototype := metadata.get("prototype_manifest"):
            # Anchor positions and action keys are only discoverable
            # through their own authorized action projection.
            searchable = {
                **searchable,
                "prototype_manifest": {
                    "routeAliases": prototype["routeAliases"],
                    "states": [
                        {key: state[key] for key in ("stateKey", "name")} for state in prototype["states"]
                    ],
                },
            }
        return canonical(searchable), canonical(locator)

    def search(self, actor, pid, payload, *, metadata=None, control=None):
        from .documents import DocumentService
        from .graph_material import graph_evidence_fields
        from .knowledge_search import enhanced_request, search
        from .service import DomainError, canonical

        if enhanced_request(payload):
            return search(self, actor, pid, payload, metadata=metadata, control=control)
        query = payload["query"].strip().casefold()
        if not query:
            raise DomainError("VKS_INVALID_INPUT", "请输入检索词")
        with self.db() as s:
            analysis, release, choices, index, visible, visible_endpoints = self._search_context(s, actor, pid, payload)
            found = []
            for (
                rid, eid, name, content, content_hash, semantic_hash, schema, row_metadata, locator, stable_key, kind, path
            ) in self._search_rows(s, pid, visible, payload, query):
                if kind in {"section", "document"} and graph_evidence_fields(row_metadata, locator):
                    continue
                if release and kind == "document":
                    document = s.get(Revision, rid)
                    try:
                        chapters = DocumentService._sections(s, s.get(Entity, eid), document)
                    except DomainError as exc:
                        if exc.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                            raise
                        chapters = None
                    if chapters is None:
                        content = ""
                    elif any(chapter.id not in visible_endpoints for chapter in chapters):
                        content = "\n\n".join(chapter.content for chapter in chapters if chapter.id in visible_endpoints)
                match = self._search_match(query, name, stable_key, path, content, row_metadata, locator, canonical)
                if not match:
                    continue
                found.append(
                    (
                        rid,
                        {
                            "entity": {
                                "entity_id": eid,
                                "entity_revision_id": rid,
                                "type": kind,
                                "name": name,
                                "content_sha256": content_hash,
                                "semantic_content_sha256": semantic_hash,
                                "schema_version": schema,
                            },
                            "excerpt": content[:2000],
                            "evidence_ids": [],
                            "match_kind": match,
                        },
                    )
                )
            found.sort(
                key=lambda pair: (
                pair[1]["match_kind"] != "exact",
                pair[1]["entity"]["name"],
                pair[1]["entity"]["entity_id"],
                ),
            )
            found = found[: max(1, min(int(payload.get("limit", 10)), 50))]
            return self._search_references(s, actor, pid, analysis, release, choices, index, visible_endpoints, found)

    def _search_references(self, s, actor, pid, analysis, release, choices, index, visible_endpoints, found):
        from .interactive import InteractiveKnowledgeService
        from .knowledge_locator import document_directory_url, section_reference

        ids = {rid for rid, _ in found}
        if release:
            section_ids = {
                rid for rid, row in found
                if row["entity"]["type"] == "section" or row.get("source_kind") == "original_section"
            }
            sections = self.revision_rows(s, section_ids)
            if sections:
                documents = InteractiveKnowledgeService(self.service)._selected_citation_documents(
                    s, actor, pid, choices, sections
                )
                by_id = {row.id: row for row in sections}
                for rid, hit in found:
                    if rid not in section_ids:
                        continue
                    if rid in documents:
                        hit.update(section_reference(
                            self.service.studio_base_url, pid, release.id, documents[rid][1], by_id[rid]
                        ))
                    else:
                        hit["locator_status"] = "version_only"
                        if url := document_directory_url(self.service.studio_base_url, pid, release.id):
                            hit["studio_url"] = url
        refs = defaultdict(set)
        if analysis:
            if index is None and not release and ids and len(ids) <= 400 and s.bind.dialect.name == "sqlite":
                # Two directional seeks avoid scanning a project's entire
                # relationship table. Count an edge between two hits just once.
                columns = (Relation.id, Relation.from_revision_id, Relation.to_revision_id, Relation.evidence_ids)
                edges = select(*columns).where(Relation.analysis_set_id == analysis.id)
                outgoing = edges.where(Relation.from_revision_id.in_(ids))
                incoming = edges.where(Relation.to_revision_id.in_(ids), Relation.from_revision_id.not_in(ids))
                rows = s.execute(outgoing.union_all(incoming)).mappings()
            else:
                rows = self.edge_rows(s, analysis.id, index, frontier=ids)
            candidates = [
                relation for relation in rows
                if relation["from_revision_id"] in visible_endpoints
                and relation["to_revision_id"] in visible_endpoints
                and (not release or not relation["excluded"])
                and relation["evidence_ids"]
            ]
            permitted = self._visible_relation_ids(
                s, pid, analysis.id, (row["id"] for row in candidates), *self.permissions(s, actor, pid)
            )
            for relation in candidates:
                if relation["id"] not in permitted:
                    continue
                for rid in (relation["from_revision_id"], relation["to_revision_id"]):
                    if rid in ids:
                        refs[rid].update(relation["evidence_ids"])
            all_refs = set().union(*refs.values()) if refs else set()
            valid = self.visible_evidence(s, actor, pid, analysis.id, all_refs)
            for rid, row in found:
                row["evidence_ids"] = sorted(refs[rid] & valid)
        return [row for _, row in found]

    def job_dto(self, s, actor, job):
        dto = self.service.job_dto(job)
        if job.kind == "document_reference_rebuild" and "repair" in dto.get("result", {}):
            ceiling = set(job.input_json.get("_authorization", {}).get("scopes", ()))
            if actor.id != job.created_by or any(
                scope in ceiling and not self.service._can(s, actor, job.project_id, scope)
                for scope in ("knowledge:read", "knowledge:edit", "source:read", "trace:read")
            ):
                dto["result"] = {key: value for key, value in dto["result"].items() if key != "repair"}
        if job.kind in ("graph_generation_preview", "graph_evolution_scan"):
            ceiling = set(job.input_json.get("_authorization", {}).get("scopes", ()))
            if actor.id != job.created_by or not self.service._can(s, actor, job.project_id, "knowledge:edit") or any(
                scope in ceiling and not self.service._can(s, actor, job.project_id, scope)
                for scope in ("source:read", "trace:read")
            ):
                from .service import DomainError

                raise DomainError("VKS_NOT_FOUND", "未找到任务", 404)
            if "error" in dto:
                dto["error"] = {key: val for key, val in dto["error"].items() if key != "details"}
            dto["progress_mode"] = "stage_only"
            if job.kind == "graph_evolution_scan":
                return dto
            from .graph_preview_jobs import preview_result, recoverable_preview
            from .integration_models import GraphPreviewCheckpoint

            if recoverable_preview(s, job) and s.get(GraphPreviewCheckpoint, job.id):
                dto["result"] = dict(
                    preview_result(job), preview_recoverable=True,
                    preview_stale=job.error_json.get("code") == "VKS_VERSION_CONFLICT",
                    **({"preview_archived": True} if job.result_json.get("preview_archived") else {}),
                )
            return dto
        version_job_scope = {
            "historical_vector_index": "project:manage",
            "version_restore": "knowledge:edit",
            "version_compare": "knowledge:read",
        }.get(job.kind)
        if version_job_scope and not all(
            self.service._can(s, actor, job.project_id, scope)
            for scope in (version_job_scope, "knowledge:read", "source:read", "trace:read")
        ):
            dto.pop("result", None)
            dto.pop("issue_count", None)
            dto["result_refs"] = []
            dto["progress"] = 0
            dto["diagnostics_restricted"] = True
            if "error" in dto:
                dto["error"] = {
                    "code": "VKS_NOT_FOUND", "message": "当前身份无法查看任务结果", "retryable": False,
                }
            return dto
        if job.kind == "export":
            from .versioning.library_exports import FIXED

            if FIXED in job.input_json:
                required = {"knowledge:read", "knowledge:export"}
                if job.input_json.get("commit_id"):
                    required.update(("source:read", "trace:read"))
                if job.input_json.get("include_source") or job.input_json.get("allowed_confidential"):
                    required.add("source:read")
                if job.input_json.get("allowed_trace"):
                    required.add("trace:read")
                if actor.id != job.created_by or not all(
                    self.service._can(s, actor, job.project_id, scope) for scope in required
                ):
                    dto.pop("result", None)
                    dto.pop("issue_count", None)
                    dto["result_refs"] = []
                    dto["diagnostics_restricted"] = True
                    dto["error"] = {"code": "VKS_FORBIDDEN", "message": "当前账号无法查看导出结果", "retryable": False}
                else:
                    dto["source"] = job.input_json[FIXED]
                return dto
        if job.kind in {"knowledge_change_prepare", "knowledge_change_batch_prepare"}:
            from .document_change_sets import ChangeSetService
            from .service import DomainError

            visible = job.created_by == actor.id and self.service._can(s, actor, job.project_id, "knowledge:edit")
            if visible and job.result_json:
                checks = ChangeSetService(self.service)
                try:
                    for plan_id in job.result_json.get("change_set_ids", []):
                        checks._record(s, actor, job.project_id, plan_id)
                except DomainError:
                    visible = False
            if not visible:
                dto.pop("result", None)
                dto.pop("issue_count", None)
                dto["result_refs"] = []
                dto["diagnostics_restricted"] = True
                if "error" in dto:
                    dto["error"] = {"code": "VKS_NOT_FOUND", "message": "当前身份无法查看任务结果", "retryable": False}
            return dto
        if job.kind in {"reassociation_preview", "explanation_batch"}:
            # Its dedicated paginated endpoint reapplies current target and
            # candidate-source permissions before returning any count/name.
            dto.pop("result", None)
            dto.pop("issue_count", None)
            dto["timing"].pop("baseline", None)
            dto["result_refs"] = []
            if "error" in dto:
                message = "本次批量讲解未完成" if job.kind == "explanation_batch" else "本次预览未完成，请查看预览列表"
                dto["error"] = {"code": dto["error"]["code"], "message": message, "retryable": False}
            return dto
        if job.kind in ("material_migrate", "associate_all") and not all(
            self.service._can(s, actor, job.project_id, scope) for scope in ("source:read", "trace:read")
        ):
            dto.pop("result", None)
            dto.pop("issue_count", None)
            dto["timing"].pop("baseline", None)
            dto["result_refs"] = []
            dto["diagnostics_restricted"] = True
            if "error" in dto:
                dto["error"] = {"code": dto["error"]["code"], "message": "当前权限无法查看迁移诊断", "retryable": False}
            return dto
        if job.kind == "import_preview" or job.input_json.get("_prototype_batch"):
            submitted = set(job.input_json.get("_authorization", {}).get("scopes", []))
            required = {"source:import"} | (submitted & {"source:read", "trace:read"})
            if actor.id == job.created_by and all(
                self.service._can(s, actor, job.project_id, scope) for scope in required
            ):
                return dto
            dto.pop("result", None)
            dto.pop("issue_count", None)
            dto["result_refs"] = []
            dto["diagnostics_restricted"] = True
            if "error" in dto:
                dto["error"] = {
                    "code": dto["error"]["code"],
                    "message": "当前账号无法查看导入诊断",
                    "retryable": False,
                }
            return dto
        if not self.service._can(s, actor, job.project_id, "source:read") or not self.service._can(
            s, actor, job.project_id, "trace:read"
        ):
            hidden = {
                "issues",
                "analysis_metrics",
                "accepted_count",
                "snapshot_ids",
                "entity_count",
                "relation_count",
                "evidence_count",
                "source_file_count",
            }
            if "result" in dto:
                dto["result"] = {key: value for key, value in dto["result"].items() if key not in hidden}
            dto.pop("issue_count", None)
            dto["diagnostics_restricted"] = True
            if "error" in dto:
                dto["error"] = {key: value for key, value in dto["error"].items() if key in ("code", "retryable")} | {
                    "message": "任务诊断含受限来源信息，请联系有权人员查看"
                }
        return dto
