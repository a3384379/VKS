from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .document_reference_contracts import Direction, ReferenceEdit
from .knowledge_views import FilterExpression


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    bootstrap_token: str = Field(min_length=16, max_length=256)


class ProjectInput(Input):
    key: str = Field(pattern=r"^[a-z][a-z0-9._-]{0,95}$")
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=4000)


class ProjectPatch(Input):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=4000)
    status: Literal["active", "archived"] | None = None
    current_release_id: str | None = None


class UploadInput(Input):
    filename: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(ge=1, le=134217728)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    media_type: str = Field(min_length=3, max_length=128)


class ImportInput(Input):
    kind: Literal["bundle", "documents", "prototype"]
    artifact_ids: list[str] = Field(min_length=1, max_length=100)
    analysis_set_id: str | None = None
    prototype_mode: Literal["axure_html", "preview_bundle", "screenshot_hotspots"] | None = None


class DraftInput(ReferenceEdit):
    analysis_set_id: str
    base_revision_id: str
    markdown: str = Field(max_length=1000000)
    locked_section_ids: list[str] = Field(default_factory=list)


class TokenInput(Input):
    name: str = Field(min_length=1, max_length=160)
    scopes: list[str] = Field(default_factory=lambda: ["knowledge:read"])
    expires_in_days: int = Field(default=30, ge=1, le=365)


class SearchInput(Input):
    release_id: str | None = None
    analysis_set_id: str | None = None
    module_id: str | None = None
    include_descendants: bool = True
    service_key: str | None = Field(default=None, max_length=96)
    query: str = Field(min_length=1, max_length=2000)
    kinds: list[str] = Field(default_factory=list)
    limit: int = Field(default=10, ge=1, le=50)
    retrieval_mode: Literal["legacy", "keyword", "hybrid", "auto"] = "legacy"
    max_excerpt_chars: int | None = Field(default=None, ge=1, le=1200)
    max_total_chars: int | None = Field(default=None, ge=1, le=6000)
    include_references: bool = False
    max_related: int = Field(default=6, ge=0, le=6, strict=True)
    reference_depth: int | None = Field(default=None, ge=0, le=3, strict=True)
    reference_direction: Direction = "outgoing"
    view_id: str | None = Field(default=None, min_length=1, max_length=36)
    view_row_version: int | None = Field(default=None, ge=1, strict=True)
    dependency_scope: Literal["within_view", "within_release"] = "within_release"
    property_filter: FilterExpression | None = None


class QuestionInput(Input):
    use_model: bool = False
    release_id: str | None = None
    analysis_set_id: str | None = None
    question: str = Field(min_length=1, max_length=8000)
    action_id: str | None = None


class ExportInput(Input):
    release_id: str
    format: Literal["markdown_bundle", "pdf", "vksbundle", "readonly_html"] = "markdown_bundle"
    include_source: bool = False
    document_mode: Literal["project", "original"] = "project"
    expand_embeds: bool = False
    local_vectors: bool = False
    include_linked_graphs: bool = False


class AnalysisInput(Input):
    name: str = Field(min_length=1, max_length=160)
    sources: list[dict] = Field(default_factory=list, max_length=64)
    ruleset_version: str = "explicit-binding-v1"


class JobInput(Input):
    kind: Literal["index", "generate_documents", "suggest_links", "detect_drift"]
    analyzer_profile: str | None = None
    action_id: str | None = None
    instruction: str | None = Field(default=None, max_length=8000)
    from_release_id: str | None = None


class ProposalItem(Input):
    from_revision_id: str
    to_revision_id: str
    relation_type: str
    evidence_ids: list[str] = Field(min_length=1, max_length=20)
    reason: str = Field(min_length=1, max_length=2000)
    causal_basis: Literal["not_established", "temporal_association", "static_potential", "correlated_runtime"] = (
        "not_established"
    )


class ProposalInput(Input):
    analysis_set_id: str
    candidates: list[ProposalItem] = Field(min_length=1, max_length=100)


class MemberInput(Input):
    user_id: str
    role: Literal["viewer", "editor", "maintainer", "admin"]
    status: Literal["active", "disabled"]


class SnapshotView(Input):
    view_id: UUID
    row_version: int = Field(ge=1, strict=True)


class SnapshotInput(Input):
    analysis_set_id: str
    change_note: str = Field(default="保存知识版本", max_length=2000)
    saved_views: list[SnapshotView] | None = Field(default=None, max_length=50)
