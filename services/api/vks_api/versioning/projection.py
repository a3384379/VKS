"""Compile immutable state from the current workspace projection."""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict, defaultdict
from dataclasses import dataclass

from sqlalchemy import Text, and_, cast, func, inspect, select

from ..document_presentation import DocumentPresentation
from ..document_references import DocumentReferenceIndex
from ..knowledge import AnalysisSource
from ..knowledge_properties import freeze_property_schema
from ..materials import MaterialTrash
from ..models import (
    Artifact,
    Entity,
    Evidence,
    KnowledgeSavedView,
    PrototypeSettings,
    Relation,
    Revision,
    Selection,
)
from ..object_store import CorruptObject, ObjectCatalog
from ..reading import chunks
from .models import GraphSelection, ProjectCommit, RevisionPayload
from .prototype_files import MANIFEST_FIELD
from .state_tree import StateTree, encode


def columns(row, *, skip=()):
    return {
        column.key: getattr(row, column.key) for column in inspect(type(row)).column_attrs if column.key not in skip
    }


def evidence_record(row, decode=None):
    record = columns(
        row,
        skip={"analysis_set_id", "inline_excerpt", "inline_claim", "external_excerpt_hash", "external_claim_hash"},
    )
    if decode is None:
        return {**record, "excerpt": row.excerpt, "claim": row.claim}
    return {
        **record,
        "excerpt": decode(row.external_excerpt_hash) if row.external_excerpt_hash else row.inline_excerpt,
        "claim": decode(row.external_claim_hash) if row.external_claim_hash else row.inline_claim,
    }


def revision_artifacts(artifact_id, meta):
    return (
        artifact_id,
        meta.get("original_artifact_id"),
        meta.get("imported_artifact_id"),
        *meta.get("material_package", {}).get("attachment_artifact_ids", []),
        *meta.get("model_provenance_artifact_ids", []),
    )


def artifact_dependencies(artifact):
    meta = artifact.metadata_json
    return (
        meta.get("original_artifact_id"),
        *meta.get("prototype_surface_artifact_ids", []),
        *meta.get("prototype_input_artifact_ids", []),
    )


@dataclass(frozen=True, slots=True)
class RevisionProjection:
    inputs: tuple
    artifacts: tuple
    dependencies: tuple
    record_hash: str


# Keep only recent small rows. The memo is process-local and populated under
# Service.db's writer lock. Every hit still compares the complete SQL inputs,
# current artifact dependencies and the hash in the selected parent.
REVISION_CACHE_ROWS = 8192
REVISION_CACHE_TEXT_LIMIT = 2048


class WorkspaceProjection:
    def __init__(self, service, session, analysis, head):
        self.service = service
        self.session = session
        self.analysis = analysis
        self.pid = analysis.project_id
        self.aid = analysis.id
        self.tree = StateTree(service.objects, session)
        self.objects = service.objects
        self.previous = session.get(ProjectCommit, head.head_commit_id).root_hash if head else None
        self.old = {}
        self.state = defaultdict(dict)
        self.artifacts = {}
        self.artifact_rows = {}
        self.available_payloads = set()

    def _previous(self, collection):
        if collection not in self.old:
            self.old[collection] = dict(self.tree.items(self.pid, self.previous, collection))
        return self.old[collection]

    def _same_or_store(self, collection, identity, value, dependencies=(), *, previous=None):
        dependencies = sorted(set(dependencies))
        encoded = encode({"format": "vks.record.v1", "value": value, "dependencies": dependencies})
        key = hashlib.sha256(encoded).hexdigest()
        prior = self._previous(collection).get(identity) if previous is None else previous.get(identity)
        self.state[collection][identity] = key if key == prior else self.tree._put_bytes(encoded, dependencies)
        return key

    def _preload_artifacts(self, artifact_ids):
        pending = {key for key in artifact_ids if key not in self.artifacts and key not in self.artifact_rows}
        payloads = set()
        while pending:
            loaded = {}
            for batch in chunks(pending):
                loaded.update(
                    (row.id, row)
                    for row in self.session.scalars(
                        select(Artifact).where(Artifact.project_id == self.pid, Artifact.id.in_(batch))
                    )
                )
            if pending != loaded.keys():
                raise CorruptObject("Workspace artifact does not belong to the project")
            self.artifact_rows.update(loaded)
            payloads.update(row.object_key for row in loaded.values())
            pending = {
                aid for row in loaded.values() for aid in artifact_dependencies(row)
                if aid and aid not in self.artifacts and aid not in self.artifact_rows
            }
        for batch in chunks(payloads - self.available_payloads):
            # Look up the exact hashes through the primary key. A SQL state
            # predicate can select the state index and scan every available row.
            rows = self.session.execute(
                select(ObjectCatalog.hash, ObjectCatalog.state).where(ObjectCatalog.hash.in_(batch))
            )
            self.available_payloads.update(key for key, state in rows if state == "available")

    def _artifact(self, artifact_id):
        if artifact_id is None:
            return None
        if artifact_id in self.artifacts:
            return self.artifacts[artifact_id]
        # Once encoded, only the record hash is needed by later batches.
        artifact = self.artifact_rows.pop(artifact_id, None) or self.session.get(Artifact, artifact_id)
        if artifact is None or artifact.project_id != self.pid:
            raise CorruptObject("Workspace artifact does not belong to the project")
        key = artifact.object_key
        if key not in self.available_payloads:
            self.objects.adopt_legacy(self.session, key)
            self.available_payloads.add(key)
        self.artifacts[artifact_id] = key
        manifest = artifact.metadata_json.get(MANIFEST_FIELD)
        result = self._same_or_store(
            "artifacts", artifact_id, columns(artifact), [key, manifest] if manifest else [key]
        )
        self.artifacts[artifact_id] = result
        for linked in artifact_dependencies(artifact):
            self._artifact(linked)
        return result

    def _revisions(self):
        revision_columns = [
            cast(column, Text).label(column.key) if column.key in {"locator", "metadata_json"} else column
            for column in Revision.__table__.columns
            if column.key not in {"content", "external_content_hash"}
        ]
        selected = self.session.execute(
            select(
                Entity.id.label("selection_entity"),
                Entity.type.label("entity_type"),
                Entity.stable_key,
                *revision_columns,
                ObjectCatalog.hash.label("payload_hash"),
            )
            .select_from(Entity)
            .join(Selection, Selection.entity_id == Entity.id)
            .outerjoin(Revision, and_(Revision.id == Selection.entity_revision_id, Revision.project_id == self.pid))
            .outerjoin(RevisionPayload, RevisionPayload.revision_id == Revision.id)
            .outerjoin(
                ObjectCatalog,
                and_(ObjectCatalog.hash == RevisionPayload.payload_hash, ObjectCatalog.state == "available"),
            )
            .where(Selection.analysis_set_id == self.aid, Entity.project_id == self.pid)
        )
        memo = self.service.__dict__.setdefault("_v5_revision_projection", OrderedDict())
        revisions = []
        artifacts = set()
        for entry in selected:
            if entry.id is None or entry.entity_id != entry.selection_entity:
                raise CorruptObject("Workspace selection lacks its exact revision")
            inputs = tuple(entry)
            cached = memo.get(entry.id)
            metadata = None
            if cached is not None and cached.inputs == inputs:
                refs = cached.artifacts
            else:
                cached = None
                metadata = json.loads(entry.metadata_json)
                refs = tuple(ref for ref in revision_artifacts(entry.artifact_id, metadata) if ref)
            artifacts.update(refs)
            revisions.append((entry, inputs, refs, cached, metadata))

        self._preload_artifacts(artifacts)
        previous = self._previous("entities")
        for entry, inputs, refs, cached, metadata in revisions:
            identity, revision_id = entry.selection_entity, entry.id
            payload_hash = entry.payload_hash
            if payload_hash is None:
                content = self.session.get(Revision, revision_id).content
                payload_hash = self.objects.put(self.session, content.encode("utf-8")).hash
                stored = self.session.get(RevisionPayload, revision_id)
                if stored is not None:
                    if stored.payload_hash != payload_hash:
                        raise CorruptObject("Immutable revision payload changed")
                else:
                    self.session.add(RevisionPayload(revision_id=revision_id, payload_hash=payload_hash))
            dependencies = (payload_hash, *(self._artifact(ref) for ref in refs))
            if (
                cached is not None
                and cached.dependencies == dependencies
                and previous.get(identity) == cached.record_hash
            ):
                # Earlier misses in this scan may have evicted the entry since collection.
                if memo.get(revision_id) is cached:
                    memo.move_to_end(revision_id)
                self.state["entities"][identity] = cached.record_hash
                continue
            record = dict(entry._mapping)
            del record["selection_entity"]
            record["locator"] = json.loads(record["locator"])
            record["metadata_json"] = metadata if metadata is not None else json.loads(record["metadata_json"])
            record["payload_hash"] = payload_hash
            key = self._same_or_store("entities", identity, record, dependencies, previous=previous)
            if (
                entry.payload_hash is not None
                and sum(len(item) for item in inputs if isinstance(item, str)) <= REVISION_CACHE_TEXT_LIMIT
            ):
                memo[revision_id] = RevisionProjection(inputs, refs, dependencies, key)
                memo.move_to_end(revision_id)
                if len(memo) > REVISION_CACHE_ROWS:
                    memo.popitem(last=False)

    def _carry_evidence(self, statement, additions):
        previous = self._previous("evidence")
        count = self.session.scalar(statement.with_only_columns(func.count(Evidence.id)))
        if count != len(previous) + len(additions):
            return False
        prior_artifacts = self._previous("artifacts")
        changed_sources = []
        artifact_ids = list(self.session.scalars(statement.with_only_columns(Evidence.artifact_id).distinct()))
        self._preload_artifacts(artifact_ids)
        for artifact_id in artifact_ids:
            if self._artifact(artifact_id) != prior_artifacts.get(artifact_id):
                changed_sources.append(artifact_id)
        for group in chunks(changed_sources):
            ids = self.session.scalars(statement.with_only_columns(Evidence.id).where(Evidence.artifact_id.in_(group)))
            if any(identity not in additions for identity in ids):
                return False
        self.state["evidence"].update(previous)
        return True

    def _evidence(self, additions):
        statement = select(Evidence).where(Evidence.analysis_set_id == self.aid)
        carried = additions is not None and self._carry_evidence(statement, additions)
        previous = self._previous("evidence")
        queries = (statement.where(Evidence.id.in_(group)) for group in chunks(additions)) if carried else (statement,)
        for query in queries:
            for batch in self.session.scalars(query.execution_options(yield_per=200)).partitions():
                # Evidence can name sources outside the selected revisions.
                # Use the project-scoped dependency checks in bounded batches
                # without retaining the entire set of decoded source metadata.
                self._preload_artifacts(row.artifact_id for row in batch)
                refs = {key for row in batch for key in (row.external_excerpt_hash, row.external_claim_hash) if key}
                texts = {
                    row.hash: row for row in self.session.scalars(select(ObjectCatalog).where(ObjectCatalog.hash.in_(refs)))
                } if refs else {}

                def decode(key):
                    return self.service.objects.read(key, session=self.session, row=texts.get(key)).decode("utf-8")

                for row in batch:
                    self.state["evidence"][row.id] = self.tree.put_evidence(
                        evidence_record(row, decode), self._artifact(row.artifact_id), previous.get(row.id)
                    )
        return self.state["evidence"], additions is not None and not carried

    def _relations(self, evidence_refs, changed):
        statement = select(Relation).where(Relation.analysis_set_id == self.aid)
        previous = self.tree.find_many(self.pid, self.previous, "relations", changed) if changed is not None else None
        statements = (
            (statement.where(Relation.id.in_(group)) for group in chunks(changed))
            if changed is not None
            else (statement,)
        )
        before = self._previous("relations") if previous is None else previous
        for query in statements:
            for row in self.session.scalars(query.execution_options(yield_per=400)):
                dependencies = [
                    self._artifact(aid) for aid in row.metadata_json.get("model_provenance_artifact_ids", [])
                ]
                self.state["relations"][row.id] = self.tree.put_relation(
                    columns(row, skip={"analysis_set_id", "row_version"}),
                    evidence_refs,
                    dependencies,
                    before.get(row.id),
                )
        return previous

    def changes(self, *, relation_changes=None, evidence_additions=None):
        with self.tree.batch():
            return self._collect_changes(relation_changes, evidence_additions)

    def _collect_changes(self, relation_changes, evidence_additions):
        s = self.session
        s.flush()
        self._revisions()
        analysis = self.analysis
        self._same_or_store(
            "workspace",
            "settings",
            {
                "sources": analysis.sources,
                "ruleset_version": analysis.ruleset_version,
                "runtime_alignment": analysis.runtime_alignment,
                "analysis_sources": [
                    {"source_snapshot_id": row.source_snapshot_id, "role": row.role}
                    for row in s.scalars(
                        select(AnalysisSource)
                        .where(AnalysisSource.analysis_set_id == self.aid)
                        .order_by(AnalysisSource.source_snapshot_id)
                    )
                ],
            },
        )
        evidence_refs, recompute_relations = self._evidence(evidence_additions)
        previous_relations = self._relations(evidence_refs, None if recompute_relations else relation_changes)
        if previous_relations is not None:
            # Relation-only provenance still participates in the artifact set.
            metadata = s.scalars(
                select(Relation.metadata_json).where(
                    Relation.analysis_set_id == self.aid,
                    Relation.metadata_json["model_provenance_artifact_ids"].as_string().is_not(None),
                )
            )
            for item in metadata:
                for artifact_id in item.get("model_provenance_artifact_ids", []):
                    self._artifact(artifact_id)
        references = []
        for row in s.scalars(select(DocumentReferenceIndex).where(DocumentReferenceIndex.analysis_set_id == self.aid)):
            self._same_or_store("references", row.reference_id, columns(row, skip={"analysis_set_id"}))
            references.append(row.payload["reference"])
        from ..document_embeds import freeze_embeds

        embeds = freeze_embeds(self.service, s, self.analysis, self.aid, {"references": references})
        if embeds["documents"]:
            for document_id, records in embeds["documents"].items():
                self._same_or_store("embeds", document_id, records)
        for row in s.scalars(
            select(KnowledgeSavedView).where(
                KnowledgeSavedView.project_id == self.pid, KnowledgeSavedView.visibility == "project"
            )
        ):
            self._same_or_store("shared_views", row.id, columns(row, skip={"row_version", "updated_at"}))
        for row in s.scalars(select(MaterialTrash).where(MaterialTrash.project_id == self.pid)):
            self._same_or_store("material_trash", f"{row.kind}/{row.target_id}", columns(row))
        for key, model, pk in (
            ("prototype", PrototypeSettings, self.pid),
            ("presentation", DocumentPresentation, self.aid),
        ):
            if row := s.get(model, pk):
                self._same_or_store(
                    "workspace", key, columns(row, skip={"row_version", "analysis_set_id", "updated_at"})
                )
        self._same_or_store("properties", "definitions", freeze_property_schema(s, self.pid))
        from .graphs import GRAPH_WORKSPACE, graph_workspace

        if graph_workspace(self.tree, self.pid, self.previous):
            self.state["workspace"][GRAPH_WORKSPACE] = self._previous("workspace")[GRAPH_WORKSPACE]
            self.state["graphs"].update(self._previous("graphs"))
        else:
            for graph in s.scalars(select(GraphSelection).where(GraphSelection.project_id == self.pid)):
                self._same_or_store(
                    "graphs",
                    f"{graph.release_id}/{graph.graph_key}",
                    columns(graph),
                    [graph.payload_hash],
                )
        names = set(self.state) | set(self.tree._collections(self.pid, self.previous))
        changes = {}
        for name in names:
            before = (
                previous_relations if name == "relations" and previous_relations is not None else self._previous(name)
            )
            after = self.state[name]
            updates = {key: value for key, value in after.items() if before.get(key) != value}
            updates.update(
                {identity: None for identity in before.keys() - after.keys() if before[identity] is not None}
            )
            if updates:
                changes[name] = updates
        return changes
