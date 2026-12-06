"""Shared REST and online MCP contract for exact document references."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ResolutionStatus = Literal[
    "resolved", "missing_document", "missing_section", "ambiguous", "out_of_scope", "unavailable", "unsupported"
]
ContentStatus = Literal["unchanged", "changed", "unknown"]
IndexState = Literal["ready", "partial", "building", "error", "not_available"]
Direction = Literal["outgoing", "incoming", "both"]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ReferenceId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,96}$")]
LogicalKey = Annotated[str, Field(min_length=1, max_length=1000)]


class ReferenceBaseline(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "oneOf": [{"required": ["release_id"]}, {"required": ["analysis_set_id"]}],
        },
    )
    release_id: UUID | None = None
    analysis_set_id: UUID | None = None

    @model_validator(mode="after")
    def exact_scope(self):
        if (self.release_id is None) == (self.analysis_set_id is None):
            raise ValueError("请选择一个工作草稿或保存版本")
        return self


class ReferenceFilter(ReferenceBaseline):
    resolution_status: list[ResolutionStatus] | None = Field(default=None, min_length=1, max_length=7)
    content_status: list[ContentStatus] | None = Field(default=None, min_length=1, max_length=3)
    include_excluded: bool = False
    limit: int = Field(default=20, ge=1, le=50, strict=True)
    cursor: str | None = Field(default=None, min_length=1, max_length=2048)


class ReferenceQuery(ReferenceFilter):
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [{"required": ["release_id"]}, {"required": ["analysis_set_id"]}],
            "if": {"required": ["include_comparison"], "properties": {"include_comparison": {"const": True}}},
            "then": {
                "required": ["reference_id"],
                "properties": {
                    "reference_id": {"type": "string"},
                    "direction": {"enum": ["both", "outgoing"]},
                    "cursor": {"type": "null"},
                },
            },
        }
    )
    document_id: UUID
    revision_id: UUID
    section_revision_ids: list[UUID] | None = Field(
        default=None,
        min_length=1,
        max_length=32,
        json_schema_extra={"uniqueItems": True},
    )
    direction: Direction = "both"
    reference_id: ReferenceId | None = None
    include_comparison: bool = False

    @model_validator(mode="after")
    def comparison_identity(self):
        if self.include_comparison and (not self.reference_id or self.direction == "incoming" or self.cursor):
            raise ValueError("目标原文对比需要准确的正向引用 ID")
        return self

    @field_validator("section_revision_ids")
    @classmethod
    def unique_sections(cls, value):
        if value is not None and len(set(value)) != len(value):
            raise ValueError("章节修订不能重复")
        return value


class ReferenceCheck(ReferenceFilter):
    document_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=100)
    reference_id: ReferenceId | None = None


class NumberedStudioReferences(BaseModel):
    page: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def pagination_mode(self):
        if self.page is not None and self.cursor is not None:
            raise ValueError("页码和游标只能选择一种")
        return self


class StudioReferenceQuery(ReferenceQuery, NumberedStudioReferences):
    suggest_for_selection_version: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def suggestion_identity(self):
        if self.suggest_for_selection_version is not None and (
            not self.analysis_set_id or not self.reference_id or self.direction == "incoming"
            or self.cursor or self.page is not None or self.include_comparison
        ):
            raise ValueError("AI 匹配需要草稿中的准确正向引用")
        return self


class StudioReferenceCheck(ReferenceCheck, NumberedStudioReferences):
    pass


class ReferenceCompare(ReferenceBaseline):
    document_id: UUID
    revision_id: UUID
    reference_id: ReferenceId


class ReferenceRebuild(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analysis_set_id: UUID


class SectionIdentityPreview(ReferenceRebuild):
    document_id: UUID
    base_revision_id: UUID
    expected_selection_version: int = Field(ge=1, strict=True)
    markdown: str = Field(max_length=1_000_000)


class PreviousSectionIdentity(BaseModel):
    section_key: LogicalKey
    revision_id: UUID
    title: str


class ParsedSectionIdentity(BaseModel):
    ordinal: int
    content_sha256: Digest
    title: str


class SectionIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_heading_ordinal: int = Field(ge=0, le=10000, strict=True)
    section_key: LogicalKey
    expected_section_revision_id: UUID
    new_section_content_sha256: Digest


class ReferenceTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_revision_id: UUID
    section_revision_id: UUID | None = None


class ExpectedReferenceTarget(ReferenceTarget):
    content_sha256: Digest | None = None


class ReferencePatch(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "if": {"properties": {"op": {"const": "bind"}}},
            "then": {"required": ["target"]},
            "else": {"not": {"required": ["target"]}},
        },
    )
    op: Literal["bind", "unbind", "exclude", "restore", "acknowledge_content"]
    reference_id: ReferenceId
    expected_source_declaration_sha256: Digest
    target: ReferenceTarget | None = None
    expect_target: ExpectedReferenceTarget | None = None

    @model_validator(mode="after")
    def bind_target(self):
        if (self.target is not None) != (self.op == "bind"):
            raise ValueError("仅改选引用时需要提供准确目标")
        return self


class ReferenceEdit(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "dependentRequired": {
                "section_identity_map": ["expected_selection_version"],
                "reference_patches": ["expected_selection_version"],
            },
        },
    )
    expected_selection_version: int | None = Field(default=None, ge=1, strict=True)
    section_identity_map: list[SectionIdentity] = Field(default_factory=list, max_length=10000)
    reference_patches: list[ReferencePatch] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def checked_selection(self):
        if {"section_identity_map", "reference_patches"} & self.model_fields_set:
            if self.expected_selection_version is None:
                raise ValueError("保存章节身份或引用补丁时需要当前选择版本")
        return self


class ReferenceScope(BaseModel):
    project_id: UUID
    release_id: UUID | None = None
    analysis_set_id: UUID | None = None
    manifest_sha256: Digest | None = None
    selection_version: int | None = None


class SectionIdentityPreviewResult(BaseModel):
    scope: ReferenceScope
    old_sections: list[PreviousSectionIdentity]
    new_sections: list[ParsedSectionIdentity]


class ReferenceText(BaseModel):
    revision_id: UUID
    content: str
    content_sha256: Digest
    offset: int


class ReferenceComparison(BaseModel):
    scope: ReferenceScope
    reference_id: ReferenceId
    before: ReferenceText | None
    after: ReferenceText
    truncated: bool


class ReferenceItem(BaseModel):
    reference_id: ReferenceId
    direction: Direction
    kind: Literal["references"]
    source_document_revision_id: UUID
    source_document_id: UUID | None = None
    source_document_key: str | None = None
    source_document_stable_key: str | None = None
    source_document_title: str | None = None
    source_section_revision_id: UUID | None = None
    source_section_key: str | None = None
    source_section_stable_key: str | None = None
    source_content_sha256: Digest | None = None
    source_section_title: str | None = None
    source_section_path: list[str] | None = None
    source_locator: dict | None = None
    source_studio_url: str | None = None
    target_document_revision_id: UUID | None = None
    target_document_id: UUID | None = None
    target_document_key: str | None = None
    target_document_stable_key: str | None = None
    target_document_title: str | None = None
    target_section_revision_id: UUID | None = None
    target_section_key: str | None = None
    target_section_stable_key: str | None = None
    target_section_title: str | None = None
    target_section_path: list[str] | None = None
    target_locator: dict | None = None
    target_studio_url: str | None = None
    target_content_sha256: Digest | None = None
    basis_target_content_sha256: Digest | None = None
    resolution_status: ResolutionStatus
    content_status: ContentStatus
    excluded: bool
    target_kind: Literal["document", "section"]
    raw_href: str
    href: str | None = None
    role: Literal["content", "navigation"] | None = None
    presentation: Literal["embed", "link"] | None = None
    origin: Literal["markdown", "html", "explicit_binding"] | None = None
    binding_origin: Literal["inferred", "explicit"] | None = None
    occurrence_key: str | None = None
    source_declaration_sha256: Digest | None = None
    declaration_sha256: Digest | None = None
    source_range: dict | None = None
    occurrence: dict | None = None
    link_text: str | None = None
    excerpt: str | None = None
    candidates: list[dict] | None = None
    diagnostic: str | None = None


class ReferenceIndex(BaseModel):
    scope: ReferenceScope
    generation: Digest | None
    index_state: IndexState
    reason: str | None = None
    job_id: UUID | None = None


class ReferenceRepairItem(BaseModel):
    label: str
    source_title: str
    status: ResolutionStatus
    target_title: str | None = None


class ReferenceRepairSummary(BaseModel):
    repaired_count: int | None = Field(ge=0)
    remaining: dict[ResolutionStatus, int]
    checked_count: int | None = Field(default=None, ge=0)
    resolved_count: int | None = Field(default=None, ge=0)
    excluded_count: int | None = Field(default=None, ge=0)
    items: list[ReferenceRepairItem] | None = None


class ReferenceRebuildResult(ReferenceIndex):
    repair: ReferenceRepairSummary | None = None


class ReferencePagination(BaseModel):
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=50)
    total_count: int = Field(ge=0)
    total_pages: int = Field(ge=0)


class SuggestedReferenceTarget(ExpectedReferenceTarget):
    href: str
    label: str
    document_title: str
    section_title: str | None = None


class ReferenceSuggestion(BaseModel):
    target: SuggestedReferenceTarget | None
    reason: str


class ReferencePage(ReferenceIndex):
    items: list[ReferenceItem]
    next_cursor: str | None
    truncated: bool
    comparison: ReferenceComparison | None = None


class StudioReferencePage(ReferencePage):
    pagination: ReferencePagination | None = None
    suggestion: ReferenceSuggestion | None = None


class ReferenceSummary(BaseModel):
    checked_reference_count: int = Field(ge=0)
    unresolved_reference_count: int = Field(ge=0)
    changed_reference_count: int = Field(ge=0)
    excluded_reference_count: int = Field(ge=0)


class ReferenceCheckPage(ReferencePage):
    summary: ReferenceSummary | None


class StudioReferenceCheckPage(ReferenceCheckPage):
    pagination: ReferencePagination | None = None
