"""REST inputs and public projections for bounded document change sets."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, model_validator

from .document_embed_contracts import EmbedPatch
from .document_reference_contracts import Digest, LogicalKey, ReferenceId, ReferencePatch, SectionIdentity
from .knowledge_properties import PropertyPatch
from .knowledge_workbench_contracts import EvidenceRef, OriginEvent, Scope

Mode = Literal["dependency_groups", "atomic"]
State = Literal["prepared", "applying", "applied", "partially_applied", "conflict", "cancelled", "failed"]


class ChangeSetWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    base_revision_id: UUID
    row_version: int = Field(ge=1, strict=True)
    expected_body_sha256: Digest
    markdown: str | None = Field(default=None, min_length=1, max_length=1_000_000)
    section_identity_map: list[SectionIdentity] = Field(default_factory=list, max_length=10000)
    property_patches: list[PropertyPatch] = Field(default_factory=list, max_length=100)
    reference_patches: list[ReferencePatch] = Field(default_factory=list, max_length=100)
    embed_patches: list[EmbedPatch] = Field(default_factory=list, max_length=100)
    evidence_pack_ids: list[UUID] = Field(default_factory=list, max_length=20)
    assessment_ids: list[UUID] = Field(default_factory=list, max_length=20)
    reason: str = Field(min_length=1, max_length=600)

    @model_validator(mode="after")
    def exact_acknowledgement(self):
        if any(patch.op == "acknowledge_content" for patch in self.reference_patches):
            raise ValueError("引用确认需要提交准确的最终目标和判断依据")
        return self


class FinalTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    section_key: LogicalKey | None = None
    content_sha256: Digest
    composite_content_fingerprint: Digest


class ChangeSetAcknowledgement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_document_id: UUID
    reference_id: ReferenceId
    op: Literal["acknowledge_content"]
    expected_source_declaration_sha256: Digest
    expected_target_before: EvidenceRef
    expected_target_after: FinalTarget
    assessment_id: UUID
    reason: str = Field(min_length=1, max_length=600)


class AcknowledgementIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_document_id: UUID
    reference_id: ReferenceId
    assessment_id: UUID
    reason: str = Field(min_length=1, max_length=600)


class ChangeSetBaseline(BaseModel):
    model_config = ConfigDict(extra="forbid")

    analysis_set_id: UUID
    source_scope: Scope | None = None
    expected_selection_version: int = Field(ge=1, strict=True)
    expected_property_schema_version: int | None = Field(
        default=None, ge=1, strict=True, exclude_if=lambda value: value is None,
    )
    mode: Mode = "dependency_groups"


class ChangeSetPrepare(ChangeSetBaseline):
    generation: Literal["provided"] = "provided"
    writes: list[ChangeSetWrite] = Field(min_length=1, max_length=20)
    reference_operations: list[ChangeSetAcknowledgement] = Field(default_factory=list, max_length=256)
    acknowledgement_intents: list[AcknowledgementIntent] = Field(default_factory=list, max_length=256)
    read_set: list[EvidenceRef] = Field(default_factory=list, max_length=256)
    invariant_groups: list[list[UUID]] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def valid_groups(self):
        documents = {write.document_id for write in self.writes}
        if len(documents) != len(self.writes):
            raise ValueError("同一文档不能出现多笔修改")
        acknowledgements = [*self.reference_operations, *self.acknowledgement_intents]
        operations = {(op.source_document_id, op.reference_id) for op in acknowledgements}
        if len(operations) > 256 or len(operations) != len(acknowledgements) or any(
            source not in documents for source, _ in operations
        ):
            raise ValueError("引用确认必须唯一且属于批次内的源文档")
        for group in self.invariant_groups:
            if not 2 <= len(group) <= 20 or len(set(group)) != len(group) or not set(group) <= documents:
                raise ValueError("显式依赖组必须包含两至二十份互不重复的批次文档")
        return self


class ChangeSetBatch(ChangeSetPrepare):
    mode: Literal["dependency_groups"] = "dependency_groups"
    generation: Literal["batch_job"]
    writes: list[ChangeSetWrite] = Field(min_length=1, max_length=200)
    invariant_groups: list[list[UUID]] = Field(default_factory=list, max_length=200)


class ChangeSetAI(ChangeSetBaseline):
    generation: Literal["existing_ai_job"]
    instruction: str = Field(min_length=1, max_length=4000)
    evidence_pack_ids: list[UUID] = Field(
        default_factory=list, max_length=20, description="省略或留空时按修改目标自动查找当前草稿中的原文与引用依据。",
    )
    document_ids: list[UUID] = Field(min_length=1, max_length=20)
    automatic_acknowledgement: Literal["disabled", "handled_exact_targets"] = "disabled"
    reference_operations: list[ChangeSetAcknowledgement] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def unique_documents(self):
        if len(set(self.document_ids)) != len(self.document_ids) or not self.instruction.strip():
            raise ValueError("生成范围需要明确目标和互不重复的文档")
        if self.reference_operations and self.automatic_acknowledgement != "handled_exact_targets":
            raise ValueError("提交引用确认候选时需要启用准确目标确认")
        ids = {op.reference_id for op in self.reference_operations}
        if len(ids) != len(self.reference_operations) or any(
            op.source_document_id not in self.document_ids or not op.expected_target_before.quote
            for op in self.reference_operations
        ):
            raise ValueError("确认候选需要批次范围内的唯一引用及逐字目标引文")
        return self


def generation_kind(value):
    if isinstance(value, dict):
        return value.get("generation", "provided")
    return getattr(value, "generation", None)


ChangeSetRequest = Annotated[
    Annotated[ChangeSetPrepare, Tag("provided")]
    | Annotated[ChangeSetBatch, Tag("batch_job")]
    | Annotated[ChangeSetAI, Tag("existing_ai_job")],
    Discriminator(generation_kind),
]


class ChangeSetAccepted(BaseModel):
    job_id: UUID
    kind: Literal["knowledge_change_prepare", "knowledge_change_batch_prepare"]
    state: Literal["queued"]
    change_set_id: None = None


class ChangeSetAcceptedEnvelope(BaseModel):
    data: ChangeSetAccepted
    meta: dict


class ChangeSetApply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_fingerprint: Digest
    expected_selection_version: int = Field(ge=1, strict=True)
    mode: Mode | None = None


class ChangeSetRevert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_fingerprint: Digest
    expected_selection_version: int = Field(ge=1, strict=True)


class ChangeSetGroup(BaseModel):
    group_id: str
    document_ids: list[UUID]
    dependency_kind: Literal["weak_component", "explicit_invariant"]
    final_content_fingerprint: Digest


class ChangeSetReceipt(BaseModel):
    group_id: str
    status: Literal["applied", "conflict", "failed", "cancelled", "no_op"]
    new_revision_ids: list[UUID]
    selection_version: int | None
    error_code: str | None
    conflict_document_id: UUID | None = None
    current_revision_id: UUID | None = None


class ChangeSetDiff(BaseModel):
    cited_sources: list[EvidenceRef] = Field(default_factory=list, max_length=20)
    document_id: UUID
    title: str
    before_markdown: str
    final_body_sha256: Digest
    content_paged: bool = False


class ChangeSetContent(BaseModel):
    document_id: UUID
    part: Literal["before", "after", "write"]
    content: str
    content_sha256: Digest
    offset: int
    total_chars: int
    next_offset: int | None


class ChangeSetResult(BaseModel):
    change_set_id: UUID
    state: State
    base_selection_version: int
    current_selection_version: int
    receipts: list[ChangeSetReceipt]
    acknowledged_references: list[str]
    reprepare_group_ids: list[str]


class ChangeSetPlan(ChangeSetResult):
    schema_version: Literal["vks.change-set/1"]
    plan_fingerprint: Digest
    scope: Scope
    read_set: list[EvidenceRef]
    writes: list[ChangeSetWrite]
    reference_operations: list[ChangeSetAcknowledgement]
    dependency_groups: list[ChangeSetGroup]
    mode: Mode
    origin_run_id: UUID | None = None
    origin_event: OriginEvent | None = None
    reverts_change_set_id: UUID | None = None
    diffs: list[ChangeSetDiff]
    write_offset: int
    write_total: int
    next_write_offset: int | None
    read_offset: int
    read_total: int
    next_read_offset: int | None
    reference_offset: int
    reference_total: int
    next_reference_offset: int | None


class ChangeSetPlanEnvelope(BaseModel):
    data: ChangeSetPlan
    meta: dict


class ChangeSetResultEnvelope(BaseModel):
    data: ChangeSetResult
    meta: dict


class ChangeSetContentEnvelope(BaseModel):
    data: ChangeSetContent
    meta: dict
