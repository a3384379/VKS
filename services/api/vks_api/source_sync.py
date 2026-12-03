"""Opaque client consent + verified upload -> durable import event. No client paths."""

from collections import Counter, defaultdict
from copy import deepcopy
from typing import Any, Literal
from uuid import UUID
from fastapi import Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from .models import Analysis, Artifact, Audit, Entity, Job, Project, Revision, Selection
from .service import DomainError, sha
from .v2_contracts import Envelope, JobOutput
from packages.collector.empty_directory import KIND as EMPTY_DIRECTORY_KIND, parse_empty_receipt
from packages.collector.sync import snapshot_delta
from packages.analyzers.vks_ingest import _read_zip, _json, _schema, safe_path, BundleError


class SyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(pattern=r"^[a-z0-9-]{8,64}$")
    consent_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    artifact_id: str = Field(min_length=1, max_length=36)
    snapshot_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    previous_snapshot_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    analysis_set_id: str | None = None
    detect_changes: bool = False


class SyncResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: UUID
    expected_document_revision_id: UUID
    choice: Literal["keep_source", "keep_vks", "merged"]


class SyncAccepted(BaseModel):
    profile_id: str
    snapshot_sha256: str
    delta: dict[str, Any]
    job: JobOutput


def source_scope(sources):
    """Version-independent identity of the explicitly authorized full snapshot."""
    scope = {}
    for source in sources:
        key = source["source_id"]
        if key in scope:
            raise DomainError("VKS_SYNC_SCOPE_CHANGED", "同步来源身份重复，请重新核对采集范围", 409)
        scope[key] = {
            "provider": source["provider"],
            "root": source["root"],
            "role": source["role"],
            "service_key": source.get("service_key", key),
            "connector_ref": source.get("connector_ref"),
        }
    return scope


class SourceSyncService:
    def __init__(self, service):
        self.service = service

    def create(self, actor, pid, payload, key):
        service = self.service
        with service.db() as s:
            service.require(s, actor, pid, "source:import")
            s.scalar(select(Project).where(Project.id == pid).with_for_update())

            def save():
                if payload.get("detect_changes"):
                    service.require(s, actor, pid, "analysis:run")
                if payload.get("analysis_set_id"):
                    analysis = s.get(Analysis, payload["analysis_set_id"])
                    if not analysis or analysis.project_id != pid:
                        raise DomainError("VKS_NOT_FOUND", "未找到同步目标草稿", 404)
                    if analysis.state == "frozen":
                        raise DomainError("VKS_STATE_CONFLICT", "已发布基线不能同步写入，请选择草稿", 409)
                base = (
                    select(Job)
                    .join(Audit, Audit.resource_id == Job.id)
                    .where(
                        Audit.project_id == pid,
                        Audit.action == "source_sync.enqueue",
                        Audit.metadata_json["profile_id"].as_string() == payload["profile_id"],
                    )
                )
                latest = s.scalar(base.order_by(Audit.created_at.desc(), Audit.id.desc()).limit(1))
                if latest and latest.created_by != actor.id:
                    raise DomainError("VKS_NOT_FOUND", "未找到当前身份的同步范围", 404)
                if s.scalar(base.where(Job.state.in_(("queued", "running", "retry_wait", "cancelling"))).limit(1)):
                    raise DomainError("VKS_STATE_CONFLICT", "此同步范围已有未完成任务，请继续查询原任务", 409)
                before, prior_documents = {}, {}
                previous = s.scalar(
                    base.where(Job.state == "succeeded").order_by(Audit.created_at.desc(), Audit.id.desc()).limit(1)
                )
                if previous:
                    metadata = previous.input_json["_source_sync"]
                    if metadata["consent_sha256"] != payload["consent_sha256"]:
                        raise DomainError("VKS_SYNC_SCOPE_CHANGED", "授权范围改变，请重新建立同步配置", 409)
                    if metadata["snapshot_sha256"] != payload.get("previous_snapshot_sha256"):
                        raise DomainError("VKS_VERSION_CONFLICT", "同步游标已变化，请查询原任务或重新核对", 412)
                    before = metadata["manifest"]
                    prior_documents = metadata.get("document_paths", {})
                elif payload.get("previous_snapshot_sha256"):
                    raise DomainError("VKS_VERSION_CONFLICT", "同步游标没有可验证的成功记录", 412)
                raw, _ = service._upload_data(s, actor, pid, payload["artifact_id"])
                if sha(raw) != payload["snapshot_sha256"]:
                    raise DomainError("VKS_HASH_MISMATCH", "同步包摘要不一致", 422)
                # Only verify the byte manifest here. Semantic/AST work belongs
                # to the durable worker, outside this cursor transaction.
                empty_directory = False
                try:
                    files = _read_zip(raw)
                    manifest = _json(files["manifest.json"])
                    project_key = s.get(Project, pid).key
                    empty_directory = manifest.get("kind") == EMPTY_DIRECTORY_KIND
                    if empty_directory:
                        if (
                            not previous or not before or not payload.get("analysis_set_id")
                            or previous.result_json.get("analysis_set_id") != payload["analysis_set_id"]
                        ):
                            raise DomainError(
                                "VKS_VERSION_CONFLICT", "空目录回执需要同一草稿的前次成功同步记录", 412,
                            )
                        manifest = parse_empty_receipt(
                            files, project_key, payload.get("previous_snapshot_sha256"),
                        ).manifest
                    else:
                        _schema(manifest, "import_manifest.schema.json")
                    if manifest.get("selectionManifest"):
                        raise DomainError(
                            "VKS_SYNC_SCOPE_CHANGED", "实体选择包不能作为完整来源同步，请采集完整授权快照", 409
                        )
                    if manifest["project_key"] != project_key:
                        raise DomainError("VKS_PROJECT_MISMATCH", "同步包不属于当前项目", 422)
                    scope = source_scope(manifest["sources"])
                    if previous and previous.input_json["_source_sync"].get("source_scope") != scope:
                        raise DomainError("VKS_SYNC_SCOPE_CHANGED", "同步来源身份或范围改变，请重新建立同步配置", 409)
                    current = {}
                    source_manifests = {source: {} for source in scope}
                    for row in manifest["artifacts"]:
                        path = safe_path(row["path"])
                        content = files.get(path)
                        if (
                            path in current
                            or content is None
                            or len(content) != row["size_bytes"]
                            or sha(content) != row["sha256"]
                        ):
                            raise DomainError("VKS_HASH_MISMATCH", "同步文件清单或实际字节不一致", 422)
                        if row["source_id"] not in source_manifests:
                            raise DomainError("VKS_SYNC_SCOPE_CHANGED", "同步文件引用了未授权来源", 409)
                        current[path] = row["sha256"]
                        source_manifests[row["source_id"]][path] = row["sha256"]
                except BundleError as exc:
                    raise DomainError(exc.code, exc.message, 422) from None
                delta = snapshot_delta(
                    before, current, scope_before=payload["consent_sha256"], scope_after=payload["consent_sha256"],
                    confirmed_empty=empty_directory,
                )
                if delta["scope_anomaly"]:
                    raise DomainError("VKS_SYNC_SCOPE_ANOMALY", "大量材料缺失，核对授权范围后再同步", 409)
                if previous:
                    before_sources = previous.input_json["_source_sync"].get("source_manifests", {})
                    if set(before_sources) != set(source_manifests):
                        raise DomainError(
                            "VKS_SYNC_SCOPE_CHANGED", "原同步记录无法证明各来源完整范围，请重新建立同步配置", 409
                        )
                    if any(
                        snapshot_delta(
                            before_sources[source],
                            current_files,
                            scope_before=payload["consent_sha256"],
                            scope_after=payload["consent_sha256"],
                            confirmed_empty=empty_directory,
                        )["scope_anomaly"]
                        for source, current_files in source_manifests.items()
                    ):
                        raise DomainError("VKS_SYNC_SCOPE_ANOMALY", "单一来源大量材料缺失，核对授权范围后再同步", 409)
                body = dict(
                    kind="bundle",
                    artifact_ids=[payload["artifact_id"]],
                    _source_sync=dict(
                        profile_id=payload["profile_id"],
                        consent_sha256=payload["consent_sha256"],
                        snapshot_sha256=payload["snapshot_sha256"],
                        previous_snapshot_sha256=payload.get("previous_snapshot_sha256"),
                        manifest=current,
                        previous_manifest=before,
                        previous_document_paths=prior_documents,
                        source_scope=scope,
                        source_manifests=source_manifests,
                        delta=delta,
                        **({"empty_directory": True} if empty_directory else {}),
                        detect_changes=payload.get("detect_changes", False),
                        from_release_id=s.get(Project, pid).current_release_id
                        if payload.get("detect_changes")
                        else None,
                    ),
                )
                if payload.get("analysis_set_id"):
                    body["analysis_set_id"] = payload["analysis_set_id"]
                job = service._new_job(s, actor, pid, "import", body)
                service.audit(
                    s,
                    actor,
                    pid,
                    "source_sync.enqueue",
                    job.id,
                    metadata={k: payload[k] for k in ("profile_id", "consent_sha256", "snapshot_sha256")},
                )
                return dict(
                    profile_id=payload["profile_id"],
                    snapshot_sha256=payload["snapshot_sha256"],
                    delta=delta,
                    job=service.job_dto(job),
                )

            return service.idem(s, actor, pid, "source_sync.create", key, payload, save)

    @staticmethod
    def _documents(s, analysis_id):
        if not analysis_id:
            return {}
        return {
            entity.stable_key: (entity, revision)
            for entity, revision in s.execute(
                select(Entity, Revision)
                .join(Selection, Selection.entity_id == Entity.id)
                .join(Revision, Revision.id == Selection.entity_revision_id)
                .where(Selection.analysis_set_id == analysis_id, Entity.type == "document")
            )
        }

    @staticmethod
    def _document_path(s, revision):
        path = revision.locator.get("path") or revision.locator.get("relative_path")
        if path:
            return path
        aid = revision.metadata_json.get("original_artifact_id") or revision.artifact_id
        artifact = s.get(Artifact, aid) if aid else None
        return artifact.relative_path if artifact else None

    def _carry_unique_moves(self, s, bundle, context, selected):
        moves = context.get("delta", {}).get("moved") or ()
        previous, current = context.get("previous_manifest", {}), context["manifest"]
        before_counts, after_counts = Counter(previous.values()), Counter(current.values())
        previous_by_path, incoming_by_path = defaultdict(list), defaultdict(list)
        source_by_path = {row["path"]: row["source_id"] for row in bundle.artifacts}
        remembered_paths = {key: path for path, key in context.get("previous_document_paths", {}).items()}
        for key, (_, revision) in selected.items():
            if revision.metadata_json.get("logical_source_key") in context["source_scope"]:
                path = remembered_paths.get(key) or self._document_path(s, revision)
                previous_by_path[path].append((key, revision))
        for row in bundle.entities:
            if row["type"] == "document":
                incoming_by_path[row["artifact_path"]].append(row)
        renamed, old_paths = {}, {}
        pairs = [(path, path) for path in previous_by_path.keys() & incoming_by_path.keys()]
        for move in moves:
            old, new, digest = move["from"], move["to"], move["sha256"]
            if before_counts[digest] == 1 and after_counts[digest] == 1:
                pairs.append((old, new))
        for old, new in pairs:
            before, after = previous_by_path[old], incoming_by_path[new]
            if len(before) != 1 or len(after) != 1:
                continue
            (key, revision), row = before[0], after[0]
            new_key = row["stable_key"]
            if new_key in selected or source_by_path[new] != revision.metadata_json.get("logical_source_key") or (
                row.get("metadata", {}).get("portable_document") or row.get("metadata", {}).get("reference_sidecar")
            ):
                continue
            renamed[new_key] = key
            old_paths[key] = old
        if not renamed:
            return bundle, {}
        bundle = deepcopy(bundle)
        for row in bundle.entities:
            if row["type"] == "document" and row["stable_key"] in renamed:
                row["stable_key"] = renamed[row["stable_key"]]
            elif row["type"] == "section":
                key = row["metadata"].get("document_key")
                if key in renamed:
                    row["metadata"]["document_key"] = renamed[key]
        for row in bundle.relations:
            for field in ("from_key", "to_key"):
                row[field] = renamed.get(row[field], row[field])
        return bundle, old_paths

    def _overlap(self, s, job, actor, bundle, selected, moved_paths):
        context = job.input_json["_source_sync"]
        previous, incoming = context.get("previous_manifest", {}), context["manifest"]
        submitted = {row["stable_key"]: row for row in bundle.entities if row["type"] == "document"}
        resolutions = context.get("resolutions", {})
        preserve, remove, conflicts = set(), set(), []
        for key, (entity, revision) in selected.items():
            metadata = revision.metadata_json
            if metadata.get("source_kind") != "platform_draft" or metadata.get("logical_source_key") not in context["source_scope"]:
                continue
            item = submitted.get(key)
            path = (item or {}).get("artifact_path") or self._document_path(s, revision)
            if not path or (item and revision.content == item["content"]):
                continue
            old_path = moved_paths.get(key, path)
            if old_path in previous and incoming.get(path) == previous[old_path]:
                preserve.add(entity.id)
                continue
            if actor is None or not self.service._visible_revision(s, actor, job.project_id, revision):
                raise DomainError("VKS_NOT_FOUND", "未找到当前身份可同步的文档", 404)
            resolution = resolutions.get(entity.id)
            if resolution and resolution["expected_document_revision_id"] == revision.id:
                if resolution["choice"] in {"keep_vks", "merged"}:
                    preserve.add(entity.id)
                elif not item:
                    remove.add(entity.id)
                continue
            conflicts.append({
                "document_id": entity.id, "document_revision_id": revision.id,
                "source_action": "changed" if item else "removed",
            })
        if conflicts:
            raise DomainError(
                "VKS_SYNC_DOCUMENT_CONFLICT", "本机来源与 Studio 都修改了正文，已保留两份内容",
                409, {"conflicts": conflicts[:100]},
            )
        return preserve, remove

    def conflicts(self, actor, pid, job_id):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "source:read")
            job = s.get(Job, job_id)
            if not job or job.project_id != pid or not job.input_json.get("_source_sync") or (
                job.created_by != actor.id and not self.service._can(s, actor, pid, "project:manage")
            ):
                raise DomainError("VKS_NOT_FOUND", "未找到当前身份可读取的同步任务", 404)
            if job.state != "failed" or job.error_json.get("code") != "VKS_SYNC_DOCUMENT_CONFLICT":
                return {"items": []}
            payload = job.error_json.get("details", {}).get("conflicts", [])
            rows = []
            for item in payload:
                choice = s.get(Selection, (job.input_json["analysis_set_id"], item["document_id"]))
                row = s.get(Revision, choice.entity_revision_id) if choice else None
                if row is None or not self.service._visible_revision(s, actor, pid, row):
                    continue
                rows.append({
                    **item,
                    "title": row.name,
                    "current_revision_id": row.id,
                    "studio_excerpt": row.content[:3000],
                    "resolution": job.input_json["_source_sync"].get("resolutions", {}).get(item["document_id"]),
                })
            if rows and self.service._can(s, actor, pid, "source:import"):
                digest = job.input_json["_source_sync"]["snapshot_sha256"]
                raw = (self.service.data_dir / "objects" / digest).read_bytes()
                if sha(raw) != digest:
                    raise DomainError("VKS_INTEGRITY_ERROR", "原同步材料校验失败", 409)
                files = _read_zip(raw)
                for item in rows:
                    row = s.get(Revision, item["current_revision_id"])
                    aid = row.metadata_json.get("original_artifact_id")
                    artifact = s.get(Artifact, aid) if aid else None
                    if artifact and artifact.relative_path in files:
                        item["source_excerpt"] = files[artifact.relative_path].decode("utf-8-sig", "replace")[:3000]
            return {"items": rows}

    def resolve(self, actor, pid, job_id, form):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            job = s.scalar(select(Job).where(Job.id == job_id, Job.project_id == pid).with_for_update())
            if not job or not job.input_json.get("_source_sync") or (
                job.created_by != actor.id and not self.service._can(s, actor, pid, "project:manage")
            ):
                raise DomainError("VKS_NOT_FOUND", "未找到当前身份可读取的同步任务", 404)
            if job.state != "failed" or job.error_json.get("code") != "VKS_SYNC_DOCUMENT_CONFLICT":
                raise DomainError("VKS_STATE_CONFLICT", "同步任务目前没有待处理的正文冲突", 409)
            conflicts = job.error_json.get("details", {}).get("conflicts", [])
            doc = next((row for row in conflicts if row["document_id"] == form["document_id"]), None)
            chosen = s.get(Selection, (job.input_json["analysis_set_id"], form["document_id"]))
            revision = s.get(Revision, chosen.entity_revision_id) if chosen else None
            if not doc or not revision or not self.service._visible_revision(s, actor, pid, revision):
                raise DomainError("VKS_NOT_FOUND", "未找到当前身份可编辑的冲突文档", 404)
            self.service._version(revision.id, form["expected_document_revision_id"])
            if form["choice"] == "merged" and revision.id == doc["document_revision_id"]:
                raise DomainError("VKS_STATE_CONFLICT", "请先在 Studio 保存合并后的文档", 409)
            context = dict(job.input_json["_source_sync"])
            context["resolutions"] = {**context.get("resolutions", {}), form["document_id"]: form}
            job.input_json = {**job.input_json, "_source_sync": context}
            return {"job_id": job.id, "document_id": form["document_id"], "choice": form["choice"]}

    def persist(self, s, job, bundle, actor=None):
        from .knowledge import persist_bundle

        scope = job.input_json["_source_sync"].get("source_scope")
        if not scope or scope != source_scope(bundle.sources):
            raise DomainError("VKS_SYNC_SCOPE_CHANGED", "同步来源范围无法验证，请重新建立同步配置", 409)
        if any(item.get("parse_status") == "failed" for item in bundle.artifacts) or any(
            item.get("code") in {"VKS_JAVA_SYNTAX", "VKS_JAVA_LIMIT", "VKS_MYBATIS_LIMIT", "VKS_MYBATIS_UNSAFE_XML"}
            for item in bundle.issues
        ):
            raise DomainError("VKS_SYNC_INCOMPLETE", "同步材料解析不完整，保留原草稿和同步游标", 409)
        aid = job.input_json.get("analysis_set_id")
        if aid:
            analysis = s.scalar(select(Analysis).where(Analysis.id == aid).with_for_update())
            if not analysis or analysis.project_id != job.project_id or analysis.state == "frozen":
                raise DomainError("VKS_STATE_CONFLICT", "原同步草稿已不可写入，保留上次游标", 409)
        before = self._documents(s, aid)
        bundle, moves = self._carry_unique_moves(s, bundle, job.input_json["_source_sync"], before)
        preserve, remove = self._overlap(s, job, actor, bundle, before, moves)
        result = persist_bundle(
            self.service,
            s,
            job.project_id,
            job.created_by,
            bundle,
            job.input_json.get("analysis_set_id"),
            complete_sources=scope,
            actor=actor,
            preserve_documents=preserve,
            remove_documents=remove,
        )
        document_paths = {
            row["artifact_path"]: row["stable_key"] for row in bundle.entities if row["type"] == "document"
        }
        job.input_json = {
            **job.input_json, "_source_sync": {**job.input_json["_source_sync"], "document_paths": document_paths},
        }
        if actor is None:
            return result
        from .knowledge_maintenance_events import record_document_change

        after = self._documents(s, result["analysis_set_id"])
        changed = [row.id for key, (_, row) in after.items()
                   if key not in before or before[key][1].semantic_content_sha256 != row.semantic_content_sha256]
        removed = [row.id for key, (_, row) in before.items() if key not in after]
        if changed or removed:
            analysis = s.get(Analysis, result["analysis_set_id"])
            event = record_document_change(
                self.service, s, actor, analysis, revision_ids=changed + removed, kind="source_imported",
            )
            result = dict(result, knowledge_event_id=event)
        return result

    def finalize(self, s, job, actor, result):
        context = job.input_json.get("_source_sync", {})
        if not context.get("detect_changes"):
            return result
        self.service.require(s, actor, job.project_id, "analysis:run")
        if not context.get("from_release_id"):
            return dict(result, change_detection={"state": "not_applicable", "reason": "no_release_baseline"})
        drift = self.service._new_job(
            s,
            actor,
            job.project_id,
            "detect_drift",
            dict(analysis_set_id=result["analysis_set_id"], from_release_id=context["from_release_id"]),
        )
        self.service.audit(
            s,
            actor,
            job.project_id,
            "source_sync.impact_enqueued",
            drift.id,
            metadata={"source_job_id": job.id, "profile_id": context["profile_id"]},
        )
        return dict(
            result,
            impact_job_id=drift.id,
            change_detection={"state": "queued", "from_release_id": context["from_release_id"]},
        )


def install_source_sync(app, service, actor, envelope):
    sync = SourceSyncService(service)

    @app.get(
        "/api/v2/collector-agent",
        response_class=Response,
        responses={200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    def download(a=Depends(actor)):
        from packages.collector import ARCHIVE_NAME
        from packages.collector.distribution import distribution

        raw = distribution()
        return Response(
            raw,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{ARCHIVE_NAME}"',
                "X-Content-SHA256": sha(raw),
                "Cache-Control": "no-store",
            },
        )

    @app.post("/api/v2/projects/{pid}/source-syncs", status_code=202, response_model=Envelope[SyncAccepted])
    def create(pid: str, payload: SyncInput, request: Request, a=Depends(actor), idempotency_key: str = Header(...)):
        return envelope(request, sync.create(a, pid, payload.model_dump(), idempotency_key))


    @app.post("/api/v2/projects/{pid}/source-syncs/{job_id}/resolve")
    def resolve(pid: str, job_id: UUID, payload: SyncResolution, request: Request, a=Depends(actor)):
        return envelope(request, sync.resolve(a, pid, str(job_id), payload.model_dump(mode="json")))

    @app.get("/api/v2/projects/{pid}/source-syncs/{job_id}/conflicts")
    def conflicts(pid: str, job_id: UUID, request: Request, a=Depends(actor)):
        return envelope(request, sync.conflicts(a, pid, str(job_id)))
