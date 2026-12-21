"""Prepare immutable final document states and publish bounded dependency groups."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select

from .document_change_set_contracts import ChangeSetPrepare
from .document_change_set_models import DocumentChangeSet
from .document_references import (
    Resolver,
    _declarations,
    _load_documents,
    _visible_endpoints,
    body_hash,
    prepare_source_declarations,
    refresh_index,
    signature,
)
from .documents import DocumentService, digest, fail
from .knowledge_maintenance_events import record_document_change
from .knowledge_workbench_scope import build_scope
from .models import Analysis, Credential, DocumentReferenceIndex, Entity, Revision, Selection, now, uid
from .reading import ReadingService
from .service import DomainError, canonical

NOT_FOUND = "未找到可访问的批量修改或资料"
MAX_MARKDOWN_BYTES = 2 * 1024 * 1024
MAX_PLAN_PAGE_BYTES = 128 * 1024 - 512
PLAN_REFERENCE_PAGE_BYTES = 24 * 1024
TERMINAL = {"applied", "partially_applied", "conflict", "cancelled", "failed"}


def conflict(message, **details):
    fail("VKS_VERSION_CONFLICT", message, 412, details or None)


def receipt(group_id, status, *, revisions=(), version=None, code=None):
    return {
        "group_id": group_id, "status": status, "new_revision_ids": list(revisions),
        "selection_version": version, "error_code": code,
    }


def encoded_bytes(value):
    return len(canonical(value).encode())


def _without_quote(ref):
    return {key: value for key, value in ref.items() if key != "quote"}


def _reference_page(items, offset, compact):
    page, bytes_left = [], PLAN_REFERENCE_PAGE_BYTES
    for item in items[offset:]:
        size = encoded_bytes(item) + 1
        if size > bytes_left:
            if page:
                break
            item = compact(item)
            size = encoded_bytes(item) + 1
        page.append(item)
        bytes_left -= size
    end = offset + len(page)
    return page, end if end < len(items) else None


@dataclass
class ProjectedBatch:
    edits: dict
    metadata: dict
    dependencies: dict
    evidence: dict
    fingerprints: dict


class ChangeSetService:
    def __init__(self, service):
        self.service = service
        self.documents = DocumentService(service)

    def _analysis(self, s, actor, pid, aid, *, write=False):
        if actor.human and actor.credential_id:
            credential = s.get(Credential, actor.credential_id)
            if (
                not credential or credential.actor_id != actor.id or credential.revoked or credential.expires_at <= now()
            ):
                fail("VKS_UNAUTHENTICATED", "会话或令牌已失效", 401)
        self.service.require(s, actor, pid, "knowledge:edit")
        analysis = s.get(Analysis, aid, with_for_update=write, populate_existing=write)
        if analysis is None or analysis.project_id != pid:
            fail("VKS_NOT_FOUND", NOT_FOUND, 404)
        return analysis

    def _revision(self, s, actor, pid, rid, entity_id=None):
        row = s.get(Revision, rid)
        if (
            row is None or row.project_id != pid or (entity_id and row.entity_id != entity_id)
            or not self.service._visible_revision(s, actor, pid, row)
        ):
            fail("VKS_NOT_FOUND", NOT_FOUND, 404)
        return row

    def _record(self, s, actor, pid, change_set_id, *, lock=False):
        record = s.get(DocumentChangeSet, change_set_id)
        if record is None or record.project_id != pid or record.actor_id != actor.id:
            fail("VKS_NOT_FOUND", NOT_FOUND, 404)
        analysis = self._analysis(s, actor, pid, record.analysis_set_id, write=lock)
        if lock:
            s.refresh(record, with_for_update=True)
        self._reauthorize(s, actor, record)
        return record, analysis

    def _reauthorize(self, s, actor, record):
        plan = record.plan_json
        ids = {item["base_revision_id"] for item in plan["writes"]}
        ids.update(plan.get("restore", {}).values())
        ids.update(row["revision_id"] for row in plan.get("generation_receipt", {}).get("input_revision_provenance", []))
        ids.update(ref["document_revision_id"] for ref in plan["read_set"])
        ids.update(ref["section_revision_id"] for ref in plan["read_set"] if ref.get("section_revision_id"))
        receipts = record.execution_json.get("receipts", [])
        ids.update(rid for item in receipts for rid in item["new_revision_ids"])
        ids.update(item["current_revision_id"] for item in receipts if item.get("current_revision_id"))
        visible = _visible_endpoints(self.service, s, actor, record.project_id, (), extra_ids=ids, load_body=False)
        if ids != visible.keys():
            fail("VKS_NOT_FOUND", NOT_FOUND, 404)
        for pack_id in plan.get("pack_ids", []):
            self._pack(s, actor, record.project_id, pack_id, current=False)
        for aid in sorted({aid for item in plan["writes"] for aid in item.get("assessment_ids", [])}):
            self._assessment(s, actor, record.project_id, aid, current=False)
        for operation in plan["reference_operations"]:
            self._assessment(
                s, actor, record.project_id, operation["assessment_id"], target=operation["expected_target_before"],
                current=False,
            )

    def _pack(self, s, actor, pid, pack_id, *, current):
        from .knowledge_evidence import _pack_payload, require_current_evidence_pack

        if current:
            return require_current_evidence_pack(self.service, s, actor, pid, pack_id)
        pack = _pack_payload(self.service, s, actor, pid, pack_id)
        for item in pack["items"]:
            source = item["source"]
            self._revision(s, actor, pid, source["document_revision_id"], source["document_id"])
            if sid := source.get("section_revision_id"):
                self._revision(s, actor, pid, sid)
        return pack

    def _assessment(self, s, actor, pid, assessment_id, *, target=None, current):
        from .knowledge_assessments import require_current_assessment

        return require_current_assessment(
            self.service, s, actor, pid, assessment_id, target=target, current=current,
        )

    def _source(self, s, actor, analysis, write):
        eid = write["document_id"]
        entity = s.get(Entity, eid)
        if not entity or entity.type != "document" or entity.project_id != analysis.project_id:
            fail("VKS_NOT_FOUND", NOT_FOUND, 404)
        selected = s.get(Selection, (analysis.id, eid))
        if selected is None or selected.entity_revision_id != write["base_revision_id"]:
            conflict("文档已更新，请重新准备批次", document_id=eid)
        revision = self._revision(s, actor, analysis.project_id, selected.entity_revision_id, eid)
        if revision.metadata_json.get("row_version", 1) != write["row_version"] or body_hash(revision) != write["expected_body_sha256"]:
            conflict("文档版本或正文摘要已变化", document_id=eid)
        return entity, revision

    def _root_ref(self, scope, source, section=None, composite=None):
        return {
            "document_id": source.entity.id,
            "document_revision_id": source.revision.id,
            "document_key": source.entity.stable_key,
            "section_revision_id": section.id if section else None,
            "section_key": source.section_keys_by_id[section.id] if section else None,
            "content_sha256": body_hash(section or source.revision),
            "composite_content_fingerprint": composite,
            "source_scope": scope,
            "scope_relation": "root",
        }

    @staticmethod
    def _embed_projection(service, s, actor, analysis, resolver, source, section=None):
        from .document_embeds import may_have_embeds, projected_embed_dependencies

        if not may_have_embeds(source.revision):
            return {"dependency_document_ids": [], "composite_content_fingerprint": None, "final_content_fingerprint": None}
        return projected_embed_dependencies(
            service, s, actor, analysis, resolver, source,
            section_revision_id=section.id if section else None,
        )

    @staticmethod
    def _embed_inputs(projection):
        direct = set()
        pinned = []
        pending = list(projection.get("items", []))
        while pending:
            item = pending.pop()
            pending.extend(item["dependencies"])
            if target := item.get("target"):
                if target["scope_relation"] == "root":
                    direct.add(target["document_id"])
                else:
                    pinned.append(target)
        return direct, pinned

    def _project(self, s, actor, analysis, scope, writes, operations, restore, *, bounded=True):
        """
        Build every final anchor before resolving any edits. Views have stable
        logical chapter identities and exact bodies but no selected revisions.
        """
        edits = {}
        by_source = defaultdict(list)
        for operation in operations:
            by_source[operation["source_document_id"]].append(operation)

        total_bytes = 0
        for write in writes:
            entity, revision = self._source(s, actor, analysis, write)
            restored = self._revision(s, actor, analysis.project_id, restore[entity.id], entity.id) if entity.id in restore else None
            markdown = write["markdown"] if write.get("markdown") is not None else revision.content
            total_bytes += len(markdown.encode())
            if bounded and total_bytes > MAX_MARKDOWN_BYTES:
                fail("VKS_LIMIT_EXCEEDED", "一个变更集的最终正文不能超过 2 MiB", 413)
            reference_patches = list(write["reference_patches"])
            for op in by_source[entity.id]:
                target = op["expected_target_before"]
                reference_patches.append({
                    "op": "acknowledge_content",
                    "reference_id": op["reference_id"],
                    "expected_source_declaration_sha256": op["expected_source_declaration_sha256"],
                    "expect_target": {key: target[key] for key in (
                        "document_revision_id", "section_revision_id", "content_sha256",
                    )},
                })
            edits[entity.id] = self.documents.prepare_draft(
                s, actor, analysis, entity, revision,
                {
                    **write, "markdown": markdown, "reference_patches": reference_patches, "batch": True,
                    "locked_section_ids": revision.metadata_json.get("locked_section_ids", []),
                },
                restore=restored,
            )

        source_keys = {edit.source.entity.stable_key for edit in edits.values()}
        catalog, _ = _load_documents(self.service, s, analysis)
        external = [doc for doc in catalog if doc.entity.stable_key not in source_keys]
        prepared = {
            eid: prepare_source_declarations(edit.source, edit.previous, unchanged=edit.metadata_only)
            for eid, edit in edits.items() if edit.restore_revision is None
        }
        before = Resolver([*external, *(edit.previous for edit in edits.values())])
        after = Resolver([*external, *(edit.source for edit in edits.values())])
        acknowledgement_targets = defaultdict(dict)
        metadata = {}
        for eid, edit in edits.items():
            targets = acknowledgement_targets[eid]

            def capture(_old, target, section, final_target, final_section, patch, *, pending=targets):
                pending[patch["reference_id"]] = target, section, final_target, final_section

            metadata[eid] = self.documents.validate_draft(
                s, actor, analysis, edit, before=before, after=after,
                acknowledge=capture, prepared=prepared.get(eid),
            )

        dependencies, evidence, fingerprints = {}, {}, {}
        before_by_id = {row.entity.id: row for row in before.documents.values()}
        for eid, edit in edits.items():
            rows = [self._root_ref(scope, edit.previous)]
            depended_on = {eid}
            observations = []
            for label, resolver, source in (("before", before, edit.previous), ("after", after, edit.source)):
                for declaration in _declarations(source):
                    if declaration["excluded"]:
                        continue
                    state, _, target, section, candidates = resolver.resolve(source, declaration)
                    endpoints = [(target, section)] if target is not None else candidates
                    visible = []
                    for doc, target_section in endpoints:
                        depended_on.add(doc.entity.id)
                        baseline = before_by_id[doc.entity.id]
                        base_section = baseline.sections.get(doc.section_keys_by_id[target_section.id]) if target_section else None
                        if self.service._visible_revision(s, actor, analysis.project_id, baseline.revision) and (
                            base_section is None
                            or self.service._visible_revision(s, actor, analysis.project_id, base_section)
                        ):
                            rows.append(self._root_ref(scope, baseline, base_section))
                            visible.append((doc.entity.id, doc.section_keys_by_id[target_section.id] if target_section else None))
                    observations.append((label, declaration["id"], state, sorted(visible, key=lambda item: (item[0], item[1] or ""))))
                embedding = self._embed_projection(self.service, s, actor, analysis, resolver, source)
                embedded_documents, pinned_evidence = self._embed_inputs(embedding)
                depended_on.update(embedded_documents)
                rows.extend(pinned_evidence)
                if label == "before" and embedding["composite_content_fingerprint"] is not None:
                    rows[0] = self._root_ref(scope, source, composite=embedding["composite_content_fingerprint"])
                observations.append((label, "embed", embedding["final_content_fingerprint"]))

            for doc_id in sorted(depended_on):
                doc = before_by_id.get(doc_id)
                if doc and doc_id != eid and self.service._visible_revision(s, actor, analysis.project_id, doc.revision):
                    rows.append(self._root_ref(scope, doc))
            for op in by_source[eid]:
                target, section, final_target, final_section = acknowledgement_targets[eid][op["reference_id"]]
                initial_embedding = self._embed_projection(self.service, s, actor, analysis, before, target, section)
                final_embedding = self._embed_projection(self.service, s, actor, analysis, after, final_target, final_section)
                initial = self._root_ref(scope, target, section, initial_embedding["composite_content_fingerprint"])
                expected = op["expected_target_before"]
                for key in (
                    "document_id", "document_revision_id", "section_revision_id", "section_key", "content_sha256",
                    "composite_content_fingerprint", "scope_relation",
                ):
                    if initial[key] != expected.get(key):
                        conflict("引用原目标或嵌入依据已变化", document_id=eid)
                expected_after = op["expected_target_after"]
                target_hash = body_hash(final_section or final_target.revision)
                actual_after = {
                    "document_id": final_target.entity.id,
                    "section_key": final_target.section_keys_by_id[final_section.id] if final_section else None,
                    "content_sha256": target_hash,
                    "composite_content_fingerprint": final_embedding["final_content_fingerprint"] or target_hash,
                }
                if expected_after is None:
                    op["expected_target_after"] = actual_after
                elif expected_after != actual_after:
                    conflict("引用确认与本批次最终目标不匹配", document_id=eid)
                for embedding in (initial_embedding, final_embedding):
                    embedded_documents, pinned_evidence = self._embed_inputs(embedding)
                    depended_on.update(embedded_documents)
                    rows.extend(pinned_evidence)
                rows.append(initial)
            dependencies[eid] = {
                doc_id: before_by_id[doc_id].revision.id
                for doc_id in sorted(depended_on) if doc_id in before_by_id
            }
            evidence[eid] = rows
            edit_facts = {
                "body": body_hash(edit.source.revision),
                "sections": [(key, body_hash(chapter)) for key, chapter in edit.source.sections.items()],
                "references": signature(_declarations(edit.source)),
                "properties": metadata[eid].get("knowledge_properties"),
                "embeds": observations,
            }
            fingerprints[eid] = signature(edit_facts)
        return ProjectedBatch(edits, metadata, dependencies, evidence, fingerprints)

    @staticmethod
    def _groups(projection, invariants, mode):
        seeds = set(projection.edits)
        neighbors = {eid: (projection.dependencies[eid].keys() & seeds) - {eid} for eid in seeds}
        for eid, adjacent in list(neighbors.items()):
            for other in adjacent.copy():
                neighbors[other].add(eid)
        artificial = set()
        for group in invariants:
            artificial.update(group)
            for eid in group:
                neighbors[eid].update(set(group) - {eid})
        if mode == "atomic":
            return [ChangeSetService._group(seeds, projection, False)]
        groups = []
        while seeds:
            members, to_visit = set(), [min(seeds)]
            while to_visit:
                eid = to_visit.pop()
                if eid not in members:
                    members.add(eid)
                    to_visit.extend(neighbors[eid] - members)
            seeds -= members
            groups.append(ChangeSetService._group(members, projection, bool(members & artificial)))
        return groups

    @staticmethod
    def _group(ids, projection, invariant):
        ordered = sorted(ids)
        return {
            "group_id": signature(ordered)[:24],
            "document_ids": ordered,
            "dependency_kind": "explicit_invariant" if invariant else "weak_component",
            "final_content_fingerprint": signature([(eid, projection.fingerprints[eid]) for eid in ordered]),
        }

    def _check_evidence(self, s, actor, analysis, ref, scope, *, constructing=False):
        from .knowledge_evidence import validate_evidence_ref

        source_scope = ref["source_scope"]
        if ref["scope_relation"] == "root":
            if source_scope.get("analysis_set_id") != analysis.id:
                fail("VKS_INVALID_INPUT", "批次依据需要来自准确的草稿或固定依赖")
            if constructing and source_scope["scope_fingerprint"] != scope["scope_fingerprint"]:
                conflict("批次依据的草稿范围已变化")
            selected = s.get(Selection, (analysis.id, ref["document_id"]))
            if selected is None or selected.entity_revision_id != ref["document_revision_id"]:
                conflict("批次依赖的源修订已变化")
            if not constructing:
                ref = dict(ref, source_scope=build_scope(self.service, s, analysis, None))
        validate_evidence_ref(self.service, s, actor, analysis.project_id, ref)

    def _validate_read_inputs(self, s, actor, analysis, scope, writes, operations, refs, *, constructing=False):
        pid = analysis.project_id
        pack_ids = {pack_id for write in writes for pack_id in write.get("evidence_pack_ids", [])}
        for pack_id in sorted(pack_ids):
            self._pack(s, actor, pid, pack_id, current=True)
        for aid in sorted({aid for write in writes for aid in write.get("assessment_ids", [])}):
            self._assessment(s, actor, pid, aid, current=True)
        for ref in refs:
            self._check_evidence(s, actor, analysis, ref, scope, constructing=constructing)
        for op in operations:
            self._check_evidence(s, actor, analysis, op["expected_target_before"], scope, constructing=constructing)
            self._assessment(s, actor, pid, op["assessment_id"], target=op["expected_target_before"], current=True)
        return sorted(pack_ids)

    def reference_operations(self, s, actor, analysis, scope, payload):
        operations = list(payload["reference_operations"])
        pid = analysis.project_id
        judgments = {}
        for intent in payload.get("acknowledgement_intents", []):
            row = s.get(DocumentReferenceIndex, (analysis.id, intent["reference_id"]))
            if (
                row is None or row.excluded or row.resolution_status != "resolved"
                or row.source_document_id != intent["source_document_id"]
            ):
                fail("VKS_TARGET_UNAVAILABLE", "当前草稿中无法确认该引用", 404)
            self._revision(s, actor, pid, row.source_document_revision_id, row.source_document_id)
            assessment_id = intent["assessment_id"]
            if assessment_id not in judgments:
                judgments[assessment_id] = self._assessment(s, actor, pid, assessment_id, current=True)
            evidence = next((
                ref for ref in judgments[assessment_id]["evidence_refs"]
                if ref["document_revision_id"] == row.target_document_revision_id
                and ref.get("section_revision_id") == row.target_section_revision_id
            ), None)
            if evidence is None:
                fail("VKS_INVALID_EVIDENCE", "判断未引用该引用的当前准确目标", 422)
            operations.append({
                **intent, "op": "acknowledge_content", "expected_source_declaration_sha256": row.declaration_sha256,
                "expected_target_before": dict(evidence, source_scope=scope, scope_relation="root"),
                "expected_target_after": None,
            })
        return operations

    def _plan(
        self, s, actor, analysis, payload, *, origin=None, restore=None, reverts=None, projection=None,
        trusted_generation=None, origin_run_id=None,
    ):
        if analysis.state == "frozen":
            fail("VKS_STATE_CONFLICT", "已保存版本只读，请选择工作草稿", 409)
        scope = build_scope(self.service, s, analysis, None)
        if payload.get("source_scope") and payload["source_scope"]["scope_fingerprint"] != scope["scope_fingerprint"]:
            conflict("计划的草稿范围已变化")
        self.service._version(analysis.selection_version, payload["expected_selection_version"])
        writes = payload["writes"]
        expected_schema = payload.get("expected_property_schema_version")
        schema_version = None
        if expected_schema is not None or any(write.get("property_patches") for write in writes) or restore:
            from .knowledge_properties import property_schema_version

            schema_version = property_schema_version(s, analysis.project_id)
            if expected_schema is not None:
                self.service._version(schema_version, expected_schema)
        operations = self.reference_operations(s, actor, analysis, scope, payload)
        refs = payload.get("read_set", [])
        pack_ids = self._validate_read_inputs(
            s, actor, analysis, scope, writes, operations, refs, constructing=True,
        )
        if projection is None:
            projection = self._project(s, actor, analysis, scope, writes, operations, restore or {})
        document_ids = {write["document_id"] for write in writes}
        # Deterministically deduplicate references while preserving individually
        # supplied quote spans, even for a revision already in the derived set.
        reads = {
            signature(ref): ref
            for rows in [refs, *(projection.evidence[eid] for eid in sorted(document_ids))]
            for ref in rows
        }
        if len(reads) > 256:
            fail("VKS_LIMIT_EXCEEDED", "批次依赖超过 256 项，请缩小批次范围", 413)
        plan = {
            "schema_version": "vks.change-set/1",
            "scope": scope,
            "base_selection_version": analysis.selection_version,
            "writes": writes,
            "reference_operations": operations,
            "read_set": list(reads.values()),
            "explicit_read_set": refs,
            "dependencies": {eid: projection.dependencies[eid] for eid in document_ids},
            "fingerprints": {eid: projection.fingerprints[eid] for eid in document_ids},
            "dependency_groups": self.planned_groups(
                projection, payload, pack_ids or (trusted_generation or {}).get("evidence_pack_ids"), document_ids,
            ),
            "mode": payload["mode"],
            "pack_ids": pack_ids,
            "origin_run_id": origin["origin_run_id"] if origin else origin_run_id,
            "origin_event": origin,
            "reverts_change_set_id": reverts,
            "restore": restore or {},
        }
        if trusted_generation is not None:
            plan["generation_receipt"] = trusted_generation
        if schema_version is not None:
            plan["property_schema_version"] = schema_version
        plan["plan_fingerprint"] = signature(plan)
        return plan

    def planned_groups(self, projection, payload, pack_ids, document_ids=None):
        ids = set(projection.edits) if document_ids is None else document_ids
        subset = ProjectedBatch(
            {eid: projection.edits[eid] for eid in ids}, {},
            {eid: projection.dependencies[eid] for eid in ids}, {},
            {eid: projection.fingerprints[eid] for eid in ids},
        )
        invariants = list(payload.get("invariant_groups", []))
        if len(ids) > 1 and (pack_ids or any(ref["document_id"] in ids for ref in payload.get("read_set", []))):
            invariants.append(sorted(ids))
        return self._groups(subset, invariants, payload["mode"])

    def _insert(self, s, actor, analysis, plan, *, record_id=None):
        record = DocumentChangeSet(
            id=record_id or uid(), project_id=analysis.project_id, analysis_set_id=analysis.id,
            actor_id=actor.id, plan_json=plan, execution_json={},
        )
        s.add(record)
        self.service.audit(s, actor, analysis.project_id, "knowledge.change_set.prepare", record.id)
        return record

    def prepare(self, actor, pid, payload, key, *, origin=None):
        payload = ChangeSetPrepare.model_validate(payload).model_dump(mode="json")
        if not payload["acknowledgement_intents"]:
            payload.pop("acknowledgement_intents")
        if origin is not None and hasattr(origin, "model_dump"):
            origin = origin.model_dump(mode="json")
        idempotent_payload = {**payload, **({"_origin": origin} if origin else {})}
        expected = payload["expected_selection_version"]
        operation = "knowledge.change_set.prepare"
        # Check replay first, keeping idempotency independent of a plan's old
        # draft selection. Heavy Markdown parsing does not hold a write lock.
        with ReadingService(self.service).db() as s:
            analysis = self._analysis(s, actor, pid, payload["analysis_set_id"])
            replay_id = self._prepared_replay(s, actor, pid, operation, key, idempotent_payload)
            if replay_id:
                return self._prepared_response(s, actor, pid, replay_id)
            plan = self._plan(s, actor, analysis, payload, origin=origin)
        with self.service.db() as s:
            analysis = self._analysis(s, actor, pid, payload["analysis_set_id"], write=True)

            def create():
                if analysis.state == "frozen":
                    fail("VKS_STATE_CONFLICT", "已保存版本只读，请选择工作草稿", 409)
                self.service._version(analysis.selection_version, expected)
                record = self._insert(s, actor, analysis, plan)
                self._reauthorize(s, actor, record)
                return {"id": record.id}

            result = self.service.idem(s, actor, pid, operation, key, idempotent_payload, create)
            return self._prepared_response(s, actor, pid, result["id"])

    def _prepared_replay(self, s, actor, pid, operation, key, payload):
        from .models import Idempotency
        from .service import canonical, sha

        if not key or len(key) > 128:
            fail("VKS_INVALID_INPUT", "需要 1–128 字符的 Idempotency-Key")
        item = s.scalar(select(Idempotency).where(
            Idempotency.project_id == pid, Idempotency.actor_id == actor.id,
            Idempotency.operation == operation, Idempotency.key == key,
        ))
        if item is None:
            return None
        if item.payload_hash != sha(canonical(payload)):
            fail("VKS_IDEMPOTENCY_CONFLICT", "相同幂等键对应不同内容", 409)
        return item.response_json["id"]

    def _prepared_response(self, s, actor, pid, change_set_id):
        record, _ = self._record(s, actor, pid, change_set_id)
        return self._public(s, actor, record, offset=0, limit=5, initial=True)

    def _public(self, s, actor, record, *, offset, limit, read_offset=0, reference_offset=0, initial=False):
        plan = record.plan_json
        reads, next_read = _reference_page(plan["read_set"], read_offset, _without_quote)
        operations, next_reference = _reference_page(
            plan["reference_operations"], reference_offset,
            lambda op: dict(op, expected_target_before=_without_quote(op["expected_target_before"])),
        )
        fields = (
            "schema_version", "plan_fingerprint", "scope", "dependency_groups", "mode",
            "origin_run_id", "origin_event", "reverts_change_set_id",
        )
        result = {
            **{key: plan[key] for key in fields},
            **self._result(record, initial=initial),
            "read_set": reads, "read_offset": read_offset, "read_total": len(plan["read_set"]),
            "next_read_offset": next_read,
            "reference_operations": operations, "reference_offset": reference_offset,
            "reference_total": len(plan["reference_operations"]), "next_reference_offset": next_reference,
            "writes": [], "diffs": [], "write_offset": offset, "write_total": len(plan["writes"]),
            "next_write_offset": None,
        }
        bytes_left = MAX_PLAN_PAGE_BYTES - encoded_bytes(result)
        citations = plan.get("generation_receipt", {}).get("citations", {})
        packs = {}
        for write in plan["writes"][offset:offset + limit]:
            entity_id = write["document_id"]
            before = self._revision(s, actor, record.project_id, write["base_revision_id"], entity_id)
            final = write.get("markdown")
            diff = {
                "document_id": entity_id, "title": before.name, "before_markdown": before.content,
                "final_body_sha256": body_hash(before) if final is None else digest(final),
            }
            if citations.get(entity_id):
                diff["cited_sources"] = []
                for pack_id, item_id in citations[entity_id]:
                    if pack_id not in packs:
                        pack = self._pack(s, actor, record.project_id, pack_id, current=False)
                        packs[pack_id] = {item["item_id"]: item["source"] for item in pack["items"]}
                    diff["cited_sources"].append(packs[pack_id][item_id])
            size = (
                bytes_left + 1 if len(before.content) + len(final or "") > bytes_left
                else encoded_bytes(diff) + encoded_bytes(write) + 2
            )
            if size > bytes_left:
                if result["writes"]:
                    break
                diff.update(before_markdown="", content_paged=True)
                write = {
                    key: write[key] for key in ("document_id", "base_revision_id", "row_version", "expected_body_sha256", "reason")
                } | {"markdown": None}
                size = encoded_bytes(diff) + encoded_bytes(write) + 2
                if size > bytes_left:
                    fail("VKS_BUDGET_EXCEEDED", "变更计划的基本信息超过单页限制", 413)
            result["diffs"].append(diff)
            result["writes"].append(write)
            bytes_left -= size
        end = offset + len(result["writes"])
        if end < result["write_total"]:
            result["next_write_offset"] = end
        return result

    def read(self, actor, pid, change_set_id, *, offset=0, limit=5, read_offset=0, reference_offset=0):
        with ReadingService(self.service).db() as s:
            record, _ = self._record(s, actor, pid, change_set_id)
            return self._public(
                s, actor, record, offset=offset, limit=limit,
                read_offset=read_offset, reference_offset=reference_offset,
            )

    def contents(self, actor, pid, change_set_id, document_id, part, offset):
        with ReadingService(self.service).db() as s:
            record, _ = self._record(s, actor, pid, change_set_id)
            write = next((row for row in record.plan_json["writes"] if row["document_id"] == document_id), None)
            if not write:
                fail("VKS_NOT_FOUND", NOT_FOUND, 404)
            before = self._revision(s, actor, pid, write["base_revision_id"], document_id)
            if part == "write":
                text = canonical(write)
            elif part == "after" and write.get("markdown") is not None:
                text = write["markdown"]
            else:
                text = before.content
            if not 0 <= offset <= len(text):
                fail("VKS_INVALID_INPUT", "正文续读位置超出范围")
            result = {
                "document_id": document_id, "part": part, "content": "", "content_sha256": digest(text),
                "offset": offset, "total_chars": len(text), "next_offset": None,
            }
            low, high = offset, min(len(text), offset + MAX_PLAN_PAGE_BYTES)
            available = MAX_PLAN_PAGE_BYTES - encoded_bytes(result)
            while low < high:
                end = (low + high + 1) // 2
                if encoded_bytes(text[offset:end]) - 2 <= available:
                    low = end
                else:
                    high = end - 1
            return dict(result, content=text[offset:low], next_offset=low if low < len(text) else None)

    @staticmethod
    def _result(record, *, initial=False):
        plan = record.plan_json
        execution = {} if initial else record.execution_json
        receipts = list(execution.get("receipts", []))
        return {
            "change_set_id": record.id,
            "state": execution.get("state", "prepared"),
            "base_selection_version": plan["base_selection_version"],
            "current_selection_version": execution.get("current_selection_version", plan["base_selection_version"]),
            "receipts": receipts,
            "acknowledged_references": list(execution.get("acknowledged_references", [])),
            "reprepare_group_ids": [item["group_id"] for item in receipts if item["status"] in {"conflict", "failed"}],
        }

    def _validate_group(self, s, actor, record, analysis, group):
        plan = record.plan_json
        ids = set(group["document_ids"])
        writes = [write for write in plan["writes"] if write["document_id"] in ids]
        ops = [op for op in plan["reference_operations"] if op["source_document_id"] in ids]
        if analysis.state == "frozen":
            conflict("计划的草稿已保存")
        dependencies = {eid: rid for doc_id in ids for eid, rid in plan["dependencies"][doc_id].items()}
        for eid, rid in sorted(dependencies.items()):
            selected = s.get(Selection, (analysis.id, eid))
            if selected is None or selected.entity_revision_id != rid:
                details = {}
                if eid in ids:
                    details["document_id"] = eid
                    current = s.get(Revision, selected.entity_revision_id) if selected is not None else None
                    if current is not None and self.service._visible_revision(s, actor, analysis.project_id, current):
                        details["current_revision_id"] = current.id
                conflict("批次依赖的文档修订已变化", **details)
        if plan["mode"] == "atomic":
            self.service._version(analysis.selection_version, plan["base_selection_version"])
        if "property_schema_version" in plan:
            from .knowledge_properties import property_schema_version

            self.service._version(property_schema_version(s, analysis.project_id), plan["property_schema_version"])
        if generation := plan.get("generation_receipt"):
            from .document_change_set_jobs import verify_generation_inputs

            verify_generation_inputs(self.service, s, actor, analysis.project_id, generation)
        self._validate_read_inputs(s, actor, analysis, plan["scope"], writes, ops, plan["explicit_read_set"])
        return writes, ops

    def _project_group(self, s, actor, record, analysis, group):
        writes, ops = self._validate_group(s, actor, record, analysis, group)
        plan, ids = record.plan_json, group["document_ids"]
        projected = self._project(s, actor, analysis, plan["scope"], writes, ops, plan["restore"])
        if projected.dependencies != {eid: plan["dependencies"][eid] for eid in ids} or any(
            projected.fingerprints[eid] != plan["fingerprints"][eid] for eid in ids
        ):
            conflict("最终正文、引用或嵌入依赖已变化")
        return projected

    def _apply_group(self, s, actor, record, analysis, group, projected, validate):
        from .knowledge_assessments import input_revisions

        writes, ops = self._validate_group(s, actor, record, analysis, group)
        if validate:
            validate(s)
        writes_by_id = {write["document_id"]: write for write in writes}
        installed, pending_sources = [], []
        for eid in group["document_ids"]:
            edit = projected.edits[eid]
            meta = projected.metadata[eid]
            if (
                edit.metadata_only and not edit.reference_patches and not edit.property_patches and not edit.embed_patches
                and edit.source.revision.content == edit.previous.revision.content
            ):
                continue
            edit.generation = record.plan_json.get("generation_receipt")
            inputs = {
                row.id: row
                for aid in writes_by_id[eid].get("assessment_ids", [])
                for row in input_revisions(self.service, s, actor, record.project_id, aid)
            }
            installed.append(self.documents.install_draft(
                s, actor, analysis, edit, meta, change_set_id=record.id, pending_sources=pending_sources,
                input_revisions=[inputs[rid] for rid in sorted(inputs)],
            ))
        if not installed:
            return receipt(group["group_id"], "no_op"), []
        preserved = self.documents.update_draft_relations(
            s, analysis, installed, metadata_only=all(edit.metadata_only for edit in projected.edits.values()),
        )
        if pending_sources:
            analysis.sources = [*analysis.sources, *pending_sources]
        analysis.selection_version += 1
        refresh_index(self.service, s, analysis, infer_bindings=False)
        if preserved or record.plan_json.get("origin_run_id"):
            from .knowledge_prototype_review import carry_explanations

            carry_explanations(
                self.service, s, actor, analysis.project_id, analysis.id,
                [(projected.edits[row.entity_id].previous.revision, row) for row, *_ in installed],
            )
        revisions = [item[0].id for item in installed]
        record_document_change(
            self.service, s, actor, analysis, change_set_id=record.id, origin=record.plan_json["origin_event"],
            revision_ids=revisions,
        )
        self.service.audit(s, actor, record.project_id, "knowledge.change_set.apply_group", record.id)
        return receipt(group["group_id"], "applied", revisions=revisions, version=analysis.selection_version), [
            op["reference_id"] for op in ops
        ]

    def apply(self, actor, pid, change_set_id, payload, key, *, validate=None):
        with self.service.db() as s:
            record, analysis = self._record(s, actor, pid, change_set_id, lock=True)
            plan = record.plan_json
            request = {**payload, "change_set_id": change_set_id}

            def start():
                if plan["plan_fingerprint"] != payload["plan_fingerprint"] or (
                    payload.get("mode") is not None and plan["mode"] != payload["mode"]
                ):
                    conflict("应用请求与已准备计划的摘要或模式不匹配")
                self.service._version(plan["base_selection_version"], payload["expected_selection_version"])
                if not record.execution_json:
                    record.execution_json = {
                        "state": "applying", "receipts": [], "acknowledged_references": [],
                        "current_selection_version": analysis.selection_version,
                    }
                return {"id": record.id}

            self.service.idem(s, actor, pid, "knowledge.change_set.apply", key, request, start)
        # A receipt and its knowledge writes commit together. Retrying after a
        # lost response resumes only outstanding groups. Cancel races at these
        # commit boundaries using the same analysis/record lock order.
        retries = 0
        while True:
            with ReadingService(self.service).db() as s:
                record, analysis = self._record(s, actor, pid, change_set_id)
                preview = self._result(record)
                if preview["state"] in TERMINAL:
                    result = preview
                    break
                groups = record.plan_json["dependency_groups"]
                pending = len(preview["receipts"])
                group = groups[pending]
                selection_version = analysis.selection_version
                projected = problem = None
                try:
                    projected = self._project_group(s, actor, record, analysis, group)
                except DomainError as error:
                    problem = error
            with self.service.db() as s:
                record, analysis = self._record(s, actor, pid, change_set_id, lock=True)
                result = self._result(record)
                if result["state"] in TERMINAL:
                    break
                if len(result["receipts"]) != pending:
                    continue
                if analysis.selection_version != selection_version and retries < 3:
                    retries += 1
                    continue
                try:
                    if analysis.selection_version != selection_version:
                        conflict("草稿在准备提交期间持续变化")
                    if problem is not None:
                        raise problem
                    with s.begin_nested():
                        item, acknowledged = self._apply_group(s, actor, record, analysis, group, projected, validate)
                except DomainError as error:
                    item = receipt(
                        group["group_id"], "conflict" if error.status in {404, 409, 412} else "failed",
                        code=error.code,
                    )
                    acknowledged = []
                    if item["status"] == "conflict" and error.details.get("document_id") in group["document_ids"]:
                        item["conflict_document_id"] = error.details["document_id"]
                        item["current_revision_id"] = error.details.get("current_revision_id")
                result["receipts"].append(item)
                result["acknowledged_references"].extend(acknowledged)
                result["current_selection_version"] = analysis.selection_version
                if len(result["receipts"]) == len(groups):
                    statuses = {item["status"] for item in result["receipts"]}
                    if statuses <= {"applied", "no_op"}:
                        result["state"] = "applied"
                    elif statuses & {"applied", "no_op"}:
                        result["state"] = "partially_applied"
                    else:
                        result["state"] = "conflict" if "conflict" in statuses else "failed"
                record.execution_json = result
                retries = 0
        if result["state"] == "conflict" and plan["mode"] == "atomic":
            conflict("整批未提交，请核对基线后重新准备", **result)
        return result

    def cancel(self, actor, pid, change_set_id, key):
        with self.service.db() as s:
            record, analysis = self._record(s, actor, pid, change_set_id, lock=True)

            def stop():
                result = self._result(record)
                if result["state"] not in TERMINAL:
                    groups = record.plan_json["dependency_groups"]
                    result["receipts"].extend(
                        receipt(group["group_id"], "cancelled") for group in groups[len(result["receipts"]):]
                    )
                    result["state"] = (
                        "partially_applied" if any(r["status"] == "applied" for r in result["receipts"]) else "cancelled"
                    )
                    result["current_selection_version"] = analysis.selection_version
                    record.execution_json = result
                return result

            return self.service.idem(s, actor, pid, "knowledge.change_set.cancel", key, {"id": change_set_id}, stop)

    def _compensation(self, s, actor, pid, original, analysis, payload):
        old_plan = original.plan_json
        if payload["plan_fingerprint"] != old_plan["plan_fingerprint"]:
            conflict("恢复请求与原计划摘要不匹配")
        current = self._result(original)
        if current["state"] not in {"applied", "partially_applied"}:
            fail("VKS_STATE_CONFLICT", "当前批次没有可恢复的执行结果", 409)
        committed = {r["group_id"]: r for r in current["receipts"] if r["status"] == "applied"}
        writes, restored, invariants, conflicts = [], {}, [], []
        old_writes = {write["document_id"]: write for write in old_plan["writes"]}
        for group in old_plan["dependency_groups"]:
            group_receipt = committed.get(group["group_id"])
            if not group_receipt:
                continue
            retained = []
            for rid in group_receipt["new_revision_ids"]:
                row = self._revision(s, actor, pid, rid)
                eid = row.entity_id
                selected = s.get(Selection, (analysis.id, eid))
                target = self._revision(s, actor, pid, old_writes[eid]["base_revision_id"], eid)
                if selected is None or selected.entity_revision_id != row.id:
                    head = s.get(Revision, selected.entity_revision_id) if selected else None
                    conflicts.append({
                        "group_id": group["group_id"], "document_id": eid, "applied_revision_id": row.id,
                        "restore_revision_id": target.id,
                        "current_revision_id": head.id if self.service._visible_revision(s, actor, pid, head) else None,
                    })
                    continue
                restored[eid] = target.id
                retained.append(eid)
                writes.append({
                    "document_id": eid, "base_revision_id": row.id,
                    "expected_body_sha256": body_hash(row), "row_version": row.metadata_json.get("row_version", 1),
                    "markdown": target.content, "reason": "恢复已执行批次中的准确旧修订",
                    "section_identity_map": [], "property_patches": [], "reference_patches": [],
                    "embed_patches": [], "evidence_pack_ids": [], "assessment_ids": [],
                })
            if len(retained) > 1:
                invariants.append(retained)
        if conflicts:
            conflict("文档在批次执行后已修改，请比较后恢复", recovery=conflicts, current_version=analysis.selection_version)
        self.service._version(analysis.selection_version, payload["expected_selection_version"])
        if not writes:
            fail("VKS_STATE_CONFLICT", "当前批次没有可恢复的文档修订", 409)
        return self._plan(
            s, actor, analysis,
            {
                "expected_selection_version": payload["expected_selection_version"],
                "writes": writes, "reference_operations": [], "invariant_groups": invariants,
                "mode": old_plan["mode"],
            },
            restore=restored, reverts=original.id,
        )

    def revert(self, actor, pid, change_set_id, payload, key):
        operation = "knowledge.change_set.revert"
        request = {"id": change_set_id, **payload}
        with ReadingService(self.service).db() as s:
            original, analysis = self._record(s, actor, pid, change_set_id)
            replay_id = self._prepared_replay(s, actor, pid, operation, key, request)
            if replay_id:
                return self._prepared_response(s, actor, pid, replay_id)
            plan = self._compensation(s, actor, pid, original, analysis, payload)
        with self.service.db() as s:
            _, analysis = self._record(s, actor, pid, change_set_id, lock=True)

            def compensate():
                if analysis.state == "frozen":
                    fail("VKS_STATE_CONFLICT", "已保存版本只读，请选择工作草稿", 409)
                self.service._version(analysis.selection_version, plan["base_selection_version"])
                return {"id": self._insert(s, actor, analysis, plan).id}

            answer = self.service.idem(s, actor, pid, operation, key, request, compensate)
            return self._prepared_response(s, actor, pid, answer["id"])
