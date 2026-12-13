"""Reviewable changes to a V1 graph and their exact, immutable sources."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator

from .business_graph_contracts import GraphDigest, GraphEvidenceInput, GraphKey, GraphLabel, GraphRecord, GraphText

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
ChangeKind = Literal["rule", "evidence", "effect", "branch"]


class Passage(GraphRecord):
    document_revision_id: UUID
    section_revision_id: UUID
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    quote: GraphText

    @model_validator(mode="after")
    def valid_range(self):
        if self.end - self.start != len(self.quote) or not self.quote.strip():
            raise ValueError("Evidence range must match the quoted text")
        return self


class GraphChange(GraphRecord):
    kind: ChangeKind
    step_key: GraphKey
    scenario_key: GraphKey
    source: Passage
    condition: ShortText | None = None
    label: ShortText | None = None
    operation: Literal["read", "create", "update", "derive", "delete"] | None = None
    knowledge_kind: Literal["purpose", "precondition", "rule", "input", "output", "exception", "permission", "idempotency"] | None = Field(default=None, exclude_if=lambda value: value is None)
    timing: ShortText | None = Field(default=None, exclude_if=lambda value: value is None)
    field: GraphLabel | None = Field(default=None, exclude_if=lambda value: value is None)
    before: ShortText | None = Field(default=None, exclude_if=lambda value: value is None)
    after: ShortText | None = Field(default=None, exclude_if=lambda value: value is None)
    requires_rule: bool = False
    terminates: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def valid_change(self):
        if self.knowledge_kind and self.kind != "rule":
            raise ValueError("Structured step knowledge requires a rule change")
        exact = (self.timing, self.field, self.before, self.after)
        if any(exact) and (self.kind != "effect" or any(value and value not in self.source.quote for value in exact)):
            raise ValueError("Structured data effects require exact quoted field values")
        if self.kind == "effect" and not (self.label and self.operation):
            raise ValueError("A data effect needs an object and operation")
        if self.kind == "branch" and not (self.condition and self.label):
            raise ValueError("A branch needs a condition and outcome")
        if self.kind != "effect" and self.operation is not None:
            raise ValueError("Only a data effect has an operation")
        if self.kind in ("rule", "evidence") and self.label is not None:
            raise ValueError("A rule or citation uses the quoted text")
        if self.terminates and self.kind != "branch":
            raise ValueError("Only a branch may create an additional terminal step")
        if self.requires_rule and self.kind not in ("effect", "branch"):
            raise ValueError("Only an effect or branch can require a rule")
        return self


class ScenarioMenuChoice(GraphRecord):
    package_key: UUID
    page_ref: GraphDigest


class EvolutionMenuChoice(ScenarioMenuChoice):
    graph_key: GraphKey
    label: GraphLabel
    package_label: str
    has_graph: bool


class EvolutionMenuPage(GraphRecord):
    items: list[EvolutionMenuChoice]


class DraftScenarioStep(GraphRecord):
    label: GraphLabel
    source: Passage | None = None
    entry_condition: ShortText | None = None
    branch_from: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    resume_at: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)


class ScenarioOutline(GraphRecord):
    label: GraphLabel
    applicability: GraphText
    steps: list[DraftScenarioStep] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def has_no_entry_transition(self):
        main = 0
        for step in self.steps:
            if step.branch_from is None:
                if step.resume_at is not None:
                    raise ValueError("Only a branch can rejoin the main path")
                main += 1
            elif step.branch_from >= main or not step.entry_condition or (
                step.resume_at is not None and not step.branch_from < step.resume_at < main
            ):
                raise ValueError("Invalid scenario branch")
        if self.steps[0].entry_condition:
            raise ValueError("The first step has no incoming transition")
        return self


class GraphScenarioChange(GraphRecord):
    kind: Literal["scenario"]
    source: Passage
    scene: ScenarioOutline
    menu: ScenarioMenuChoice | None = None


class ImpactOutline(GraphRecord):
    kind: Literal["handoff", "report_metric"]
    label: GraphLabel
    target_graph_key: GraphKey
    target_scenario_key: GraphKey | None = None
    source_effect_keys: list[GraphKey] = Field(default_factory=list, max_length=8)
    condition: ShortText | None = None
    timing: ShortText | None = None


class GraphImpactChange(GraphRecord):
    kind: Literal["impact"]
    step_key: GraphKey
    scenario_key: GraphKey
    source: Passage
    impact: ImpactOutline


class SupportingPassage(GraphRecord):
    passage: Passage
    content_sha256: GraphDigest


class GraphEvidenceRepairChange(GraphRecord):
    kind: Literal["evidence_repair"]
    evidence_key: GraphKey
    action: Literal["replace", "withdraw"]
    reason: ShortText
    source: Passage | None = None
    independent_evidence_keys: list[GraphKey] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_repair(self):
        if (self.source is not None) != (self.action == "replace"):
            raise ValueError("Only proof replacement requires a new exact passage")
        if self.evidence_key in self.independent_evidence_keys or len(set(self.independent_evidence_keys)) != len(
            self.independent_evidence_keys
        ) or (self.action == "replace" and self.independent_evidence_keys):
            raise ValueError("Independent evidence must be distinct from the withdrawn citation")
        return self


EvolutionChange = Annotated[
    GraphChange | GraphScenarioChange | GraphImpactChange | GraphEvidenceRepairChange, Field(discriminator="kind"),
]


class EvidenceAffectedField(GraphRecord):
    kind: Literal["graph", "scenario", "step", "transition", "data_object", "effect", "impact", "gap"]
    key: GraphKey
    label: GraphText
    remaining_evidence_keys: list[GraphKey]


class EvidenceReview(GraphRecord):
    key: GraphKey
    origin_release_id: UUID
    state: Literal["moved", "changed", "ambiguous", "removed"]
    document_label: str
    section_label: str
    quote: GraphText
    previous_passage: Passage | None = None
    aligned_passage: Passage | None = None
    affected: list[EvidenceAffectedField]


class EvidenceReviewPage(GraphRecord):
    origin_release_id: UUID
    target_release_id: UUID
    items: list[EvidenceReview]
    available_evidence: dict[GraphKey, GraphText]


class EvidenceTransfer(GraphRecord):
    origin_release_id: UUID
    original: GraphEvidenceInput
    current: GraphEvidenceInput | None
    previous_passage: Passage | None = None
    current_passage: Passage | None = None


class PublishedRule(GraphRecord):
    evidence_key: GraphKey
    step_key: GraphKey
    statement: GraphText
    inserted: bool


class GraphAnalysisScope(GraphRecord):
    analysis_set_id: UUID
    target_release_id: UUID


class GraphEvolutionPreviewInput(GraphAnalysisScope):
    graph_key: GraphKey
    changes: list[EvolutionChange] = Field(min_length=1, max_length=20)


class GraphRevertInput(GraphRecord):
    graph_key: GraphKey
    source_commit_id: UUID | None = None
    source_release_id: UUID | None = None
    target_release_id: UUID | None = None
    mode: Literal["restore", "undo"] = "restore"
    reason: ShortText

    @model_validator(mode="after")
    def one_source(self):
        if bool(self.source_commit_id) == bool(self.source_release_id):
            raise ValueError("Choose one exact commit or saved release")
        return self


class GraphRevertChange(GraphRevertInput):
    kind: Literal["revert"]
    source_revision_id: UUID


ProposalChange = Annotated[
    GraphChange | GraphScenarioChange | GraphImpactChange | GraphEvidenceRepairChange | GraphRevertChange,
    Field(discriminator="kind"),
]


class RevertCitation(GraphRecord):
    release_id: UUID
    document_label: str
    section_label: str
    section_revision_id: UUID
    passage: Passage | None = None


class RevertField(GraphRecord):
    kind: Literal["graph", "module", "scenario", "step", "transition", "data_object", "effect", "impact", "gap", "evidence"]
    key: GraphKey
    label: GraphText
    field: str
    before: str
    after: str
    state: Literal["change", "already_present", "conflict"]
    before_citation: RevertCitation | None = Field(default=None, exclude_if=lambda value: value is None)
    after_citation: RevertCitation | None = Field(default=None, exclude_if=lambda value: value is None)


class FactRevisionRef(GraphRecord):
    id: GraphDigest
    digest: GraphDigest
    section_id: UUID


class FactElement(GraphRecord):
    fact: FactRevisionRef
    element_kind: Literal["step", "effect", "data_object", "transition", "scenario", "impact"]
    element_key: GraphKey
    field_path: str
    evidence_key: GraphKey | None = Field(default=None, exclude_if=lambda value: value is None)


class GraphChangeGroup(GraphRecord):
    id: GraphDigest
    change: ProposalChange
    step_label: GraphLabel
    document_label: str
    section_label: str
    content_sha256: GraphDigest
    before: GraphText
    before_fingerprint: GraphDigest
    after: GraphText
    depends_on: list[GraphDigest] = Field(default_factory=list)
    blocked_reason: str | None = None
    conflict_with: list[GraphDigest] = Field(default_factory=list)
    already_present: bool = False
    fact: FactRevisionRef | None = Field(default=None, exclude_if=lambda value: value is None)
    supplementary_sources: list[SupportingPassage] = Field(default_factory=list, exclude_if=lambda value: not value)
    published_scenario_key: GraphKey | None = Field(default=None, exclude_if=lambda value: value is None)
    downstream_label: GraphLabel | None = Field(default=None, exclude_if=lambda value: value is None)
    evidence_review: EvidenceReview | None = Field(default=None, exclude_if=lambda value: value is None)
    withdrawn_fields: list[EvidenceAffectedField] = Field(default_factory=list, exclude_if=lambda value: not value)
    revert_fields: list[RevertField] = Field(default_factory=list, exclude_if=lambda value: not value)


class GraphEvolutionPreview(GraphAnalysisScope):
    id: UUID
    graph_key: GraphKey
    base_graph_version: GraphDigest
    scope_fingerprint: GraphDigest
    workspace_generation: int | None
    can_apply: bool
    groups: list[GraphChangeGroup]
    applied_group_ids: list[GraphDigest] = Field(default_factory=list)
    origin_run_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)


class ConflictResolution(GraphRecord):
    group_id: GraphDigest
    reason: ShortText


class GraphRebaseInput(GraphRecord):
    group_ids: list[GraphDigest] = Field(default_factory=list, max_length=20)
    conflict_resolutions: list[ConflictResolution] = Field(default_factory=list, max_length=20)


class GraphRebaseMapping(GraphRecord):
    old_group_id: GraphDigest
    new_group_id: GraphDigest | None = None
    state: Literal["unchanged", "changed", "already_present", "blocked", "previously_applied"]


class GraphRebaseResult(GraphRecord):
    proposal: GraphEvolutionPreview
    mapping: list[GraphRebaseMapping]
    selected_group_ids: list[GraphDigest]
    conflict_resolutions: list[ConflictResolution]


class GraphEvolutionApply(GraphRecord):
    base_graph_version: GraphDigest
    scope_fingerprint: GraphDigest
    workspace_generation: int
    group_ids: list[GraphDigest] = Field(min_length=1, max_length=20)
    conflict_resolutions: list[ConflictResolution] = Field(default_factory=list, max_length=20)


class GraphEvolutionReceipt(GraphRecord):
    receipt_id: UUID
    revision_id: UUID
    commit_id: UUID | None
    applied_group_ids: list[GraphDigest]
    remaining_group_ids: list[GraphDigest]
    changed: bool


class GraphEvolutionSnapshot(GraphRecord):
    receipt_id: UUID
    base_graph_version: GraphDigest
    groups: list[GraphChangeGroup]
    conflict_resolutions: list[ConflictResolution] = Field(default_factory=list)
    alternative_groups: list[GraphChangeGroup] = Field(default_factory=list)
    fact_targets: list[FactElement] = Field(default_factory=list)
    evidence_transfers: list[EvidenceTransfer] = Field(default_factory=list, exclude_if=lambda value: not value)
    published_rules: list[PublishedRule] = Field(default_factory=list, exclude_if=lambda value: not value)


class EvolutionRelease(GraphRecord):
    id: UUID
    release_no: str


class EvolutionWorkspace(GraphRecord):
    releases: list[EvolutionRelease]
    can_apply: bool


class EvolutionSource(GraphRecord):
    document_revision_id: UUID
    section_revision_id: UUID
    document_label: str
    section_label: str
    state: Literal["new", "changed", "unchanged"]


class EvolutionSourcePage(GraphRecord):
    items: list[EvolutionSource]
    next_cursor: str | None = None


class EvolutionSourceText(EvolutionSource):
    text: str
    offset: int
    next_offset: int | None = None
    content_sha256: GraphDigest
