"""Exact source identities shared by VKS knowledge workbench services."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .document_reference_contracts import Digest, LogicalKey, ReferenceBaseline


class Scope(ReferenceBaseline):
    project_id: UUID
    release_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    analysis_set_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    selection_version: int | None = Field(default=None, ge=1, strict=True, exclude_if=lambda value: value is None)
    manifest_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    scope_fingerprint: Digest
    generation: Digest | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def require_exact_version(self):
        if self.release_id is not None:
            if self.manifest_sha256 is None or self.selection_version is not None:
                raise ValueError("保存版本需要准确的清单摘要")
        elif self.selection_version is None or self.manifest_sha256 is not None:
            raise ValueError("工作草稿需要准确的选择版本")
        return self


class SourceSpan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)
    unit: Literal["unicode_codepoint"]

    @model_validator(mode="after")
    def nonempty(self):
        if self.end <= self.start:
            raise ValueError("原文范围的结束位置必须晚于起始位置")
        return self


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str | None = Field(default=None, max_length=128)
    document_id: UUID
    document_revision_id: UUID
    document_key: LogicalKey | None = None
    section_revision_id: UUID | None = None
    section_key: LogicalKey | None = None
    content_sha256: Digest
    source_span: SourceSpan | None = None
    quote: str | None = Field(default=None, min_length=1, max_length=24000)
    composite_content_fingerprint: Digest | None = None
    source_scope: Scope
    scope_relation: Literal["root", "pinned_dependency"]

    @model_validator(mode="after")
    def exact_source(self):
        if (self.section_revision_id is None) != (self.section_key is None):
            raise ValueError("章节证据需要准确修订及章节键")
        if self.scope_relation == "pinned_dependency" and self.source_scope.release_id is None:
            raise ValueError("固定依赖需要准确的保存版本")
        if self.quote is not None and (
            self.source_span is None or len(self.quote) != self.source_span.end - self.source_span.start
        ):
            raise ValueError("引文与原文码点范围长度不一致")
        return self


class AssessmentSubject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graph_key: LogicalKey
    gap_key: LogicalKey


class AssessmentQuote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pack_id: UUID
    item_id: str = Field(min_length=1, max_length=128)
    quote: str = Field(min_length=1, max_length=6000)


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assessment_id: UUID
    origin: Literal["service_model", "external_agent", "manual", "legacy"]
    subject: AssessmentSubject
    input_fingerprint: Digest | None = None
    answerability: Literal["answerable", "insufficient", "conflicting", "unknown"]
    validity: Literal["current", "stale", "unavailable", "unknown"]
    reason: str = Field(max_length=6000)
    quotes: list[AssessmentQuote] = Field(default_factory=list, max_length=40)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=40)
    evaluator_version: str = Field(min_length=1, max_length=96)
    model_config_fingerprint: Digest | None = None
    actor_id: UUID
    run_id: UUID
    created_at: AwareDatetime

    @model_validator(mode="after")
    def current_inputs(self):
        if self.validity == "current" and (self.origin == "legacy" or self.input_fingerprint is None):
            raise ValueError("当前评估必须有可重建的输入基线")
        return self


class OriginEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root_event_id: UUID
    rule_id: UUID
    rule_version: int = Field(ge=1, strict=True)
    input_fingerprint: Digest
    origin_run_id: UUID
    parent_run_id: UUID | None = None
