"""Compile immutable state from the current workspace projection."""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict, defaultdict
from dataclasses import dataclass

from sqlalchemy import Text, and_, cast, func, inspect, literal_column, select, text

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


def evidence_record(row):
    record = columns(
        row,
        skip={"analysis_set_id", "inline_excerpt", "inline_claim", "external_excerpt_hash", "external_claim_hash"},
    )
    return {**record, "excerpt": row.excerpt, "claim": row.claim}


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
CHECKED_COLLECTIONS = frozenset({"artifacts", "entities", "relations", "evidence"})


@dataclass(frozen=True, slots=True)
class VerifiedInputs:
    """Dependencies of one fully checked workspace. Never contains content or permissions."""

    key: tuple
    files: tuple
    revisions: dict
    artifacts: dict

    @staticmethod
    def key_for(s, pid, aid, root):
        if s.bind.dialect.name != "sqlite" or not root:
            return None
        # Always query this transaction. Sources can change even without a
        # head advance, for example after a raw SQL rewrite or reclassification.
        row = s.execute(text("""
            SELECT (SELECT token FROM read_generation WHERE project='@mapped-corpus'),
                   (SELECT token FROM read_generation WHERE project='@object-integrity'),
                   (SELECT token FROM read_generation WHERE project='@checkpoint-v5_revision_payload'),
                   (SELECT token FROM read_generation WHERE project='@checkpoint-evidence'),
                   (SELECT token FROM read_generation WHERE project='@checkpoint-relation'),
                   (SELECT token FROM read_generation WHERE project=:pid)
        """), {"pid": pid}).one()
        if all(row[:-1]):
            return pid, aid, root, tuple(row[:3]), tuple(row[3:])
        return None

    @classmethod
    def current(cls, service, s, pid, aid, root):
        verified = getattr(service, "_v5_checked_projection", None)
        if verified and verified.key == cls.key_for(s, pid, aid, root):
            return verified
        return None


class _NeedsWrite(Exception):
    """The current draft differs from its parent or needs legacy adoption."""


class _CheckingTree(StateTree):
    def _put_bytes(self, payload, dependencies):
        raise _NeedsWrite


class WorkspaceProjection:
    def __init__(self, service, session, analysis, head, *, checking=False):
        self.service = service
        self.session = session
        self.analysis = analysis
        self.pid = analysis.project_id
        self.aid = analysis.id
        self.checking = checking
        self.editor = session.info.get("vks_checkpoint_editor") if checking else None
        self.tree = (_CheckingTree if checking else StateTree)(service.objects, session)
        self.objects = service.objects
        self.previous = session.get(ProjectCommit, head.head_commit_id).root_hash if head else None
        self.old = {}
        self.state = defaultdict(dict)
        self.artifacts = {}
        self.artifact_rows = {}
        self.available_payloads = set()
        self.external_texts = set()
        self.reuse_core = False
        self.base = None
        self.revision_inputs = {}
        self.artifact_links = {}
        self.collect_inputs = checking or "v5_document_changes" in session.info

    def remember(self, root):
        if (not self.collect_inputs or len(self.external_texts) > 4096
                or len(self.revision_inputs) + len(self.artifact_links) > 60000):
            return
        if key := VerifiedInputs.key_for(self.session, self.pid, self.aid, root):
            self.service._v5_checked_projection = VerifiedInputs(
                key, tuple(self.external_texts), self.revision_inputs, self.artifact_links,
            )

    def use_document_base(self, verified):
        # The complete key was checked before the first document mutation.
        # Selections, evidence and relations may now differ. Changes to old
        # source rows or payload bindings invalidate *all* shortcuts.
        key = VerifiedInputs.key_for(self.session, self.pid, self.aid, self.previous)
        if not key or key[:4] != verified.key[:4]:
            return False
        self._recheck_files(verified.files)
        self.external_texts.update(verified.files)
        self.base = verified
        return True

    def _recheck_files(self, keys):
        # A database generation cannot witness files on disk. Validate each
        # external text again, including uncatalogued legacy payloads.
        for batch in chunks(keys):
            rows = {row.hash: row for row in self.session.scalars(
                select(ObjectCatalog).where(ObjectCatalog.hash.in_(batch))
            )}
            for key in batch:
                self.objects.read(key, session=self.session, row=rows.get(key)).decode("utf-8")

    @classmethod
    def matches_parent(cls, service, session, analysis, head):
        # Use exactly the writer's serializers, membership and dependency
        # checks. A new record, a removal or an unadopted source needs the
        # ordinary write path. Never stage objects in the read transaction.
        try:
            projection = cls(service, session, analysis, head, checking=True)
            verified = VerifiedInputs.current(service, session, analysis.project_id, analysis.id, projection.previous)
            if verified:
                projection._recheck_files(verified.files)
                projection.reuse_core = True
            if projection.changes():
                return False
            if not projection.reuse_core:
                projection.remember(projection.previous)
            return True
        except _NeedsWrite:
            return False

    def _previous(self, collection):
        if collection not in self.old:
            self.old[collection] = self.tree.member_map(self.pid, self.previous, collection)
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
        while pending:
            if self.base:
                pending.difference_update(self.base.artifacts.keys() & pending)
                if not pending:
                    break
            loaded = {}
            for batch in chunks(pending):
                # Probe the exact primary key as we fetch each source. A
                # missing or unavailable payload still needs legacy adoption
                # or rejection in _artifact, never a silently dropped source.
                query = (
                    select(Artifact, ObjectCatalog.hash, ObjectCatalog.state)
                    .outerjoin(ObjectCatalog, ObjectCatalog.hash == Artifact.object_key)
                    .where(Artifact.project_id == self.pid, Artifact.id.in_(batch))
                )
                for row, key, state in self.session.execute(query):
                    loaded[row.id] = row
                    if state == "available":
                        self.available_payloads.add(key)
            if pending != loaded.keys():
                raise CorruptObject("Workspace artifact does not belong to the project")
            self.artifact_rows.update(loaded)
            pending = {
                aid for row in loaded.values() for aid in artifact_dependencies(row)
                if aid and aid not in self.artifacts and aid not in self.artifact_rows
            }

    def _artifact(self, artifact_id):
        if artifact_id is None:
            return None
        if artifact_id in self.artifacts:
            return self.artifacts[artifact_id]
        if self.base and artifact_id in self.base.artifacts:
            prior = self._previous("artifacts")[artifact_id]
            self.state["artifacts"][artifact_id] = self.artifacts[artifact_id] = prior
            self.artifact_links[artifact_id] = self.base.artifacts[artifact_id]
            for linked in self.artifact_links[artifact_id]:
                self._artifact(linked)
            return prior
        # Once encoded, only the record hash is needed by later batches.
        artifact = self.artifact_rows.pop(artifact_id, None) or self.session.get(Artifact, artifact_id)
        if artifact is None or artifact.project_id != self.pid:
            raise CorruptObject("Workspace artifact does not belong to the project")
        key = artifact.object_key
        if key not in self.available_payloads:
            if self.checking:
                raise _NeedsWrite
            self.objects.adopt_legacy(self.session, key)
            self.available_payloads.add(key)
        self.artifacts[artifact_id] = key
        manifest = artifact.metadata_json.get(MANIFEST_FIELD)
        result = self._same_or_store(
            "artifacts", artifact_id, columns(artifact), [key, manifest] if manifest else [key]
        )
        self.artifacts[artifact_id] = result
        links = artifact_dependencies(artifact)
        if self.collect_inputs:
            self.artifact_links[artifact_id] = links
        for linked in links:
            self._artifact(linked)
        return result

    def _changed_entities(self):
        # Always enumerate this selection. Removed entities and their otherwise
        # unreachable artifacts must not leak forward from the previous root.
        previous = self._previous("entities")
        changed = []
        for eid, rid in self.session.execute(
            select(Selection.entity_id, Selection.entity_revision_id).where(Selection.analysis_set_id == self.aid)
        ):
            entry = self.base.revisions.get(eid)
            if entry is None or entry[0] != rid:
                changed.append(eid)
                continue
            self.state["entities"][eid] = previous[eid]
            self.revision_inputs[eid] = entry
            for ref in entry[1]:
                self._artifact(ref)
        return changed

    def _revisions(self):
        revision_columns = [
            cast(column, Text).label(column.key) if column.key in {"locator", "metadata_json"} else column
            for column in Revision.__table__.columns
            if column.key not in {"content", "external_content_hash"}
        ]
        statement = (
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
        if self.base:
            changed = self._changed_entities()
            if not changed:
                return
            if len(changed) <= 400:
                statement = statement.where(Selection.entity_id.in_(changed))
        selected = self.session.execute(statement)
        memo = {} if self.checking else self.service.__dict__.setdefault("_v5_revision_projection", OrderedDict())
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
            if self.collect_inputs:
                self.revision_inputs[entry.selection_entity] = (entry.id, refs)
            revisions.append((entry, inputs, refs, cached, metadata))

        self._preload_artifacts(artifacts)
        previous = self._previous("entities")
        for entry, inputs, refs, cached, metadata in revisions:
            identity, revision_id = entry.selection_entity, entry.id
            payload_hash = entry.payload_hash
            if payload_hash is None:
                if self.checking:
                    raise _NeedsWrite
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
                not self.checking and entry.payload_hash is not None
                and sum(len(item) for item in inputs if isinstance(item, str)) <= REVISION_CACHE_TEXT_LIMIT
            ):
                memo[revision_id] = RevisionProjection(inputs, refs, dependencies, key)
                memo.move_to_end(revision_id)
                if len(memo) > REVISION_CACHE_ROWS:
                    memo.popitem(last=False)

    def _carry_evidence(self, statement, additions):
        previous = self._previous("evidence")
        sources = dict(self.session.execute(
            statement.with_only_columns(Evidence.artifact_id, func.count()).group_by(Evidence.artifact_id)
        ).all())
        if sum(sources.values()) != len(previous) + len(additions):
            return False
        prior_artifacts = self._previous("artifacts")
        changed_sources = []
        self._preload_artifacts(sources)
        for artifact_id in sources:
            if self._artifact(artifact_id) != prior_artifacts.get(artifact_id):
                changed_sources.append(artifact_id)
        for group in chunks(changed_sources):
            ids = self.session.scalars(statement.with_only_columns(Evidence.id).where(Evidence.artifact_id.in_(group)))
            if any(identity not in additions for identity in ids):
                return False
        self.state["evidence"].update(previous)
        return True

    def _evidence(self, additions):
        # Use physical excerpt/claim column names. Loading ORM instances here
        # retains the entire evidence table for the lifetime of a read snapshot.
        statement = select(Evidence.__table__).where(Evidence.analysis_set_id == self.aid)
        carried = additions is not None and self._carry_evidence(statement, additions)
        if not carried and self.session.bind.dialect.name == "sqlite":
            # Use the analysis index in row order for the full body scan.
            # The source-grouped index is intended for _carry_evidence.
            statement = statement.order_by(literal_column("evidence.rowid"))
        previous = self._previous("evidence")
        queries = (statement.where(Evidence.id.in_(group)) for group in chunks(additions)) if carried else (statement,)
        decoded = {}
        for query in queries:
            for batch in self.session.execute(query.execution_options(yield_per=200)).mappings().partitions():
                # Evidence can name sources outside the selected revisions.
                # Use the project-scoped dependency checks in bounded batches
                # without retaining the entire set of decoded source metadata.
                self._preload_artifacts(row["artifact_id"] for row in batch)
                refs = {key for row in batch for key in (row["external_excerpt_hash"], row["external_claim_hash"])
                        if key and key not in decoded}
                texts = {
                    row.hash: row for row in self.session.execute(
                        select(*ObjectCatalog.read_fields()).where(ObjectCatalog.hash.in_(refs))
                    )
                } if refs else {}
                if self.collect_inputs and len(self.external_texts) <= 4096:
                    self.external_texts.update(k for k in refs if k not in texts or texts[k].location != "inline")
                for row in batch:
                    value = dict(row)
                    del value["analysis_set_id"]
                    for name in ("excerpt", "claim"):
                        if key := value.pop(f"external_{name}_hash"):
                            if key in decoded:
                                value[name] = decoded[key]
                            else:
                                raw = self.objects.read(key, session=self.session, row=texts.get(key))
                                value[name] = raw.decode("utf-8")
                                if len(raw) <= 4096 and len(decoded) < 2048:
                                    decoded[key] = value[name]
                    self.state["evidence"][value["id"]] = self.tree.put_evidence(
                        value, self._artifact(value["artifact_id"]), previous.get(value["id"])
                    )
        return self.state["evidence"], additions is not None and not carried

    def _relations(self, evidence_refs, changed):
        statement = select(*(c for c in Relation.__table__.columns if c.key not in {"analysis_set_id", "row_version"}))
        statement = statement.where(Relation.analysis_set_id == self.aid)
        previous = self.tree.find_many(self.pid, self.previous, "relations", changed) if changed is not None else None
        statements = (
            (statement.where(Relation.id.in_(group)) for group in chunks(changed))
            if changed is not None
            else (statement,)
        )
        before = self._previous("relations") if previous is None else previous
        for query in statements:
            for row in self.session.execute(query.execution_options(yield_per=400)):
                dependencies = [
                    self._artifact(aid) for aid in row.metadata_json.get("model_provenance_artifact_ids", [])
                ]
                self.state["relations"][row.id] = self.tree.put_relation(
                    row._asdict(),
                    evidence_refs,
                    dependencies,
                    before.get(row.id),
                )
        return previous

    def changes(self, *, relation_changes=None, evidence_additions=None):
        with self.tree.batch():
            return self._collect_changes(relation_changes, evidence_additions)

    def _yield_to_editor(self):
        # The editor is already projecting the new draft. Leave the read
        # snapshot early. If it rolls back, the writer still does a full
        # capture and rechecks every barrier before naming a version.
        if self.editor is not None and self.editor.is_set():
            raise _NeedsWrite

    def _collect_changes(self, relation_changes, evidence_additions):
        s = self.session
        self._yield_to_editor()
        s.flush()
        if self.reuse_core:
            # Still verify every trie node under the exact same parent.
            for name in CHECKED_COLLECTIONS:
                self.state[name] = self._previous(name)
        else:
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
        previous_relations = None
        if not self.reuse_core:
            self._yield_to_editor()
            evidence_refs, recompute_relations = self._evidence(evidence_additions)
            self._yield_to_editor()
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
