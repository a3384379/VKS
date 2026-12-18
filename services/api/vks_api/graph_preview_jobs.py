"""Durable graph generation using the existing Job and model budget machinery."""

import os
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select

from .business_graph_generation import GraphGenerationRequest, GraphGenerator, StoredGraphProposal
from .business_graphs import MAX_GRAPH_BYTES, BusinessGraphService, missing
from .chatgpt_plan import current_selection
from .integration_models import GraphPreviewCheckpoint
from .integration_requests import REQUEST
from .jobs import current_actor
from .models import Job, Project, now
from .service import DomainError, canonical, sha

KIND = "graph_generation_preview"


class GraphJobView(BaseModel):
    job_id: UUID
    kind: str = KIND
    state: str
    graph_key: str
    source_release_id: UUID


def enabled():
    return os.getenv("VKS_GRAPH_PREVIEW_JOBS", "1") == "1"


def channel(config):
    keys = ("model_id", "protocol", "base_url", "model", "max_input_tokens", "max_output_tokens")
    return sha(canonical({key: config.get(key) for key in keys}))


def view(job):
    return GraphJobView(
        job_id=job.id, state=job.state, graph_key=job.input_json["graph_key"],
        source_release_id=job.input_json["source_release_id"],
    )


def queue(generator, actor, pid, key, form, request_key):
    from .integration_sync import bind_write_target

    bind_write_target(form.release_id or form.analysis_set_id)
    service = generator.service
    payload = {"graph_key": key, "form": form.model_dump(mode="json")}

    def replay(s, wrapped):
        job = s.get(Job, wrapped["job_id"])
        if not job or job.project_id != pid or job.kind != KIND or job.created_by != actor.id:
            raise missing()
        return view(job)

    def inspect_request(s):
        service.require(s, actor, pid, "knowledge:edit")
        existing = service._idempotency_record(s, actor, pid, KIND, request_key, sha(canonical(payload)))
        if existing:
            return replay(s, existing.response_json), None
        if not enabled() or current_selection(actor, pid):
            raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "此模型渠道使用当前窗口生成", 409)
        target = generator._generation_target(s, actor, pid, key, form)
        _, config, _, _, fingerprint, _ = generator._prepare(s, actor, pid, key, target)
        if config.get("_chatgpt_plan"):
            raise DomainError("VKS_INVALID_SCOPE", "该模型渠道需要保留当前窗口", 409)
        return None, {
            "source_release_id": str(target.release.id), "existing_version": target.existing_version,
            "input_fingerprint": fingerprint, "model_channel": channel(config),
        }

    def accept(s, frozen):
        service.require(s, actor, pid, "knowledge:edit")

        def create():
            job = service._new_job(s, actor, pid, KIND, {**payload, **frozen})
            return {"job_id": job.id}

        return replay(s, service.idem(s, actor, pid, KIND, request_key, payload, create))

    if (request := REQUEST.get()) and request.sync:
        # A rejected preflight belongs to the same sync operation as the job.
        with service.db() as s:
            existing, frozen = inspect_request(s)
            return existing if existing is not None else accept(s, frozen)
    with generator.graphs.reading.db() as s:
        existing, frozen = inspect_request(s)
        if existing is not None:
            return existing
    with service.db() as s:
        return accept(s, frozen)


@dataclass
class Execution:
    service: object
    job_id: str
    attempt: int
    pid: str
    payload: dict

    @property
    def preview_id(self):
        return UUID(self.job_id)

    def active(self, s):
        s.scalar(select(Project.id).where(Project.id == self.pid).with_for_update())
        job = s.scalar(select(Job).where(Job.id == self.job_id).with_for_update())
        if (not job or job.state != "running" or job.attempt != self.attempt or job.cancel_requested
                or not job.lease_until or job.lease_until <= now()):
            raise DomainError("VKS_CANCELLED", "任务已取消或租约失效", 409)
        actor = current_actor(self.service, job.created_by, self.pid, s, job=job)
        self.service.require(s, actor, self.pid, "knowledge:edit")
        return job, actor

    def stage(self, stage):
        with self.service.db() as s:
            job, _ = self.active(s)
            job.stage, job.updated_at = stage, now()

    def verify(self, target, config, fingerprint):
        if (str(target.release.id), target.existing_version, fingerprint, channel(config)) != (
            self.payload["source_release_id"], self.payload["existing_version"],
            self.payload["input_fingerprint"], self.payload["model_channel"],
        ) or config.get("_chatgpt_plan"):
            raise DomainError("VKS_VERSION_CONFLICT", "生成依据或模型渠道已变化，请重新创建任务", 412)

    def reserved(self, s, usage_id):
        job, _ = self.active(s)
        job.input_json = dict(job.input_json, _graph_usage_id=usage_id, _graph_sent=False)

    def sent(self):
        with self.service.db() as s:
            job, _ = self.active(s)
            job.input_json = dict(job.input_json, _graph_sent=True)
            job.stage, job.updated_at = "GRAPH_MODEL", now()

    def persist(self, s, proposal):
        data = proposal.model_dump(mode="json")
        if not proposal.adjusted and len(canonical(data).encode()) > MAX_GRAPH_BYTES:
            raise DomainError("VKS_LIMIT_EXCEEDED", "图谱预览超过保存上限", 413)
        s.add(GraphPreviewCheckpoint(job_id=self.job_id, proposal=data))

    def prepare(self, principal):
        generator = GraphGenerator(BusinessGraphService(self.service))
        with self.service.db() as s:
            job, _ = self.active(s)
            if s.get(GraphPreviewCheckpoint, job.id):
                return
            if model_submission_unknown(s, job):
                raise DomainError("VKS_GRAPH_MODEL_UNKNOWN", "模型请求结果未知，请核对用量后重新生成", 409)
        self.stage("GRAPH_EVIDENCE")
        generator.generate(
            principal, self.pid, self.payload["graph_key"], GraphGenerationRequest.model_validate(self.payload["form"]),
            execution=self,
        )


def load_checkpoint(generator, s, actor, pid, key, preview_id, *, require_success=True):
    checkpoint = s.get(GraphPreviewCheckpoint, str(preview_id))
    if checkpoint is None:
        return None
    job = s.get(Job, checkpoint.job_id)
    if (not job or job.project_id != pid or job.kind != KIND or job.created_by != actor.id
            or job.input_json["graph_key"] != key):
        raise missing()
    if require_success and job.state != "succeeded" and not recoverable_preview(s, job):
        raise missing()
    generator.service.require(s, actor, pid, "knowledge:edit")
    proposal = StoredGraphProposal.model_validate(checkpoint.proposal)
    if (
        str(proposal.preview_id) != job.id or str(proposal.created_by) != job.created_by
        or str(proposal.graph.project_id) != pid or proposal.graph.graph_key != key
        or str(proposal.graph.release_id) != job.input_json["source_release_id"]
    ):
        raise DomainError("VKS_OBJECT_CORRUPT", "图谱预览记录不一致", 409)
    return job, proposal


def finish(service, s, actor, job):
    generator = GraphGenerator(BusinessGraphService(service))
    pid, key = job.project_id, job.input_json["graph_key"]
    checkpoint = load_checkpoint(generator, s, actor, pid, key, job.id, require_success=False)
    if checkpoint is None:
        raise missing()
    _, proposal = checkpoint
    _, stale = generator._saved_preview_target(s, actor, pid, key, job, proposal)
    return dict(preview_result(job), preview_stale=stale)


def preview_result(job):
    form = job.input_json["form"]
    return {
        "preview_id": job.id, "source_release_id": job.input_json["source_release_id"],
        "graph_key": job.input_json["graph_key"], "operation": form.get("operation", "replace"),
        "analysis_set_id": form.get("analysis_set_id"),
    }


def recoverable_preview(s, job):
    if job.state != "failed" or job.cancel_requested:
        return False
    error = job.error_json.get("code")
    if error == "VKS_VERSION_CONFLICT":
        return True
    if error == "VKS_MODEL_NOT_CONFIGURED":
        from .ai_gateway import ModelUsage

        usage_id = job.input_json.get("_graph_usage_id")
        usage = s.get(ModelUsage, usage_id) if usage_id else None
        return bool(usage and usage.state == "succeeded" and usage.project_id == job.project_id)
    return False


def recover(service, s, actor, job):
    if not recoverable_preview(s, job) or not s.get(GraphPreviewCheckpoint, job.id):
        return False
    result = finish(service, s, actor, job)
    original_error = job.error_json["code"]
    job.result_json = result
    job.state, job.stage, job.progress = "succeeded", "COMPLETE", 100
    job.completeness = "complete"
    job.lease_until = None
    job.error_json = {}
    job.updated_at = now()
    service.audit(s, actor, job.project_id, "job.graph_preview_recovered", job.id,
                  metadata={"original_error": original_error})
    return True


def model_submission_unknown(s, job):
    if not job.input_json.get("_graph_sent"):
        return False
    from .ai_gateway import ModelUsage

    usage = s.get(ModelUsage, job.input_json.get("_graph_usage_id")) if job.input_json.get("_graph_usage_id") else None
    return not usage or usage.state != "not_sent"


def recover_usage(s, job):
    """Move an abandoned reservation into the conservative spend bucket."""
    from .ai_gateway import ModelLedger, ModelUsage

    reference = job.input_json.get("_graph_usage_id")
    usage = s.scalar(select(ModelUsage).where(ModelUsage.id == reference).with_for_update()) if reference else None
    if not usage or usage.state != "reserved":
        return
    ledger = s.scalar(select(ModelLedger).where(ModelLedger.id == usage.ledger_id).with_for_update())
    ledger.reserved_tokens -= usage.reservation_tokens
    ledger.reserved_cost_micro -= usage.reservation_cost_micro
    if job.input_json.get("_graph_sent"):
        ledger.spent_tokens += usage.reservation_tokens
        ledger.spent_cost_micro += usage.reservation_cost_micro
        usage.input_tokens = usage.reservation_tokens
        usage.cost_micro = usage.reservation_cost_micro
        usage.state = "uncertain"
    else:
        usage.state = "not_sent"
