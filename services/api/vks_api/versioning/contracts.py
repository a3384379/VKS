"""Public data used by the 5.0 REST and MCP version endpoints."""

from typing import Literal

from pydantic import BaseModel, Field

VersionDomain = Literal[
    "documents", "prototypes", "prototype_points", "graphs", "references", "relations", "evidence", "properties", "other"
]
ChangeKind = Literal["added", "modified", "removed"]


class VersionInfo(BaseModel):
    project_id: str | None = None
    commit_id: str | None = None
    release_id: str | None = None
    release_no: str | None = None
    name: str | None = None
    root_hash: str | None = None
    manifest_sha256: str | None = None
    workspace_generation: int | None = None
    active_document_package: bool | None = None
    storage_format: Literal["legacy_manifest", "state_root"] | None = None
    parent_id: str | None = None
    restore_source_id: str | None = None
    operation_id: str | None = None
    kind: str | None = None
    actor_id: str | None = None
    created_at: str | None = None
    item_kind: Literal["release", "commit"] | None = None
    retained: bool | None = None
    read_only: bool | None = None
    scope_fingerprint: str | None = None
    studio_url: str | None = None
    no_op: bool | None = None
    new_stored_bytes: int | None = None
    collection: str | None = None
    before_ref: str | None = None
    after_ref: str | None = None


class RestoreResult(VersionInfo):
    job_id: str | None = None
    job_state: Literal["queued"] | None = None


class VersionHistory(BaseModel):
    items: list[VersionInfo]
    next_cursor: str | None
    has_more: bool


class TrashedVersion(VersionInfo):
    deleted_at: str


class VersionTrash(BaseModel):
    items: list[TrashedVersion]
    next_cursor: str | None
    can_restore: bool


class StudioVersionInfo(VersionInfo):
    domain_counts: dict[VersionDomain, int] | None = None
    actor_name: str | None = None


class StudioHistoryPage(VersionHistory):
    items: list[StudioVersionInfo]


class HistoryStatistics(BaseModel):
    total: int
    domain_counts: dict[VersionDomain, int]
    workspace_counts: dict[VersionDomain, int]


class StudioVersionHistory(VersionHistory):
    items: list[StudioVersionInfo]
    total: int
    domain_counts: dict[VersionDomain, int]
    workspace_counts: dict[VersionDomain, int]


class VersionSearchHit(BaseModel):
    stable_id: str
    document_id: str
    revision_id: str
    document_revision_id: str | None = None
    document_title: str | None = None
    title: str
    kind: Literal["document", "section"]
    excerpt: str
    score: int
    match_kind: Literal["keyword", "semantic"] | None = None


class VersionSearch(BaseModel):
    scope: VersionInfo
    items: list[VersionSearchHit]
    retrieval_mode: Literal["keyword", "hybrid"] = "keyword"
    degraded_reason: str | None = None


class VersionIndexStatus(BaseModel):
    scope: VersionInfo
    state: Literal["disabled", "empty", "pending", "ready"]
    indexed_chunks: int
    total_chunks: int
    can_build: bool


class PrototypeFileInfo(BaseModel):
    path: str
    sha256: str
    size_bytes: int
    media_type: str
    role: Literal["page", "stylesheet", "script", "resource"]
    dependencies: list[str]
    has_external_links: bool


class PrototypeFiles(BaseModel):
    scope: VersionInfo
    package_id: str
    availability: Literal["available", "unavailable"]
    entry: str | None
    unresolved_assets: int = 0
    items: list[PrototypeFileInfo]


class VersionAnswer(BaseModel):
    scope: VersionInfo
    answer: str
    sources: list[VersionSearchHit]


class ObjectHistory(BaseModel):
    items: list[VersionInfo]
    next_before: int | None
    package_name: str | None = None
    next_cursor: str | None = None
    partial_coverage: bool | None = None


class VersionChange(BaseModel):
    collection: str
    stable_id: str
    title: str | None = None
    entity_type: str | None = None
    object_kind: str | None = None
    before_ref: str | None
    after_ref: str | None
    change_kind: ChangeKind


class VersionComparison(BaseModel):
    from_scope: VersionInfo | None = Field(alias="from")
    to_scope: VersionInfo = Field(alias="to")
    algorithm: Literal["state-tree-v1", "legacy-selection-v1"]
    items: list[VersionChange]
    total: int
    next_offset: int | None


class ComparisonSide(BaseModel):
    title: str
    target: str | None = None
    description: str | None = None
    applicability: str | None = None
    outcome: str | None = None
    exceptions: str | None = None
    source: str | None = None
    status: str | None = None
    basis: str | None = None
    excluded: bool | None = None
    count: int | None = None


class ComparisonDetails(BaseModel):
    label: str | None = None
    changed_fields: list[str] = Field(default_factory=list)
    before: ComparisonSide | None = None
    after: ComparisonSide | None = None


class ComparisonSection(BaseModel):
    document_id: str
    section_revision_id: str


class StudioVersionChange(VersionChange):
    details: ComparisonDetails | None = None
    before_section: ComparisonSection | None = None
    after_section: ComparisonSection | None = None
    domain: VersionDomain | None = None


class StudioVersionComparison(VersionComparison):
    items: list[StudioVersionChange]
    domain_counts: dict[VersionDomain, int] | None = None
    domain_breakdown: dict[VersionDomain, dict[ChangeKind, int]] | None = None
    unavailable_domains: list[VersionDomain] | None = None


class VersionComparisonTask(BaseModel):
    job_id: str
    state: str
    error: str | None = None


class RestorePlanOutput(BaseModel):
    plan_id: str
    source: str
    workspace_generation: int
    scope_kind: Literal["project", "document", "prototype", "document_package", "graph"]
    target_id: str | None
    expires_at: str
    fingerprint: str
    changes: dict[str, int]
    affected_references: dict[str, int] = Field(default_factory=dict)
    affected_members: dict[ChangeKind, int] | None = None
    estimated_new_content_bytes: int
    dependency_objects: int
    dependency_bytes: int
    no_op: bool


class DocumentSnippet(BaseModel):
    document_id: str
    document_revision_id: str
    section_revision_id: str | None = None
    markdown: str
    scope: VersionInfo
    offset: int
    next_offset: int | None
    total_chars: int
