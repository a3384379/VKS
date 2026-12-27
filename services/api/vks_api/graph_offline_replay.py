"""Transfer one exact, applied graph revision between copies of the same project."""

import os
from collections import defaultdict
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Query, Request
from pydantic import Field
from sqlalchemy import select

from .business_graph_contracts import (
    GraphConflict,
    GraphDigest,
    GraphEvidenceInput,
    GraphGapStatus,
    GraphKey,
    GraphRecord,
    ReviewEvent,
)
from .business_graph_generation import StoredGraphProposal
from .business_graphs import MAX_GRAPH_ARCHIVE_BYTES, supplement_refs
from .graph_evolution import MAX_EVOLUTION_SNAPSHOT_BYTES, _decode_snapshot
from .graph_evolution_models import GraphEvolutionFactTarget, GraphOfflineReplay
from .graph_evolution_projection import claim_passages
from .graph_evolution_repairs import affected_fields
from .graph_evolution_revert import historical_sources, read_record
from .graph_review_citations import MAX_SUPPORTS
from .integration_requests import REQUEST
from .integration_sync import record
from .models import Release, now
from .object_store import ContentUnavailable
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError, canonical, sha
from .versioning.commits import locked_head, working_analysis
from .versioning.graphs import (
    graph_revision,
    graph_selection_dependencies,
    graph_selection_record,
    graph_workspace,
    update_graph_workspace,
)
from .versioning.models import CommitChange, ProjectCommit, RetentionRoot
from .versioning.service import VersionService
from .versioning.state_tree import StateTree, encode
from .versioning.storage import write_fence

MAX_SNAPSHOT_BYTES = MAX_EVOLUTION_SNAPSHOT_BYTES
ReplayDependency = Literal["workspace", "source_version", "previous_revision", "history_revision",
                           "history_commit", "linked_graph", "prototype_menu"]


class GraphReplayVersion(GraphRecord):
    id: UUID
    root_sha256: GraphDigest


class ReplayJudgment(GraphRecord):
    context_only: list[GraphKey] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    conflict: GraphConflict | None = Field(default=None, exclude_if=lambda v: v is None)
    first_issue: str | None = Field(default=None, exclude_if=lambda v: v is None)
    supplements: list[GraphEvidenceInput] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    inputs: list[GraphKey] = Field(min_length=1)
    members: list[GraphKey] = Field(max_length=MAX_SUPPORTS)
    answerability: Literal["answerable", "insufficient", "conflicting", "unknown"]
    quotes: list[str] = Field(max_length=MAX_SUPPORTS)
    reason: str = Field(min_length=1, max_length=400)


class ReplayReviewEvent(GraphRecord):
    event: ReviewEvent
    inputs: list[GraphKey] = Field(min_length=1)


class ReplayGapMaterials(GraphRecord):
    evidence: list[GraphEvidenceInput]
    progress_note: str | None = Field(default=None, min_length=1, max_length=2000, exclude_if=lambda v: v is None)


class GraphReplayPacket(GraphRecord):
    gap_materials: dict[GraphDigest, ReplayGapMaterials] | None = Field(default=None, exclude_if=lambda v: v is None)
    review_history: dict[GraphDigest, list[ReplayReviewEvent]] | None = Field(default=None, exclude_if=lambda v: v is None)
    gap_invalidations: dict[GraphDigest, Literal["stale", "supplement"]] | None = Field(
        default=None, exclude_if=lambda v: v is None,
    )
    gap_ids: dict[GraphDigest, GraphDigest] | None = Field(default=None, exclude_if=lambda v: v is None)
    gap_judgments: dict[GraphDigest, ReplayJudgment] | None = Field(default=None, exclude_if=lambda v: v is None)
    format: Literal["vks.graph-replay.v1"]
    project_id: UUID
    graph_key: GraphKey
    operation_id: UUID
    source_commit_id: UUID
    release_id: UUID
    release_sha256: GraphDigest
    selection_sha256: GraphDigest
    gap_reviews: dict[GraphDigest, Literal["scope_changed", "proof_changed"]] | None = Field(
        default=None, exclude_if=lambda v: v is None,
    )
    gap_proof_sets: dict[GraphDigest, list[GraphKey]] | None = Field(default=None, exclude_if=lambda v: v is None)
    auto_resolved_gaps: dict[GraphDigest, GraphKey] | None = Field(default=None, exclude_if=lambda v: v is None)
    gap_statuses: dict[GraphDigest, GraphGapStatus] | None = Field(default=None, exclude_if=lambda v: v is None)
    previous_graph_ref: GraphDigest | None = None
    history_graph_refs: list[GraphDigest] = Field(default_factory=list, max_length=4)
    versions: list[GraphReplayVersion] = Field(default_factory=list, max_length=64)
    graph_sha256: GraphDigest
    facts_sha256: GraphDigest
    graph_archive: str = Field(min_length=1, max_length=MAX_GRAPH_ARCHIVE_BYTES)
    facts_archive: str = Field(min_length=1, max_length=MAX_SNAPSHOT_BYTES)

    def decode(self):
        try:
            graph = self.graph_archive.encode("utf-8")
            facts = self.facts_archive.encode("utf-8")
            if len(graph) > MAX_GRAPH_ARCHIVE_BYTES or len(facts) > MAX_SNAPSHOT_BYTES:
                raise DomainError("VKS_LIMIT_EXCEEDED", "离线图谱修订内容超过上限", 413)
            if (sha(graph), sha(facts)) != (self.graph_sha256, self.facts_sha256):
                raise invalid("离线图谱修订内容与摘要不一致")
            archive = StoredGraphProposal.model_validate_json(graph)
            snapshot = _decode_snapshot(facts)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise invalid("离线图谱修订格式无效") from None
        if (archive.preview_id, archive.graph.project_id, archive.graph.graph_key, archive.graph.release_id) != (
            self.operation_id, self.project_id, self.graph_key, self.release_id,
        ) or archive.origin != "authored" or archive.inputs != archive.graph.evidence:
            raise invalid("离线图谱修订身份与载荷不匹配")
        if len(set(self.history_graph_refs)) != len(self.history_graph_refs):
            raise invalid("离线图谱历史依赖重复")
        return archive, snapshot


class GraphReplayReceipt(GraphRecord):
    operation_id: UUID
    graph_key: GraphKey
    source_commit_id: UUID
    selection_sha256: GraphDigest
    state: Literal["waiting", "conflict", "applied"]
    pending: list[ReplayDependency] = Field(default_factory=list)
    commit_id: UUID | None = None
    updated_at: str


def missing():
    return DomainError("VKS_NOT_FOUND", "未找到可读取的离线图谱修订", 404)


def invalid(message):
    return DomainError("VKS_INVALID_INPUT", message, 422)


def replayed_source_commit(versions, s, pid, change, retained_refs=()):
    original = str(change.source_commit_id)
    if s.get(ProjectCommit, original) is not None:
        return versions._commit(s, pid, original)
    replay = s.get(GraphOfflineReplay, (pid, str(change.source_revision_id)))
    if replay and replay.source_commit_id == original and replay.graph_key == change.graph_key and replay.local_commit_id:
        return versions._commit(s, pid, replay.local_commit_id)
    if retained_refs:
        # A source checkpoint can include unrelated edits. Its graph is
        # recoverable from the exact retained selection in a local commit.
        tree = StateTree(versions.service.objects, s)
        matching = []
        for ref in retained_refs:
            archived = tree.record(ref)
            if (archived.get("project_id"), archived.get("graph_key"), archived.get("revision_id")) == (
                pid, change.graph_key, str(change.source_revision_id),
            ):
                matching.append(ref)
        if len(matching) == 1 and (local := _graph_commit(s, pid, change.graph_key, matching[0])):
            return versions._commit(s, pid, local)
    return versions._commit(s, pid, original)


def _graph_commit(s, pid, key, ref):
    return s.scalar(select(CommitChange.commit_id).where(
        CommitChange.project_id == pid, CommitChange.collection == "graphs",
        CommitChange.stable_id == key, CommitChange.after_ref == ref,
        select(RetentionRoot.owner_id).where(
            RetentionRoot.kind == "commit", RetentionRoot.owner_id == CommitChange.commit_id,
        ).exists(),
    ).order_by(CommitChange.sequence).limit(1))


def _revision_bytes(service, s, digest, limit):
    return service.objects.read(digest, session=s, limit=limit).decode("utf-8")


def _release_ids(primary, facts):
    ids = {primary, *(item.origin_release_id for item in facts.evidence_transfers)}
    for group in (*facts.groups, *facts.alternative_groups):
        if group.change.kind == "revert" and group.change.source_release_id:
            ids.add(group.change.source_release_id)
        for field in group.revert_fields:
            ids.update(citation.release_id for citation in (field.before_citation, field.after_citation) if citation)
    return ids


def _require_passages(evolution, s, actor, pid, choices, passages):
    passages = list(passages)
    ids = {str(rid) for item in passages for rid in (item.document_revision_id, item.section_revision_id)}
    chapters = {(doc.id, chapter.id): chapter for doc, _, chapter in
                evolution._sources(s, actor, pid, choices, ids)} if ids else {}
    for item in passages:
        chapter = chapters.get((str(item.document_revision_id), str(item.section_revision_id)))
        if chapter is None or chapter.content[item.start:item.end] != item.quote:
            raise DomainError("VKS_INVALID_EVIDENCE", "离线修订引用与准确章节原文不一致", 422)


class GraphReplay:
    def __init__(self, evolution):
        self.evolution = evolution
        self.service = evolution.service
        self.versions = VersionService(self.service)

    def _verify_supplements(self, s, actor, pid, tree, root, selected):
        from .graph_gap_materials import references
        from .models import Revision

        # Reusing the same immutable reference on two questions is legal.
        # Do not hide conflicting aliases by collapsing them into a dict.
        by_key = {}
        for row in references(selected):
            if by_key.setdefault(row.key, row) != row:
                raise invalid("不同问题的同名证据指向不同来源")
        materials = list(by_key.values())
        refs = supplement_refs(selected)
        if not materials and not refs:
            return
        choices = {eid: row["id"] for eid, row in tree.records(pid, root, "entities")}
        if materials:
            self.evolution._visible(s, actor, pid, choices, materials)
            if any(not r.claim.strip() or r.claim not in s.get(Revision, str(r.section_revision_id)).content
                   for r in materials):
                raise invalid("补证必须逐字来自原文")
        if refs:
            self.evolution._visible(s, actor, pid, choices, refs)

    def export(self, actor, pid, graph_key, commit_id, revision_id):
        with self.evolution.graphs.reading.db() as s:
            self.versions.authorize_read_scope(s, actor, pid, None)
            commit = self.versions._commit(s, pid, str(commit_id))
            tree = StateTree(self.service.objects, s)
            ref = tree.find(pid, commit.root_hash, "graphs", graph_key)
            if not ref:
                raise missing()
            source = read_record(self.evolution, s, actor, pid, tree, ref, graph_key, revision_id=revision_id)
            selected = source.record
            self._verify_supplements(s, actor, pid, tree, commit.root_hash, selected)
            self.evolution.authoring._validate_links(
                s, actor, pid, source.origin, source.graph, existing=True, selection=(tree, commit.root_hash),
            )
            facts = self.evolution._snapshot(s, selected)
            if facts is None:
                raise missing()
            self._verify_snapshot(s, actor, pid, source.origin.choices, facts, set(selected.get("history_graph_refs", ())))
            if replay := s.get(GraphOfflineReplay, (pid, str(revision_id))):
                source_id = replay.source_commit_id if replay.local_commit_id and replay.selection_sha256 == ref else None
            else:
                source_id = None
            source_id = source_id or _graph_commit(s, pid, graph_key, ref)
            if not source_id:
                raise missing()
            versions = []
            for rid in sorted(_release_ids(UUID(source.origin.release.id), facts)):
                row = self.versions._named(s, pid, str(rid))
                if row.storage_format == "state_root":
                    versions.append(GraphReplayVersion(id=rid, root_sha256=row.root_hash))
            return GraphReplayPacket(
                format="vks.graph-replay.v1", project_id=pid, graph_key=graph_key, operation_id=revision_id,
                source_commit_id=source_id, release_id=source.origin.release.id,
                release_sha256=source.origin.release.manifest_sha256,
                review_history=selected.get("review_history"), gap_invalidations=selected.get("gap_invalidations"),
                gap_materials=selected.get("gap_materials"),
                gap_ids=selected.get("gap_ids"), gap_judgments=selected.get("gap_judgments"),
                gap_reviews=selected.get("gap_reviews"), gap_proof_sets=selected.get("gap_proof_sets"),
                auto_resolved_gaps=selected.get("auto_resolved_gaps"), gap_statuses=selected.get("gap_statuses"),
                selection_sha256=ref, previous_graph_ref=selected.get("previous_graph_ref"),
                history_graph_refs=selected.get("history_graph_refs", []), versions=versions,
                graph_sha256=selected["payload_hash"], facts_sha256=selected["evolution_hash"],
                graph_archive=_revision_bytes(self.service, s, selected["payload_hash"], MAX_GRAPH_ARCHIVE_BYTES),
                facts_archive=_revision_bytes(self.service, s, selected["evolution_hash"], MAX_SNAPSHOT_BYTES),
            )

    def _verify_snapshot(self, s, actor, pid, choices, facts, history_refs):
        groups = [*facts.groups, *facts.alternative_groups]
        passages = [passage for group in groups for passage in claim_passages(group.change)]
        passages.extend(item.passage for group in groups for item in group.supplementary_sources)
        transfers = defaultdict(list)
        for row in facts.evidence_transfers:
            transfers[row.origin_release_id].append(row)
            if row.current_passage:
                passages.append(row.current_passage)
        _require_passages(self.evolution, s, actor, pid, choices, passages)
        self.evolution._visible(s, actor, pid, choices, self.evolution._refs(groups))
        for rid, rows in transfers.items():
            _, _, original_choices = self.evolution._release(s, actor, pid, rid)
            self.evolution._visible(s, actor, pid, original_choices, [item.original for item in rows])
            _require_passages(self.evolution, s, actor, pid, original_choices,
                              (item.previous_passage for item in rows if item.previous_passage))
        cited = defaultdict(list)
        for group in groups:
            for field in group.revert_fields:
                for citation in (field.before_citation, field.after_citation):
                    if citation and citation.passage:
                        cited[citation.release_id].append(citation.passage)
        for rid, excerpts in cited.items():
            _, _, original_choices = self.evolution._release(s, actor, pid, rid)
            _require_passages(self.evolution, s, actor, pid, original_choices, excerpts)
        used = set()
        for group in groups:
            if group.change.kind != "revert":
                continue
            matched = historical_sources(
                self.evolution, s, actor, pid, group.change, references=True, retained_refs=history_refs,
            )
            used.update(item.ref for item in matched if item)
        if used != history_refs:
            raise invalid("离线图谱修订缺少准确的历史来源")

    def _authorize(self, s, actor, pid):
        self.versions._authorize(s, actor, pid, "knowledge:edit")

    def _row(self, s, actor, pid, identity):
        row = s.get(GraphOfflineReplay, (pid, str(identity)))
        if row is None or row.actor_id != actor.id:
            raise missing()
        return row

    @staticmethod
    def _result(row, state, *, pending=(), commit_id=None):
        return GraphReplayReceipt(
            operation_id=row.operation_id, graph_key=row.graph_key, source_commit_id=row.source_commit_id,
            selection_sha256=row.selection_sha256, state=state, pending=list(pending), commit_id=commit_id, updated_at=now(),
        ).model_dump(mode="json")

    def get(self, actor, pid, identity):
        with self.evolution.graphs.reading.db() as s:
            self._authorize(s, actor, pid)
            return self._row(s, actor, pid, identity).result

    def history(self, actor, pid, limit):
        with self.evolution.graphs.reading.db() as s:
            self._authorize(s, actor, pid)
            rows = s.scalars(select(GraphOfflineReplay).where(
                GraphOfflineReplay.project_id == pid, GraphOfflineReplay.actor_id == actor.id,
            ).order_by(GraphOfflineReplay.updated_at.desc(), GraphOfflineReplay.operation_id.desc()).limit(limit))
            return [row.result for row in rows]

    def submit(self, actor, pid, packet):
        with self.evolution.authoring.generator._write_session(pid) as s:
            self._authorize(s, actor, pid)
            if str(packet.project_id) != pid:
                raise invalid("离线图谱修订属于另一个项目")
            locked_head(s, pid)
            write_fence(s)
            value = packet.model_dump(mode="json")
            digest = sha(canonical(value))
            identity = str(packet.operation_id)
            row = s.get(GraphOfflineReplay, (pid, identity))
            if row:
                if row.actor_id != actor.id:
                    raise missing()
                if row.packet_sha256 != digest:
                    raise DomainError("VKS_IDEMPOTENCY_CONFLICT", "离线操作编号已绑定其他内容", 409)
                if row.local_commit_id:
                    return row.result
            else:
                row = GraphOfflineReplay(
                    project_id=pid, operation_id=identity, actor_id=actor.id, graph_key=packet.graph_key,
                    source_commit_id=str(packet.source_commit_id), selection_sha256=packet.selection_sha256,
                    packet_sha256=digest, packet=value,
                )
                s.add(row)
            return self._attempt(s, actor, pid, row, packet)

    def retry(self, actor, pid, identity):
        with self.evolution.authoring.generator._write_session(pid) as s:
            self._authorize(s, actor, pid)
            locked_head(s, pid)
            write_fence(s)
            row = self._row(s, actor, pid, identity)
            if row.local_commit_id:
                return row.result
            return self._attempt(s, actor, pid, row, GraphReplayPacket.model_validate(row.packet))

    def _release_dependencies(self, s, actor, pid, packet, facts):
        ids = _release_ids(packet.release_id, facts)
        versions = {version.id: version for version in packet.versions}
        if len(versions) != len(packet.versions) or not versions.keys() <= ids:
            raise invalid("离线包包含重复或无关的资料版本")
        missing_versions = []
        for rid in sorted(ids):
            row = s.get(Release, str(rid))
            details = versions.get(rid)
            if row is not None:
                if row.project_id != pid or (details and row.root_hash != details.root_sha256):
                    raise invalid("离线图谱资料依赖的项目或摘要不一致")
                continue
            if details is None:
                return False
            if rid == packet.release_id and details.root_sha256 != packet.release_sha256:
                raise invalid("离线图谱来源保存版摘要不一致")
            commit_id = s.scalar(select(ProjectCommit.id).join(
                RetentionRoot, (RetentionRoot.kind == "commit") & (RetentionRoot.owner_id == ProjectCommit.id),
            ).where(ProjectCommit.project_id == pid, ProjectCommit.root_hash == details.root_sha256)
                .order_by(ProjectCommit.sequence).limit(1))
            if commit_id is None:
                return False
            missing_versions.append((details, commit_id))
        for details, commit_id in missing_versions:
            rid = str(details.id)
            s.add(Release(
                id=rid, project_id=pid, release_no=f"v5-{rid}", change_note="离线图谱依据版本",
                published_by=actor.id, storage_format="state_root", commit_id=commit_id, root_hash=details.root_sha256,
            ))
            s.add(RetentionRoot(kind="release", owner_id=rid, root_hash=details.root_sha256))
            record(s, pid, "release", rid, role="named", digest=details.root_sha256)
        if missing_versions:
            s.flush()
        return True

    def _attempt(self, s, actor, pid, row, packet):
        archive, facts = packet.decode()
        with s.begin_nested() as publication:
            outcome = self._replay(s, actor, pid, row, packet, archive, facts)
            if outcome["state"] != "applied":
                publication.rollback()
        if outcome["state"] != "applied":
            s.info["vks_sync_pending_error"] = (
                "VKS_DEPENDENCY_UNAVAILABLE" if outcome["state"] == "waiting" else "VKS_VERSION_CONFLICT"
            )
        row.result = outcome
        row.updated_at = outcome["updated_at"]
        row.local_commit_id = outcome["commit_id"]
        if row.local_commit_id:
            row.packet = None
        return outcome

    def _replay(self, s, actor, pid, row, packet, archive, facts):
        if os.getenv("VKS_GRAPH_EVOLUTION_APPLY", "1") == "0":
            raise DomainError("VKS_STATE_CONFLICT", "关联图谱变更应用已暂停", 409)
        head = locked_head(s, pid)
        analysis = working_analysis(s, pid)
        tree = StateTree(self.service.objects, s)
        root = s.get(ProjectCommit, head.head_commit_id).root_hash if head else None

        def waiting(dependency):
            return self._result(row, "waiting", pending=[dependency])

        if analysis is None or not graph_workspace(tree, pid, root):
            return waiting("workspace")
        if not self._release_dependencies(s, actor, pid, packet, facts):
            return waiting("source_version")
        origin_analysis, release, choices = self.evolution._release(s, actor, pid, packet.release_id)
        if packet.release_sha256 != release.manifest_sha256 or archive.graph.manifest_sha256 != release.manifest_sha256:
            raise invalid("离线图谱来源保存版摘要不一致")
        for ref in set(packet.history_graph_refs) | ({packet.previous_graph_ref} if packet.previous_graph_ref else set()):
            try:
                read_record(self.evolution, s, actor, pid, tree, ref, packet.graph_key)
            except ContentUnavailable:
                return waiting("previous_revision" if ref == packet.previous_graph_ref else "history_revision")
        for group in facts.groups:
            if group.change.kind != "revert" or not group.change.source_commit_id:
                continue
            try:
                replayed_source_commit(self.versions, s, pid, group.change, packet.history_graph_refs)
            except DomainError as error:
                if error.status == 404 or error.code == "VKS_CONTENT_PRUNED":
                    return waiting("history_commit")
                raise
        graph = archive.graph
        selected = graph_selection_record(pid, archive, packet.graph_sha256)
        selected.update(menu=graph.menu.model_dump(mode="json", exclude={"kind"}), evolution_hash=packet.facts_sha256)
        from .business_graphs import graph_gap_key

        keys = {graph_gap_key(graph.graph_key, gap) for gap in graph.gaps}
        if packet.gap_invalidations is not None:
            if any((packet.gap_statuses or {}).get(key) != "待验证" for key in packet.gap_invalidations):
                raise invalid("失效原因与冻结状态不一致")
            selected["gap_invalidations"] = packet.gap_invalidations
        if packet.gap_ids is not None:
            if packet.gap_ids.keys() != keys or len(set(packet.gap_ids.values())) != len(keys):
                raise invalid("问题标识与图谱不一致")
            selected["gap_ids"] = packet.gap_ids
        from .graph_gap_materials import composed, material_keys

        if packet.gap_materials is not None:
            if not packet.gap_ids or packet.gap_materials.keys() - keys:
                raise invalid("题级补证与图谱问题标识不一致")
            selected["gap_materials"] = {k: v.model_dump(mode="json") for k, v in packet.gap_materials.items()}
            composed(graph, selected)
        if packet.auto_resolved_gaps is not None:
            if (packet.auto_resolved_gaps.keys() - keys
                    or any(v not in {item.key for item in graph.evidence} | material_keys(selected, k)
                           for k, v in packet.auto_resolved_gaps.items())):
                raise invalid("核实依据与图谱问题或章节不一致")
            selected["auto_resolved_gaps"] = packet.auto_resolved_gaps
        if packet.gap_proof_sets is not None:
            allowed = {item.key for item in graph.evidence}
            for gap, members in packet.gap_proof_sets.items():
                if (gap not in keys or gap in (packet.auto_resolved_gaps or {})
                        or len(members) < 2 or members != sorted(set(members)) or set(members) - allowed - material_keys(selected, gap)):
                    raise invalid("联合核实依据与图谱问题或章节不一致")
            selected["gap_proof_sets"] = packet.gap_proof_sets
        if packet.review_history is not None:
            if packet.review_history.keys() - keys:
                raise invalid("核实历史与缺口不一致")
            selected["review_history"] = {
                k: [event.model_dump(mode="json") for event in events] for k, events in packet.review_history.items()
            }
        if packet.gap_judgments is not None:
            from .graph_proofs import proof_keys, proof_map
            allowed = {item.key for item in graph.evidence}
            for gap, item in packet.gap_judgments.items():
                if item.conflict and (item.answerability != "conflicting" or any(
                    row.evidence_key not in item.inputs for row in (item.conflict.cited, item.conflict.opposing)
                    if not row.target_path
                )):
                    raise invalid("冲突引文与核实输入不一致")
                extra = {ref.key for ref in item.supplements or ()}
                proof = set(proof_keys(proof_map(selected).get(gap)))
                if (gap not in keys or set(item.inputs) - allowed - material_keys(selected, gap) - extra or set(item.members) - set(item.inputs)
                        or extra & (allowed | material_keys(selected, gap)) or extra - set(item.inputs) or (extra and proof)
                        or set(item.context_only or ()) - set(item.inputs)
                        or set(item.context_only or ()).intersection(item.members)
                        or len(item.members) != len(item.quotes)
                        or (item.answerability == "answerable" and (
                            not item.members or (not extra and set(item.members) != proof)))):
                    raise invalid("核实结论与引用范围不一致")
            selected["gap_judgments"] = {k: v.model_dump(mode="json") for k, v in packet.gap_judgments.items()}
        self._verify_supplements(s, actor, pid, tree, root, selected)
        if packet.gap_reviews is not None:
            if packet.gap_reviews.keys() - keys:
                raise invalid("图谱复核原因与当前问题不一致")
            selected["gap_reviews"] = packet.gap_reviews
        if packet.gap_statuses is not None:
            if packet.gap_statuses.keys() - keys:
                raise invalid("冻结状态与图谱问题不一致")
            selected["gap_statuses"] = packet.gap_statuses
        if packet.previous_graph_ref:
            selected["previous_graph_ref"] = packet.previous_graph_ref
        if packet.history_graph_refs:
            selected["history_graph_refs"] = packet.history_graph_refs
        origin_row = s.get(Release, str(packet.release_id))
        verify = {"format": "vks.record.v1", "value": selected,
                  "dependencies": sorted(set(graph_selection_dependencies(selected, origin_row)))}
        if sha(encode(verify)) != packet.selection_sha256:
            raise invalid("离线图谱选择摘要不一致")

        self._verify_snapshot(s, actor, pid, choices, facts, set(packet.history_graph_refs))
        if commit_id := _graph_commit(s, pid, packet.graph_key, packet.selection_sha256):
            return self._result(row, "applied", commit_id=commit_id)
        current = tree.find(pid, root, "graphs", packet.graph_key)
        if current != packet.previous_graph_ref:
            return self._result(row, "conflict")
        if any(not tree.find(pid, root, "graphs", item.target_graph_key)
               for item in graph.impacts if item.target_graph_key != graph.graph_key):
            return waiting("linked_graph")
        target = SimpleNamespace(analysis=origin_analysis, release=release, choices=choices)
        page = self.evolution.graphs._menu_page(s, actor, pid, choices, graph.menu)
        active = self.evolution.graphs._active_choices(s, actor, pid)
        active_pages = self.evolution.graphs.previews._html_pages(
            s, actor, pid, active, package_key=str(graph.menu.package_key),
        )
        if page is None or sum(self.evolution.graphs._same_menu_slot(item, page) for item in active_pages) != 1:
            return waiting("prototype_menu")
        self.evolution.authoring._validate_links(s, actor, pid, target, graph, selection=(tree, root))
        self.evolution._visible(s, actor, pid, active, graph.evidence)
        if current is None:
            for key, other in tree.records(pid, root, "graphs"):
                if key == graph.graph_key:
                    continue
                menu = graph_revision(self.service, s, pid, other).graph.menu
                if menu.package_key != graph.menu.package_key:
                    continue
                _, _, other_choices = self.evolution._release(s, actor, pid, other["release_id"])
                other_page = self.evolution.graphs._menu_page(s, actor, pid, other_choices, menu)
                if other_page is not None and self.evolution.graphs._same_menu_slot(other_page, page):
                    return self._result(row, "conflict")

        review_entries = {}
        if current:
            from .assessment_inheritance import review_index
            from .graph_review_recovery import prepare_reviews
            from .graph_review_sources import write_equivalence

            prior = tree.record(current)
            before = graph_revision(self.service, s, pid, prior).graph
            equivalent = write_equivalence(self.evolution.graphs, s, actor, pid, choices)
            from .graph_gap_materials import carry

            expected = {"gap_ids": selected.get("gap_ids", {})}
            carry(before, graph, prior, expected)
            for k, entry in expected.get("gap_materials", {}).items():
                if selected.get("gap_materials", {}).get(k) != entry:
                    raise invalid("离线回放不能丢失或改写原题补证")
            # The portable selection is immutable. Reject an unexplained loss
            # instead of silently rewriting its authenticated digest.
            review_entries = prepare_reviews(
                self.evolution.graphs, s, actor, pid, choices, before, graph,
                prior, selected, review_index(tree, pid, root), equivalent,
            )

        for content in (packet.graph_archive, packet.facts_archive):
            self.service.objects.put(s, content.encode("utf-8"))
        fields = affected_fields(graph)
        for link in facts.fact_targets:
            element = fields.get((link.element_kind, link.element_key))
            if element is None or link.evidence_key not in element.remaining_evidence_keys:
                raise invalid("离线事实映射与图谱元素或证据不一致")
            s.add(GraphEvolutionFactTarget(
                project_id=pid, graph_revision_id=row.operation_id, graph_key=packet.graph_key,
                fact_id=link.fact.id, fact_digest=link.fact.digest, element_kind=link.element_kind,
                element_key=link.element_key, field_path=link.field_path,
            ))
        from .graph_progress_outline import record_published
        from .graph_read_facts import prime_inputs

        record_published(s, packet.graph_sha256, archive)
        prime_inputs(self.service, s, release, [archive])
        receipt = update_graph_workspace(
            self.service, s, pid, actor.id, [selected], kind="graph.offline_replay", operation_id=row.operation_id,
            review_entries=review_entries,
        )
        record(s, pid, "graph", row.operation_id, stable_id=packet.graph_key, scope_id=release.id, digest=packet.graph_sha256)
        self.service.audit(s, actor, pid, "graph.offline_replay", row.operation_id, metadata={
            "source_commit_id": row.source_commit_id, "selection_sha256": row.selection_sha256,
        })
        return self._result(row, "applied", commit_id=receipt["commit_id"])


def bind_replay_operation(pid, identity):
    if (context := REQUEST.get()) and context.sync:
        context.write_scope = f"POST /api/v5/projects/{pid}/graph-evolution/offline-replays/{identity}"
        if not context.explicit_operation:
            context.write_key = str(identity)


def install_graph_replay(app, evolution, actor, envelope, prefix):
    service = GraphReplay(evolution)
    Principal = Annotated[Actor, Depends(actor)]
    routes = prefix + "/offline-replays"

    @app.get(prefix + "/revisions/{revision_id}/offline-package", response_model=PrototypeEnvelope[GraphReplayPacket])
    def export_graph_replay(pid: UUID, revision_id: UUID, request: Request, a: Principal,
                            commit_id: UUID, graph_key: Annotated[GraphKey, Query()]):
        return envelope(request, service.export(a, str(pid), graph_key, commit_id, revision_id))

    @app.post(routes, response_model=PrototypeEnvelope[GraphReplayReceipt])
    def stage_graph_replay(pid: UUID, form: GraphReplayPacket, request: Request, a: Principal):
        bind_replay_operation(pid, form.operation_id)
        return envelope(request, service.submit(a, str(pid), form))

    @app.get(routes, response_model=PrototypeEnvelope[list[GraphReplayReceipt]])
    def list_graph_replays(pid: UUID, request: Request, a: Principal, limit: Annotated[int, Query(ge=1, le=50)] = 25):
        return envelope(request, service.history(a, str(pid), limit))

    @app.get(routes + "/{operation_id}", response_model=PrototypeEnvelope[GraphReplayReceipt])
    def read_graph_replay(pid: UUID, operation_id: UUID, request: Request, a: Principal):
        return envelope(request, service.get(a, str(pid), operation_id))

    @app.post(routes + "/{operation_id}/retry", response_model=PrototypeEnvelope[GraphReplayReceipt])
    def retry_graph_replay(pid: UUID, operation_id: UUID, request: Request, a: Principal):
        bind_replay_operation(pid, operation_id)
        return envelope(request, service.retry(a, str(pid), operation_id))
