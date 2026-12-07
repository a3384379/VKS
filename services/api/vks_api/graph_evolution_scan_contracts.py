"""Project graph analysis inputs, evidence claims and durable result views."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from .business_graph_contracts import GraphDigest, GraphKey, GraphRecord, GraphText
from .graph_evolution_contracts import ImpactOutline, Passage, ScenarioMenuChoice, ScenarioOutline, ShortText

RunMode = Literal["changes", "module", "project"]
RunEngine = Literal["rules", "model"]
MAX_GRAPH_SCAN_KEYS = 128
ScheduleMode = Literal["off", "shadow", "review"]
DiscoveryState = Literal[
    "unassigned", "suggested", "ambiguous", "mapped", "ignored", "evidence_changed", "verification_needed", "conflict",
]
WorkState = Literal["queued", "analyzed", "reused", "limited", "failed", "outcome_unknown", "removed"]
ScanStopReason = Literal[
    "cancelled", "job_failed", "no_readable_chapters", "window_required", "batch_remaining",
    "model_outcome_unknown", "chapters_limited", "chapters_failed",
]


class GraphRunInput(GraphRecord):
    analysis_set_id: UUID
    target_release_id: UUID | None = None
    mode: RunMode = "changes"
    engine: RunEngine = "rules"
    graph_keys: list[GraphKey] = Field(default_factory=list, max_length=MAX_GRAPH_SCAN_KEYS)
    document_revision_ids: list[UUID] = Field(default_factory=list, max_length=100)
    chapters_per_job: int = Field(default=200, ge=1, le=1000)

    @model_validator(mode="after")
    def valid_scope(self):
        if self.mode == "module" and len(self.graph_keys) != 1:
            raise ValueError("Module analysis requires one graph")
        if len(set(self.graph_keys)) != len(self.graph_keys):
            raise ValueError("Graph keys must be unique")
        if len(set(self.document_revision_ids)) != len(self.document_revision_ids):
            raise ValueError("Document revisions must be unique")
        return self


class GraphRunSourceDocument(GraphRecord):
    document_revision_id: UUID
    document_label: str
    chapters: int = Field(ge=1)


class GraphRunScopePreview(GraphRecord):
    target_release_id: UUID | None
    fingerprint: GraphDigest
    documents: list[GraphRunSourceDocument]
    chapters: int = Field(ge=0)


class GraphAssertion(GraphRecord):
    level: Literal["requirement", "procedure", "implementation", "observation", "description"]
    subject: ShortText | None = None
    predicate: ShortText | None = None
    object: ShortText | None = None
    value: ShortText | None = None
    condition: ShortText | None = None
    actor: ShortText | None = None
    applicable_time: ShortText | None = None
    quote: GraphText
    start: int = Field(ge=0)


class GraphMatchTarget(GraphRecord):
    graph_key: GraphKey
    graph_version: GraphDigest
    graph_title: str
    scenario_key: GraphKey
    scenario_label: str
    step_key: GraphKey
    step_label: str


class GraphRunCoverage(GraphRecord):
    total: int
    analyzed: int
    reused: int
    queued: int
    limited: int
    failed: int
    outcome_unknown: int
    removed: int


class GraphRunView(GraphRunInput):
    id: UUID
    job_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    scope_fingerprint: GraphDigest
    visibility_fingerprint: GraphDigest
    state: Literal["queued", "extracting", "matching", "ready", "partial", "cancelled", "failed"]
    coverage: GraphRunCoverage
    cursor: UUID | None = None
    created_at: str
    completed_at: str | None = Field(default=None, exclude_if=lambda value: value is None)
    stop_reason: ScanStopReason | None = Field(default=None, exclude_if=lambda value: value is None)
    automatic: bool = Field(default=False, exclude_if=lambda value: not value)
    shared: bool = Field(default=False, exclude_if=lambda value: not value)
    execution_mode: Literal["background", "window"] = Field(default="background", exclude_if=lambda value: value == "background")
    review_allowed: bool = Field(default=True, exclude_if=lambda value: value)


class GraphScheduleInput(GraphRecord):
    mode: ScheduleMode
    engine: RunEngine = "rules"


class GraphScheduleView(GraphScheduleInput):
    can_manage: bool
    scheduling_paused: bool
    status: Literal["off", "pending", "queued", "caught_up", "access_changed", "needs_attention"]


class GraphDiscoveryConflictSource(GraphRecord):
    section_id: UUID
    fact_digest: GraphDigest
    release_id: UUID | None
    document_label: str
    section_label: str
    passage: Passage
    condition: ShortText | None = None
    applicable_time: ShortText | None = None


class GraphDiscovery(GraphRecord):
    id: GraphDigest
    fact_id: GraphDigest
    fact_digest: GraphDigest
    section_id: UUID
    document_label: str
    section_label: str
    release_id: UUID | None
    passage: Passage
    assertion: GraphAssertion
    state: DiscoveryState
    targets: list[GraphMatchTarget] = Field(default_factory=list)
    reason: str | None = None
    conflicting_sources: list[GraphDiscoveryConflictSource] = Field(default_factory=list, exclude_if=lambda items: not items)


class GraphDiscoverySource(GraphRecord):
    document_label: str
    section_label: str
    release_id: UUID | None = None
    commit_id: UUID | None = None
    passage: Passage
    text: str
    offset: int


class GraphDiscoveryQuery(GraphRecord):
    section_id: UUID
    fact_digest: GraphDigest
    action: Literal["map", "ignore", "reset"]
    reason: ShortText
    target: GraphMatchTarget | None = None

    @model_validator(mode="after")
    def valid_mapping(self):
        if (self.action == "map") != (self.target is not None):
            raise ValueError("Only map actions take an exact graph target")
        return self


class GraphDiscoveryPage(GraphRecord):
    items: list[GraphDiscovery]
    next_cursor: str | None = None


class GraphDiscoveryProof(GraphRecord):
    section_id: UUID
    fact_digest: GraphDigest
    target_release_id: UUID


class GraphDiscoveryProposal(GraphDiscoveryProof):
    kind: Literal["rule", "evidence", "effect", "branch"]
    label: ShortText | None = None
    condition: ShortText | None = None
    operation: Literal["read", "create", "update", "derive"] | None = None


class GraphDiscoveryScenarioProposal(GraphDiscoveryProof):
    graph_key: GraphKey
    menu: ScenarioMenuChoice
    scene: ScenarioOutline


class GraphDiscoveryImpactProposal(GraphDiscoveryProof):
    impact: ImpactOutline
