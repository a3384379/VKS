"""Durable preview batches. Generating/reviewing candidates never selects knowledge."""

import json
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from datetime import datetime
from statistics import median
from typing import Annotated, Literal

from fastapi import Depends, Header, Query, Request
from pydantic import Field
from sqlalchemy import or_, select
from sqlalchemy.pool import QueuePool

from .ai_gateway import ModelPolicy, ModelUsage
from .association_expansion import REFUSALS
from .association_limits import host_request_ceiling, request_concurrency
from .bulk_association import BulkAssociationService, target_id
from .chatgpt_plan import require_api_key_batch
from .interactive_ai import InteractiveAssistant, ReassociationEdit, ReassociationInput
from .jobs import current_actor, job_timing
from .materials import MaterialService
from .models import Analysis, Artifact, Job, Project, Revision, now
from .owner_snapshot import snapshot_read
from .preview_coordination import draft_stamp, foreground, independent_change, progress
from .prototype_contracts import PrototypeEnvelope
from .prototype_edit import Input, Ref, version
from .reading import ReadingService, artifact_policy
from .service import DomainError, canonical, future, sha

KIND = "reassociation_preview"
TERMINAL = {"succeeded", "failed", "cancelled"}
MIGRATION_BLOCKED = "当前草稿正在迁移资料引用。可在资料管理查看进度或停止迁移。"


BLOCKED = {
    "grouped_citations": "原稿中一个编号对应多个章节，暂不自动追加，已保留原稿和全部引用。",
    "lecture_pending": "原讲解仍需核验证据，已保留原稿、引用和讲解。",
    "draft_restricted": "当前模型无权读取原稿，已保留原关联。",
    "unverified_rule": "原稿中的条件、例外或计算规则尚未逐项核实，已保留原稿。",
    "citation_mismatch": "原引用顺序或数量不一致，已保留原关联。",
    "supplement_invalid": "附加的原型证据无法核实，已保留原关联。",
    "source_unselected": "当前选择缺少原依据，已保留原关联。",
    "source_unavailable": "当前可用资料无法覆盖全部原引用，已保留原关联。",
    "source_changed": "原依据已变化，已保留原关联。",
    "source_removed": "原依据已移除，已保留原关联。",
    "source_invalid": "原依据缺少可核验的正文，已保留原关联。",
    "navigation_unresolved": "索引没有指向唯一且可核实的正文，已保留原关联。",
    "binding_locked": "当前关联已锁定，保留原稿。",
}


def preview_outcome(answer, refusal=None):
    if answer.get("enrichment") == "unchanged":
        return {"status": "unchanged", "preview_id": None}
    if answer.get("can_confirm") and answer.get("preview_id"):
        return {"status": "generated", "preview_id": answer["preview_id"]}
    outcome = {"status": "insufficient", "preview_id": None}
    if warning := answer.get("_retention_warning"):
        outcome["detail_loss"] = warning
    elif refusal in REFUSALS:
        outcome["reason_code"] = refusal
    elif not answer.get("sections"):
        outcome["reason_code"] = "no_citations"
    elif answer.get("confidence", 0) < 0.7:
        outcome["reason_code"] = "low_confidence"
    return outcome


def _migration_query(pid, aid):
    return (
        select(Job.id)
        .where(
            Job.project_id == pid,
            Job.kind == "material_migrate",
            Job.input_json["analysis_set_id"].as_string() == aid,
            or_(
                Job.input_json["targets"][0].as_string().is_not(None),
                Job.input_json["local_plan_complete"].as_boolean().is_(True),
            ),
            Job.state.in_(("queued", "running", "retry_wait", "cancelling")),
        )
        .limit(1)
    )


def pending_migration(s, pid, aid):
    return s.scalar(_migration_query(pid, aid)) is not None


class BatchPreviewInput(Input):
    analysis_set_id: Ref
    instruction: str = Field(default="", max_length=4000)
    mode: Literal["missing", "all"] = "all"
    items: list[ReassociationInput] | None = Field(default=None, min_length=1, max_length=10000)
    module_only: bool = True
    concurrency: int = Field(default=3, ge=1, le=4, strict=True)


class BatchConfirmInput(Input):
    job_id: Ref
    preview_ids: list[Ref] = Field(min_length=1, max_length=10000)
    edits: list[ReassociationEdit] = Field(default_factory=list, max_length=10000)


class BatchResultQuery(Input):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=200)
    q: str = Field(default="", max_length=200)
    status: Literal["all", "needs_attention", "failed", "insufficient", "generated", "pending", "unchanged"] = "all"
    excluded_item_ids: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(
        default_factory=list, max_length=10000
    )
    unchanged_item_ids: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(
        default_factory=list, max_length=10000
    )
    insufficient_item_ids: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(
        default_factory=list, max_length=10000
    )


def record_retry(s, form, preview_id):
    """Persist the newest incremental decision, including a verified no-op."""
    job = s.scalar(select(Job).where(Job.id == form.batch_id).with_for_update().execution_options(populate_existing=True))
    if not job or job.state not in TERMINAL:
        raise DomainError("VKS_STATE_CONFLICT", "请等待本次预览完成再重试", 409)
    status = "generated" if preview_id else "unchanged"
    outcomes = {**job.result_json.get("items", {}), form.item_id: {"status": status, "preview_id": preview_id}}
    job.result_json = {**job.result_json, "items": outcomes, "processed": len(outcomes)}
    return preview_id


def _preview_engine(service):
    # Share the bounded preparation cache with confirmation. _unchanged
    # still checks the actor, exact form, policy and sources in the writer.
    engine = getattr(service, "_reassociation_engine", None)
    if engine is None:
        engine = vars(service).setdefault("_reassociation_engine", InteractiveAssistant(service))
    return engine


class ReassociationBatchService:
    def __init__(self, service):
        self.service = service
        self.engine = _preview_engine(service)
        self.inventory = BulkAssociationService(service)

    def _job(self, s, actor, pid, jid):
        self.service.require(s, actor, pid, "knowledge:edit")
        job = s.get(Job, jid)
        if not job or job.project_id != pid or job.kind != KIND or job.created_by != actor.id:
            raise DomainError("VKS_NOT_FOUND", "未找到本次关联预览", 404)
        return job

    def status(self, actor, pid, aid, *, include_selection=False):
        from sqlalchemy import literal

        from .reading import prime_read_scope

        with ReadingService(self.service).db() as s:
            version = select(Analysis.selection_version).where(Analysis.id == aid, Analysis.project_id == pid)
            row = prime_read_scope(s, actor, pid, query=select(
                version.scalar_subquery(), _migration_query(pid, aid).exists(),
            ).select_from(select(literal(1)).subquery()))
            self.service.require(s, actor, pid, "knowledge:read")
            if row[0] is None:
                raise DomainError("VKS_NOT_FOUND", "未找到草稿", 404)
            return {"migrating": row[1], **({"selection_version": row[0]} if include_selection else {})}

    def timing(self, actor, pid):
        """Recent completed model and batch timings for this project and caller."""
        with ReadingService(self.service).db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
            empty = {"single_seconds": None, "batch_seconds_per_item": None}
            if not policy or not policy.settings.get("enabled") or not policy.settings.get("model_id"):
                return empty

            def seconds(start, end):
                return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()

            since = future(-7 * 24 * 60 * 60)
            batch = Artifact.metadata_json["batch_id"].as_string()
            previews = (
                select(Artifact.created_at, ModelUsage.created_at)
                .join(ModelUsage, Artifact.metadata_json["model_usage_id"].as_string() == ModelUsage.id)
                .where(
                    Artifact.project_id == pid,
                    Artifact.metadata_json["created_by"].as_string() == actor.id,
                    Artifact.metadata_json["reassociation_preview"].as_boolean().is_(True),
                    Artifact.created_at >= since,
                    ModelUsage.project_id == pid,
                    ModelUsage.actor_id == actor.id,
                    ModelUsage.model_id == policy.settings["model_id"],
                    ModelUsage.state == "succeeded",
                )
            )
            single = [
                duration for end, start in s.execute(
                    previews.where(batch.is_(None)).order_by(Artifact.created_at.desc()).limit(20)
                )
                if (duration := seconds(start, end)) > 0
            ]
            started = Job.input_json["_run_started_at"].as_string()
            processed = Job.result_json["processed"].as_integer()
            batches = [
                duration / count for end, start, count in s.execute(
                    select(Job.updated_at, started, processed)
                    .where(
                        Job.project_id == pid,
                        Job.created_by == actor.id,
                        Job.kind == KIND,
                        Job.state == "succeeded",
                        Job.updated_at >= since,
                        started.is_not(None),
                        processed >= 10,
                        Job.id.in_(previews.with_only_columns(batch).where(batch.is_not(None))),
                    )
                    .order_by(Job.updated_at.desc())
                    .limit(5)
                )
                if (duration := seconds(start, end)) > 0
            ]
            return {
                "single_seconds": median(single) if single else None,
                "batch_seconds_per_item": median(batches) if batches else None,
            }

    @staticmethod
    def _target_item(aid, row, existing=None):
        form = ReassociationInput(
            analysis_set_id=aid,
            package_id=row["package_id"],
            target=row["target"],
            context=row["context"],
            binding_id=existing["id"] if existing else None,
            binding_version=existing["binding_version"] if existing else None,
            point_revision_id=existing["point_revision_id"] if existing else None,
        )
        return {
            "item_id": row["id"],
            "state": row["state"],
            "label": row["target"]["label"],
            "module_label": row["context"].get("page_title") or row["target"]["label"],
            "request": form.model_dump(),
        }

    def _management_index(self, s, actor, pid, analysis, version):
        """Reuse only owner-visible metadata from an unchanged SQLite connection."""
        from .reading import sqlite_read_stamp

        aid = analysis.id
        connection = None
        if (
            self.service.personal_mode and actor.human and actor.id == self.service.owner_id
            and s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite"
            and all(ReadingService(self.service).permissions(s, actor, pid))
        ):
            # ReadingService has already begun a SQLite snapshot. data_version
            # detects commits by other connections, and total_changes catches
            # local writes. Connection.info is scoped to this physical DBAPI
            # connection and discarded on invalidation. Never compare versions
            # between different connections, or cache credentials or bodies.
            connection = s.connection()
            stamp = sqlite_read_stamp(connection)
            key = (actor.id, pid, aid, analysis.selection_version, stamp)
            entry = connection.info.get("vks_management")
            if entry and entry[0] == key and (version is None or entry[1] == version):
                return entry[1], json.loads(entry[2])

        saved = self.engine.links.bindings(actor, pid, aid, session=s, metadata_only=True)
        _, digest, inventory, _, coverage = self.inventory.scan(s, actor, pid, aid, bindings=saved)
        pending = [row for row in inventory if row["state"] == "pending" and not row["existing"]]
        # Observations can change independently of the draft version. Serialize
        # visible metadata only. Job progress is intentionally independent.
        index = [digest, saved, pending, coverage]
        encoded = canonical(index).encode()
        identity = sha(canonical([pid, aid, analysis.selection_version, sha(encoded)]))
        if connection is not None and stamp == sqlite_read_stamp(connection):
            # At most one bounded entry per pooled connection. Oversized lists
            # follow the same uncached path as team or restricted sessions.
            connection.info["vks_management"] = (key, identity, encoded) if len(encoded) <= 2 * 1024**2 else None
        return identity, index

    def _initial_resources(self, s, actor, pid, analysis, first):
        from .native_documents import complete_selection
        from .prototype_previews import PrototypePreviews

        links = self.engine.links
        reading = links.reader.reading
        choices, _ = reading.selections(s, analysis, None)
        from .graph_material import graph_evidence

        sources, directories = {}, {}
        documents = links._rows(s, actor, pid, choices, types={"document"}, metadata_only=True)
        normal = [(entity, row) for entity, row in documents if not graph_evidence(row)]
        refs = {item["document_revision_id"] for item in first["sections"]} if first else set()
        if refs and len(refs) <= 8 and all(reading.permissions(s, actor, pid)):
            rows = [(entity, row) for entity, row in documents if row.id in refs]
            if (len(rows) == len(refs) and all(row.metadata_json.get("section_revision_ids") for _, row in rows)
                    and complete_selection(self.service, s, actor, pid, choices, [e.id for e, _ in rows])):
                reading.preload_document_bodies(s, [row for _, row in rows])
                if sum(len(row.content.encode()) for _, row in rows) <= 1048576:
                    sources = {row.id: row.content for _, row in rows}

        previews = PrototypePreviews(self.service)
        for pack in links._packages(s, actor, pid, choices, kind="prototype")[:2]:
            if pack.get("format") != "charge-prototype":
                continue
            try:
                page = previews.studio_pages(actor, pid, analysis.id, None, pack["id"], None, None, None,
                                             0, 100, directory=True, session=s)
            except DomainError:
                continue  # Let the normal directory request report its own failure.
            if page["total"] == len(page["items"]):
                directories[pack["id"]] = page["items"]
        return {
            "reference_sources": sources,
            "reference_documents": links.document_entries(s, normal, {}, {}),
            "directories": directories,
        }

    def management(self, actor, pid, aid, *, offset=0, limit=500, version=None, q="", include_scan=False, defer_sources=False):
        """List authorized binding metadata and scan-only targets in one read snapshot."""
        reading = ReadingService(self.service)
        with reading.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            analysis, release = reading.baseline(s, actor, pid, aid)
            if release or analysis.state == "frozen":
                raise DomainError("VKS_STATE_CONFLICT", "请选择可编辑的工作草稿", 409)
            identity, (digest, saved, pending, coverage) = self._management_index(s, actor, pid, analysis, version)
            if version is not None and version != identity:
                raise DomainError("VKS_VERSION_CONFLICT", "关联清单已变更，请重新加载", 412)

            stop = offset + limit
            total = len(saved) + len(pending)
            first = None
            matches = []
            needle = q.strip().lower()
            if needle:
                points = {row["point_revision_id"] for row in saved}
                revisions = reading.revision_rows(s, points, metadata_only=True)
                reading.preload_document_bodies(s, revisions)
                bodies = {r.id: r.content for r in revisions}
                for row in saved:
                    text = " ".join([bodies[row["point_revision_id"]], *(c["document_name"] for c in row["sections"])])
                    if needle in text.lower():
                        matches.append(row["id"])
            elif offset == 0:
                initial = next((row for row in saved if not row["excluded"]), None)
                if initial:
                    ids = [initial["point_revision_id"], *(c["revision_id"] for c in initial["sections"])]
                    revisions = reading.revision_rows(s, ids, metadata_only=True)
                    reading.preload_document_bodies(s, revisions)
                    bodies = {r.id: r.content for r in revisions}
                    first = {
                        **initial,
                        "summary": bodies[initial["point_revision_id"]],
                        "sections": [{**c, "content": bodies[c["revision_id"]]} for c in initial["sections"]],
                    }
            extra = {}
            if include_scan and not offset and not needle:
                from .prototype_scan import PrototypeScanService

                extra.update(self._initial_resources(s, actor, pid, analysis, first))
                if defer_sources:
                    # Both Markdown definitions and footnotes require the literal
                    # closing bracket + colon. Leave actual parsing to the renderer.
                    sources = extra["reference_sources"]
                    absent = [key for key, source in sources.items() if "]:" not in source]
                    extra["without_definitions"] = absent
                    for key in absent:
                        del sources[key]
                extra["scan"] = PrototypeScanService(self.service).status(actor, pid, aid, session=s)
            return {
                **extra,
                "selection_version": analysis.selection_version,
                "version": identity,
                "total": total,
                "next_offset": stop if stop < total else None,
                "bindings": [
                    {**row, "sections": [{"document_name": c["document_name"]} for c in row["sections"]]}
                    for row in saved[offset:stop]
                ],
                "pending": [
                    self._target_item(aid, row)
                    for row in pending[max(0, offset - len(saved)):max(0, stop - len(saved))]
                ],
                "first_detail": first,
                "batch": None if offset or needle else self.inventory.status_for_scan(
                    s, actor, pid, analysis, digest, coverage,
                ),
                "matched_ids": matches,
            }

    def targets(self, actor, pid, aid, module_only=True, offset=0, limit=200, mode="all", q=""):
        with ReadingService(self.service).db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            current = self.engine.links.bindings(actor, pid, aid, session=s)
            _, _, inventory, _, _ = self.inventory.scan(s, actor, pid, aid, bindings=current)
            bindings = {target_id(b["package_id"], b["target"]): b for b in current}
            rows = []
            total = 0
            needle = q.strip().casefold()
            for row in inventory:
                if (
                    row["state"] == "excluded"
                    or (module_only and row["target"]["selector"] != "body")
                    or (mode == "missing" and row["state"] != "pending")
                    or (
                        needle
                        and needle
                        not in " ".join(
                            [
                                row["target"]["label"],
                                row["context"].get("page_title", ""),
                                row["target"]["route"],
                            ]
                        ).casefold()
                    )
                ):
                    continue
                total += 1
                if total <= offset or len(rows) == limit:
                    continue
                rows.append(self._target_item(aid, row, bindings.get(row["id"])))
            return {
                "total": total,
                "items": rows,
                "next_offset": offset + limit if offset + limit < total else None,
            }

    def enqueue(self, actor, pid, form, expected=None, key=None, *, before_enqueue=None):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
            analysis = MaterialService(self.service)._draft(s, actor, pid, form.analysis_set_id)
            if expected is not None:
                version(analysis.selection_version, expected)
            # Source inventory and binding projection are permission-filtered in
            # this transaction; no caller-provided title/count bypasses them.
            current = self.engine.links.bindings(actor, pid, analysis.id, session=s)
            bindings = {}
            ambiguous = set()
            legacy_targets = False
            for binding in current:
                raw_target = binding["target"]
                identity = target_id(binding["package_id"], raw_target)
                if identity in bindings:
                    ambiguous.add(identity)
                bindings[identity] = binding
                # Older stored locators may omit model defaults which are
                # present in the incoming normalized request.
                if not {"route", "frame_path", "selector", "label", "state"} <= raw_target.keys():
                    legacy_targets = True
            if form.items is None:
                _, _, inventory, _, _ = self.inventory.scan(s, actor, pid, analysis.id, bindings=current)
                candidates = [
                    ReassociationInput(
                        analysis_set_id=analysis.id,
                        package_id=row["package_id"],
                        target=row["target"],
                        context=row["context"],
                        enrich=row["state"] == "linked",
                    )
                    for row in inventory
                    if row["state"] != "excluded"
                    and (form.mode != "missing" or row["state"] == "pending")
                    and (not form.module_only or row["target"]["selector"] == "body")
                ]
            else:
                candidates = form.items
            items = []
            seen = set()
            for candidate in candidates:
                if candidate.analysis_set_id != analysis.id or candidate.release_id or candidate.batch_id:
                    raise DomainError("VKS_INVALID_INPUT", "预览目标不属于当前草稿", 422)
                identity = target_id(candidate.package_id, candidate.target.model_dump())
                if identity in seen:
                    continue
                seen.add(identity)
                existing = bindings.get(identity)
                if existing and existing["excluded"]:
                    raise DomainError("VKS_STATE_CONFLICT", "已移除的关联不能参与本次 AI 预览", 409)
                if form.mode == "missing" and existing and existing["validity_status"] == "valid":
                    continue
                baseline = (
                    {k: existing[k] for k in ("binding_version", "point_revision_id")} | {"binding_id": existing["id"]}
                    if existing
                    else {"binding_id": None, "binding_version": None, "point_revision_id": None}
                )
                # Explicit stale targets must fail rather than silently rebase.
                for field in ("binding_id", "binding_version", "point_revision_id"):
                    supplied = getattr(candidate, field)
                    if supplied is not None and supplied != baseline[field]:
                        raise DomainError("VKS_VERSION_CONFLICT", "关联已变化，请刷新后重新预览", 412)
                value = candidate.model_copy(
                    update={
                        **baseline,
                        "instruction": form.instruction or candidate.instruction,
                        "mode": "documents",
                        "refresh": True,
                        "item_id": None,
                    }
                )
                # The locked draft and projected bindings above supply the exact
                # baseline for every ordinary target. A prior preview also has
                # its own immutable identity and permissions to verify.
                if legacy_targets or identity in ambiguous or value.base_preview_id:
                    self.engine._reassociation_guard(s, actor, pid, value)
                items.append({"item_id": identity, "form": value.model_dump()})
            if not items:
                raise DomainError("VKS_INVALID_INPUT", "当前范围没有可预览的关联目标", 422)
            if len(items) > 10000:
                raise DomainError("VKS_INVALID_INPUT", "一次最多预览 10000 个目标，请缩小范围", 422)

            def apply():
                if pending_migration(s, pid, analysis.id):
                    raise DomainError("VKS_STATE_CONFLICT", MIGRATION_BLOCKED, 409)
                if before_enqueue:
                    before_enqueue()
                job = self.service._new_job(
                    s,
                    actor,
                    pid,
                    KIND,
                    {
                        "analysis_set_id": analysis.id,
                        "selection_version": analysis.selection_version,
                        "draft_stamp": draft_stamp(s, analysis.id),
                        "instruction": form.instruction,
                        "mode": form.mode,
                        "items": items,
                        "concurrency": form.concurrency,
                        "pipeline_concurrency": form.concurrency,
                    },
                )
                return {"job_id": job.id, "total": len(items)}

            if key:
                return self.service.idem(s, actor, pid, "reassociation.preview_batch", key, form.model_dump(), apply)
            return apply()

    def _visible_items(self, s, actor, pid, job):
        aid = job.input_json["analysis_set_id"]
        _, _, choices, _ = self.engine.links.reader.scope(s, actor, pid, aid, None)
        packages = {p["id"] for p in self.engine.links._packages(s, actor, pid, choices, kind="prototype")}
        candidates = [item for item in job.input_json["items"] if item["form"]["package_id"] in packages]
        point_ids = {rid for item in candidates if (rid := item["form"].get("point_revision_id"))}
        points = self.engine.links.reader.reading.revision_rows(s, point_ids)
        visible_ids = {row.id for row in points if self.service._visible_revision(s, actor, pid, row)}
        return [
            item for item in candidates
            if not (point := item["form"].get("point_revision_id")) or point in visible_ids
        ]

    def listing(self, actor, pid, jid, offset=0, limit=50, *, filters=None):
        if offset < 0 or not 1 <= limit <= 200:
            raise DomainError("VKS_INVALID_INPUT", "分页范围无效", 422)
        with ReadingService(self.service).db() as s:
            job = self._job(s, actor, pid, jid)
            visible = self._visible_items(s, actor, pid, job)
            # A regenerated row uses the newest immutable preview. Returning to
            # a list page must not restore the older candidate from the worker.
            newest = {}
            item_ids = {item["item_id"] for item in visible}
            hidden = set()
            for artifact in s.scalars(
                select(Artifact)
                .where(
                    Artifact.project_id == pid,
                    Artifact.metadata_json["batch_id"].as_string() == jid,
                    Artifact.metadata_json["item_id"].as_string().in_(item_ids),
                )
                .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            ):
                identity = artifact.metadata_json["item_id"]
                if identity in newest or identity in hidden:
                    continue
                policy = artifact_policy(s, artifact)
                authorized = not (
                    policy.get("requires_source_read")
                    and not self.service._can(s, actor, pid, "source:read")
                    or policy.get("requires_trace_read")
                    and not self.service._can(s, actor, pid, "trace:read")
                ) and all(
                    self.service._visible_revision(s, actor, pid, s.get(Revision, ref["revision_id"]))
                    for ref in artifact.metadata_json.get("input_revision_provenance", [])
                )
                if authorized:
                    newest[identity] = artifact.id
                else:
                    hidden.add(identity)
            visible = [item for item in visible if item["item_id"] not in hidden]
            phases = progress(self.service, jid, {x["item_id"] for x in visible})
            outcomes = job.result_json.get("items", {})
            state = job.state
            timing = job_timing(job)
            timing.pop("baseline", None)
            # A preview or an item retry can commit without a worker receipt.
            # Count the same authorized items the list can show, before filters.
            done = sum(
                item["item_id"] in outcomes or item["item_id"] in newest for item in visible
            )
            failure_message = None
            if state == "failed":
                if job.error_json.get("code") == "VKS_VERSION_CONFLICT":
                    failure_message = "生成期间资料或关联已变化，请重新选择目标并生成预览。"
                elif done:
                    failure_message = "批量生成中断，已保留现有处理结果。"
                else:
                    failure_message = "批量预览生成失败，请重新生成。"
            excluded = set(filters.excluded_item_ids) if filters else set()
            unchanged = set(filters.unchanged_item_ids) if filters else set()
            insufficient = set(filters.insufficient_item_ids) if filters else set()
            status_filter = filters.status if filters else "all"
            needle = filters.q.strip().casefold() if filters else ""
            unresolved = 0
            counts = Counter()
            prepared = []
            for item in visible:
                identity = item["item_id"]
                if identity in excluded:
                    continue
                outcome = outcomes.get(identity, {})
                preview_id = (outcome.get("preview_id") if item["form"].get("enrich")
                              else newest.get(identity) or outcome.get("preview_id"))
                if identity in unchanged or outcome.get("status") == "unchanged":
                    preview_id, status = None, "unchanged"
                elif identity in insufficient:
                    preview_id, status = None, "insufficient"
                else:
                    status = "generated" if preview_id else outcome.get("status", "pending")
                counts[status] += 1
                needs_attention = not preview_id and status != "unchanged"
                unresolved += needs_attention
                if status_filter == "needs_attention":
                    if not needs_attention:
                        continue
                elif status_filter != "all" and status_filter != status:
                    continue
                form = item["form"]
                if (
                    needle
                    and needle
                    not in " ".join(
                        [
                            form["target"]["label"],
                            form["target"]["route"],
                            form["context"].get("page_title", ""),
                            form["context"].get("section_title", ""),
                        ]
                    ).casefold()
                ):
                    continue
                prepared.append((item, outcome, status, preview_id))
        rows = []
        for item, outcome, status, preview_id in prepared[offset : offset + limit]:
            value = item["form"]
            row = {
                "item_id": item["item_id"],
                "label": value["target"]["label"],
                "module_label": value["context"].get("page_title") or value["target"]["label"],
                "status": status,
                "preview_id": preview_id,
                "can_confirm": bool(preview_id),
                "request": {**value, "batch_id": jid, "item_id": item["item_id"]},
            }
            if status == "unchanged":
                row["message"] = "没有核实到可新增的内容，原关联保持不变。"
            if status == "failed":
                restricted = outcome.get("reason_code") == "VKS_REASSOCIATION_BASELINE_RESTRICTED"
                row["error"] = {
                    "code": outcome.get("error_code", "VKS_MODEL_FAILED"),
                    "message": "当前模型可用的资料不包含本项原关联的完整依据。可核对依据后重试，或从本次移除。"
                    if restricted
                    else {
                        **BLOCKED,
                        "unresolved_baseline": "原引用未能完整定位，已保留原关联。资料更新后可重新核对。",
                        "missing_citations": "正文引用未通过逐项核对，已保留原关联。",
                        "source_conflict": "正文与所引原文不一致，已保留原关联。",
                        "source_order": "正文编号与章节顺序无法唯一对应，已保留原关联。",
                        "outside_candidates": "引用的章节不在本项候选范围内，请重新生成。",
                        "unmapped_citation": "正文引用编号没有对应章节，请重新生成本项。",
                    }.get(outcome.get("reason_code"), "本项预览未完成，可修改方向后重试。"),
                }
                if outcome.get("reason_code") == "missing_citations" and outcome.get("positions"):
                    positions = "、".join(map(str, outcome["positions"]))
                    row["error"]["message"] = f"第 {positions} 项依据缺少正文引用，已保留原关联。"
                if outcome.get("error_code") == "VKS_VERSION_CONFLICT":
                    row["error"]["message"] = "此项依据或关联已更改，已保留其他结果。请使用最新内容重新生成此项。"
            elif status == "insufficient" and item["item_id"] not in insufficient:
                message = outcome.get("detail_loss") or {
                    **REFUSALS,
                    "no_citations": "模型未返回可核对的章节引用，请补充直接说明本项的资料或明确关联方向。",
                    "low_confidence": "模型返回了引用，但关联置信度不足。请核对入口和适用范围后重试。",
                }.get(outcome.get("reason_code"))
                if message:
                    row["error"] = {"code": "VKS_INVALID_EVIDENCE", "message": message}
            rows.append(row)
        # The total only covers currently authorized target metadata; generated
        # full-text permissions are checked again when its card is opened.
        return {
            "job_id": jid,
            "state": state,
            "timing": timing,
            "processed": done,
            "active_phases": list(phases.values()) if state == "running" else [],
            "total": len(visible),
            "counts": {status: counts[status] for status in ("generated", "failed", "insufficient", "pending", "unchanged")},
            "items": rows,
            "next_offset": offset + limit if offset + limit < len(prepared) else None,
            **({"failure_message": failure_message} if failure_message else {}),
            **({"matched_total": len(prepared), "unresolved_total": unresolved} if filters else {}),
        }

    def confirm(self, actor, pid, form):
        with ReadingService(self.service).db() as s:
            job = self._job(s, actor, pid, form.job_id)
            if job.state not in TERMINAL:
                raise DomainError("VKS_STATE_CONFLICT", "请等待本次预览完成，或先停止生成", 409)
        edits = {edit.preview_id: edit.point for edit in form.edits}
        if len(edits) != len(form.edits):
            raise DomainError("VKS_INVALID_INPUT", "同一预览只能提交一份编辑稿", 422)
        return self.engine.confirm_reassociations(actor, pid, form.preview_ids, batch_id=form.job_id, edits=edits)


def run_reassociation_batch(service, jid):
    """Fence every admission/commit; persist only opaque preview references."""
    engine = _preview_engine(service)
    with ReadingService(service).db() as s:
        job = s.get(Job, jid)
        if not job or job.kind != KIND or job.state != "running":
            raise DomainError("VKS_STATE_CONFLICT", "预览任务未运行", 409)
        pid, owner, attempt = job.project_id, job.created_by, job.attempt
        payload = deepcopy(job.input_json)
        outcomes = deepcopy(job.result_json.get("items", {}))

    def fence(s):
        row = s.get(Job, jid, populate_existing=True)
        if (
            not row
            or row.attempt != attempt
            or row.state != "running"
            or row.cancel_requested
            or not row.lease_until
            or row.lease_until <= now()
        ):
            raise DomainError("VKS_CANCELLED", "本次预览已停止", 409)
        actor = current_actor(service, owner, pid, s, job=row)
        service.require(s, actor, pid, "knowledge:edit")
        analysis = s.get(Analysis, payload["analysis_set_id"], populate_existing=True)
        if (not analysis or analysis.project_id != pid or analysis.state == "frozen"
                or pending_migration(s, pid, analysis.id)
                or (analysis.selection_version != payload["selection_version"]
                    and not independent_change(s, analysis.id, payload.get("draft_stamp")))):
            raise DomainError("VKS_VERSION_CONFLICT", "生成期间资料或关联已变化，请重新预览", 412)
        return actor

    def record(row, identity, value):
        completed = {**row.result_json.get("items", {}), identity: value}
        row.result_json = {"items": completed, "processed": len(completed), "total": len(payload["items"])}
        row.progress = min(99, int(len(completed) * 100 / len(payload["items"])))
        row.stage = "PREVIEW"
        row.updated_at = now()

    def one(item):
        identity = item["item_id"]
        with ReadingService(service).db() as s:
            actor = fence(s)
        form = ReassociationInput.model_validate({**item["form"], "batch_id": jid, "item_id": identity})

        def record_preview(s, preview_id):
            # The preview writer has already fenced this attempt in the same transaction.
            record(s.get(Job, jid), identity, {"status": "generated", "preview_id": preview_id})
            return preview_id

        try:
            answer = engine.reassociate(
                actor, pid, form, preview=True, validate_scope=fence, record_preview=record_preview,
            )
            return preview_outcome(answer, form._refusal)
        except DomainError as error:
            if error.code == "VKS_VERSION_CONFLICT":
                # Abort the job on draft-wide invalidation. A target-only conflict
                # must not cancel or repeat independent successful calls.
                with ReadingService(service).db() as s:
                    fence(s)
                return {"status": "failed", "error_code": error.code}
            if error.code in {"VKS_CANCELLED", "VKS_UNAUTHENTICATED", "VKS_FORBIDDEN"}:
                raise
            reason = error.details.get("reason_code")
            outcome = {"status": "failed", "error_code": error.code}
            if reason in BLOCKED or reason in ("outside_candidates", "unmapped_citation", "missing_citations", "unresolved_baseline", "source_order", "source_conflict"):
                outcome["reason_code"] = reason
            if reason == "missing_citations":
                outcome["positions"] = [i for i in error.details.get("positions", []) if type(i) is int and 1 <= i <= 20]
            return outcome

    def persist(identity, value):
        with service.db() as s:
            s.scalar(select(Project).where(Project.id == pid).with_for_update())
            row = s.scalar(select(Job).where(Job.id == jid).with_for_update().execution_options(populate_existing=True))
            fence(s)
            record(row, identity, value)

    # A worker may die after the immutable candidate commits and before its
    # progress receipt commits. Recover that exact preview, never regenerate it.
    with ReadingService(service).db() as s:
        actor = fence(s)
        recovered = {}
        for artifact in s.scalars(
            select(Artifact)
            .where(
                Artifact.project_id == pid,
                Artifact.metadata_json["batch_id"].as_string() == jid,
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        ):
            identity = artifact.metadata_json.get("item_id")
            if identity not in outcomes and identity not in recovered:
                engine._read_reassociation_preview(s, actor, pid, artifact.id)
                recovered[identity] = {"status": "generated", "preview_id": artifact.id}
    for identity, value in recovered.items():
        persist(identity, value)

    remaining = iter(item for item in payload["items"] if item["item_id"] not in outcomes and item["item_id"] not in recovered)
    # Standalone preview workers open their own database sessions. Reserve
    # connections for Studio reads, job leases and other local tasks.
    db_pool = service.engine.pool
    database_capacity = max(1, db_pool.size() // 2) if isinstance(db_pool, QueuePool) else 1
    capacity = min(request_concurrency(payload.get("concurrency", 3)), host_request_ceiling(), database_capacity)
    with (
        foreground(service, pid, payload["analysis_set_id"], (x["item_id"] for x in payload["items"]), jid),
        ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="vks-association-preview") as pool,
    ):
        pending = {}

        def admit():
            item = next(remaining, None)
            if item is not None:
                pending[pool.submit(one, item)] = item["item_id"]
                return True
            return False

        for _ in range(capacity):
            if not admit():
                break
        try:
            while pending:
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    identity = pending.pop(future)
                    value = future.result()
                    if not value.get("preview_id"):
                        persist(identity, value)
                    admit()
        except BaseException:
            for future in pending:
                future.cancel()
            raise
    with ReadingService(service).db() as s:
        return s.get(Job, jid).result_json


def install_reassociation_batches(app, service, actor, envelope):
    shared = ReassociationBatchService(service)
    ActorDep = Annotated[object, Depends(actor)]
    prefix = "/api/v3/projects/{pid}/interactive/reassociate"

    @app.get(prefix + "/status", response_model=PrototypeEnvelope[dict])
    @snapshot_read
    def status(pid: str, analysis_set_id: Ref, request: Request, a: ActorDep, include_selection: bool = False):
        return envelope(request, shared.status(a, pid, analysis_set_id, include_selection=include_selection))

    @app.get(prefix + "/timing", response_model=PrototypeEnvelope[dict])
    def timing(pid: str, request: Request, a: ActorDep):
        return envelope(request, shared.timing(a, pid))

    @app.get("/api/v3/projects/{pid}/associations/management", response_model=PrototypeEnvelope[dict])
    def management(
        pid: str,
        analysis_set_id: Ref,
        request: Request,
        a: ActorDep,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=500, ge=1, le=1000),
        version: str | None = Query(default=None, max_length=64),
        q: str = Query(default="", max_length=2000),
    ):
        return envelope(request, shared.management(
            a, pid, analysis_set_id, offset=offset, limit=limit, version=version, q=q,
            include_scan=request.headers.get("prefer") in {"include-scan", "include-scan-lazy"},
            defer_sources=request.headers.get("prefer") == "include-scan-lazy",
        ))

    @app.get(prefix + "/targets", response_model=PrototypeEnvelope[dict])
    def targets(
        pid: str,
        analysis_set_id: str,
        request: Request,
        a: ActorDep,
        module_only: bool = True,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=200),
        mode: Literal["all", "missing"] = "all",
        q: str = Query(default="", max_length=200),
    ):
        return envelope(request, shared.targets(a, pid, analysis_set_id, module_only, offset, limit, mode, q))

    @app.post(prefix + "/batch-preview", response_model=PrototypeEnvelope[dict])
    def create(
        pid: str,
        payload: BatchPreviewInput,
        request: Request,
        a: ActorDep,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None, max_length=96),
    ):
        return envelope(request, shared.enqueue(
            a, pid, payload, if_match, idempotency_key,
            before_enqueue=lambda: require_api_key_batch(service, request, a, pid, "批量关联预览"),
        ))

    @app.get(prefix + "/batch-preview/{jid}", response_model=PrototypeEnvelope[dict])
    def listing(
        pid: str,
        jid: str,
        request: Request,
        a: ActorDep,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
    ):
        return envelope(request, shared.listing(a, pid, jid, offset, limit))

    @app.post(prefix + "/batch-preview/{jid}/results", response_model=PrototypeEnvelope[dict])
    def query_results(pid: str, jid: str, payload: BatchResultQuery, request: Request, a: ActorDep):
        return envelope(request, shared.listing(a, pid, jid, payload.offset, payload.limit, filters=payload))

    @app.post(prefix + "/batch-confirm", response_model=PrototypeEnvelope[dict])
    def confirm(pid: str, payload: BatchConfirmInput, request: Request, a: ActorDep):
        return envelope(request, shared.confirm(a, pid, payload))
