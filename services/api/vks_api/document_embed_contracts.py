"""Wire types for declarations, source selection and bounded embed reads."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .document_reference_contracts import Digest, LogicalKey, ReferenceBaseline, ReferenceId, ResolutionStatus
from .knowledge_workbench_contracts import EvidenceRef, Scope

EmbedMode = Literal["follow_scope", "pinned"]


class EmbedRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    basis: Literal["document_markdown_unicode_codepoints"] = "document_markdown_unicode_codepoints"
    start_offset: int = Field(ge=0, strict=True)
    end_offset: int = Field(gt=0, strict=True)

    @model_validator(mode="after")
    def exact_range(self):
        if self.end_offset <= self.start_offset:
            raise ValueError("嵌入的位置范围无效")
        return self


class EmbedTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_key: LogicalKey
    section_key: LogicalKey | None = None
    release_id: UUID | None = None
    document_revision_id: UUID | None = None
    section_revision_id: UUID | None = None


class EmbedRender(BaseModel):
    model_config = ConfigDict(extra="forbid")
    collapsed: bool = False
    show_source: bool = True


def _validate_target(mode, target):
    if mode == "pinned":
        if (
            target.release_id is None
            or target.document_revision_id is None
            or (target.section_key is None) != (target.section_revision_id is None)
        ):
            raise ValueError("固定嵌入需要来源保存版及准确修订")
    elif (
        target.release_id is not None
        or target.document_revision_id is not None
        or target.section_revision_id is not None
    ):
        raise ValueError("跟随嵌入只能声明当前范围内的逻辑目标")


class EmbedDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    embed_id: ReferenceId
    reference_id: ReferenceId
    mode: EmbedMode
    target: EmbedTarget
    render: EmbedRender = Field(default_factory=EmbedRender)

    @model_validator(mode="after")
    def check_target(self):
        _validate_target(self.mode, self.target)
        return self


class EmbedPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["set", "remove"]
    embed_id: ReferenceId
    reference_id: ReferenceId | None = None
    source_range: EmbedRange | None = None
    mode: EmbedMode | None = None
    target: EmbedTarget | None = None
    render: EmbedRender = Field(default_factory=EmbedRender)

    @model_validator(mode="after")
    def exact_declaration(self):
        if self.op == "set":
            if (self.reference_id is None) == (self.source_range is None) or self.mode is None or self.target is None:
                raise ValueError("请选择准确的引用位置及嵌入目标")
            _validate_target(self.mode, self.target)
        elif self.source_range is not None or self.mode is not None or self.target is not None:
            raise ValueError("移除时仅指定嵌入身份")
        return self


class EmbedRead(ReferenceBaseline):
    document_revision_id: UUID
    section_revision_id: UUID | None = None
    expected_selection_version: int | None = Field(default=None, ge=1, strict=True)
    declarations: list[EmbedDeclaration] | None = Field(default=None, max_length=50)
    include_content: bool = True

    @model_validator(mode="after")
    def checked_selection(self):
        if self.declarations is not None and (self.analysis_set_id is None or self.expected_selection_version is None):
            raise ValueError("预览声明需要当前草稿选择版本")
        return self


class ResolvedEmbed(BaseModel):
    embed_id: ReferenceId
    reference_id: ReferenceId
    mode: EmbedMode
    resolution_status: ResolutionStatus
    source: EvidenceRef
    target: EvidenceRef | None = None
    target_document_title: str | None = None
    target_section_title: str | None = None
    target_release_no: str | None = None
    target_line_offset: int | None = None
    target_markdown_offset: int | None = None
    source_range: EmbedRange | None = None
    raw_href: str | None = None
    render: EmbedRender
    render_state: Literal["ready", "cycle", "depth_limit", "budget_limit"] = "ready"
    content_status: Literal["unchanged", "changed", "unknown"] = "unknown"
    markdown: str | None = None
    dependencies: list["ResolvedEmbed"] = Field(default_factory=list)
    dependency_fingerprint: Digest | None = None
    composite_content_fingerprint: Digest | None = None
    truncated: bool = False


class EmbedProjection(BaseModel):
    scope: Scope
    state: Literal["ready", "not_available"]
    items: list[ResolvedEmbed]
    composite_content_fingerprint: Digest | None = None
    truncated: bool = False
