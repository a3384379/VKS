"""Typed, bounded input and output for the server-managed business graph pilot."""

from collections import Counter, defaultdict, deque
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

GraphKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,95}$")]
GraphDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
GraphLabel = Annotated[str, Field(min_length=1, max_length=200)]
GraphText = Annotated[str, Field(min_length=1, max_length=2000)]
RequiredEvidence = Annotated[list[GraphKey], Field(min_length=1)]
ModuleKind = Literal["menu", "service", "external"]
TransitionKind = Literal["next", "conditional", "async", "check", "retry"]
GraphSupplementStatus = Literal["待验证", "待补资料", "已核实"]
GraphGapStatus = Literal["未补资料", "待验证", "待补资料", "已核实"]
MAX_SCENE_STEPS = 40
MAX_GRAPH_SCENARIOS = 12
MAX_GRAPH_MODULES = 60
MAX_GRAPH_STEPS = 120
MAX_GRAPH_TRANSITIONS = 240
MAX_GRAPH_DATA_OBJECTS = 100
MAX_GRAPH_EFFECTS = 240


class GraphRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GraphPrototypeRef(GraphRecord):
    label: GraphLabel
    package_key: UUID
    page_ref: GraphDigest | None = None
    binding_id: UUID | None = None

    @model_validator(mode="after")
    def exact_target(self):
        if (self.page_ref is None) == (self.binding_id is None):
            raise ValueError("A prototype reference requires one page or binding")
        return self


class GraphMenu(GraphRecord):
    label: GraphLabel
    package_key: UUID
    page_ref: GraphDigest


class GraphMenuInput(GraphMenu):
    kind: Literal["menu"]


class GraphModule(GraphRecord):
    key: GraphKey
    label: GraphLabel
    kind: ModuleKind
    prototype_refs: list[GraphPrototypeRef] = Field(default_factory=list, max_length=8)


class GraphKnowledgeEntry(GraphRecord):
    kind: Literal["purpose", "precondition", "rule", "input", "output", "exception", "permission", "idempotency"]
    text: GraphText
    condition: GraphText | None = None
    evidence_key: GraphKey


class GraphStep(GraphRecord):
    key: GraphKey
    module_key: GraphKey
    label: GraphLabel
    action: GraphText
    evidence_keys: RequiredEvidence
    knowledge: list[GraphKnowledgeEntry] = Field(default_factory=list, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def knowledge_evidence(self):
        if any(entry.evidence_key not in self.evidence_keys for entry in self.knowledge):
            raise ValueError("Step knowledge must reference its own evidence")
        return self


class GraphTransition(GraphRecord):
    key: GraphKey
    from_step: GraphKey
    to_step: GraphKey
    kind: TransitionKind
    condition: GraphText
    outcome: GraphText
    evidence_keys: RequiredEvidence


class GraphDataObject(GraphRecord):
    key: GraphKey
    label: GraphLabel
    correlation_keys: list[GraphLabel] = Field(default_factory=list, max_length=12)


class GraphDataObjectInput(GraphDataObject):
    evidence_keys: list[GraphKey] = Field(default_factory=list)

    @model_validator(mode="after")
    def correlate_with_evidence(self):
        if self.correlation_keys and not self.evidence_keys:
            raise ValueError("Graph data correlation keys require evidence")
        return self


class GraphEffect(GraphRecord):
    key: GraphKey
    step_key: GraphKey
    object_key: GraphKey
    operation: Literal["read", "create", "update", "derive", "delete"]
    timing: GraphText
    condition: GraphText
    before: GraphText
    after: GraphText
    field: GraphLabel | None = Field(default=None, exclude_if=lambda value: value is None)
    evidence_keys: RequiredEvidence


class DisplayEffect(GraphEffect):
    display_label: GraphLabel | None = Field(default=None, exclude_if=lambda value: value is None)
    display_note: GraphText | None = Field(default=None, exclude_if=lambda value: value is None)


class GraphImpact(GraphRecord):
    key: GraphKey
    scenario_key: GraphKey
    source_step_key: GraphKey
    source_effect_keys: list[GraphKey] = Field(default_factory=list, max_length=8)
    target_graph_key: GraphKey
    target_scenario_key: GraphKey
    target_label: GraphLabel
    kind: Literal["handoff", "report_metric"]
    label: GraphLabel
    condition: GraphText
    basis: GraphText
    timing: GraphText
    status: Literal["documented", "needs_confirmation"]
    evidence_keys: RequiredEvidence


class DisplayImpact(GraphImpact):
    display_note: GraphText | None = Field(default=None, exclude_if=lambda value: value is None)


class GraphEvidence(GraphRecord):
    key: GraphKey
    label: GraphText
    document_label: GraphText
    claim: GraphText
    document_revision_id: UUID
    section_revision_id: UUID


class GraphVerificationEvidence(GraphEvidence):
    # key identifies a source. One source can supply multiple distinct excerpts.
    citation_id: GraphDigest


class GraphEvidenceInput(GraphRecord):
    key: GraphKey
    claim: GraphText
    document_revision_id: UUID
    section_revision_id: UUID
    content_sha256: GraphDigest


class GraphGap(GraphRecord):
    progress_note: GraphText | None = Field(default=None, exclude_if=lambda v: v is None)
    target_key: GraphKey
    question: GraphText
    missing_evidence: GraphText


class GraphGapInput(GraphGap):
    evidence_keys: RequiredEvidence


class GraphGapState(GraphGap):
    key: GraphDigest
    status: GraphGapStatus = "未补资料"


class GraphScenarioSummary(GraphRecord):
    key: GraphKey
    label: GraphLabel


class GraphScenarioPath(GraphScenarioSummary):
    applicability: GraphText
    start_step: GraphKey
    terminal_steps: list[GraphKey] = Field(max_length=MAX_SCENE_STEPS)
    main_path: list[GraphKey] = Field(min_length=1, max_length=MAX_SCENE_STEPS)


class GraphScenarioInput(GraphScenarioPath):
    step_keys: list[GraphKey] = Field(min_length=1, max_length=MAX_SCENE_STEPS)
    transition_keys: list[GraphKey] = Field(max_length=100)
    evidence_keys: RequiredEvidence


class GraphScenarioResult(GraphScenarioPath):
    modules: list[GraphModule]
    steps: list[GraphStep]
    transitions: list[GraphTransition]
    data_objects: list[GraphDataObject]
    effects: list[DisplayEffect]
    evidence: list[GraphEvidence]
    gaps: list[GraphGapState]
    impacts: list[DisplayImpact] = Field(default_factory=list)


class GraphEntryResult(GraphRecord):
    eligible: bool
    graph_key: GraphKey | None = None
    release_id: UUID | None = None
    analysis_set_id: UUID | None = None
    menu: GraphMenu | None = None


class GraphPagePosition(GraphRecord):
    release_id: UUID
    package_id: UUID
    sha256: GraphDigest
    format: str
    route: str
    frame_path: list[str]


class GraphNodeResult(GraphRecord):
    evidence_count: int | None = None
    document_ids: dict[UUID, UUID] | None = None
    pages: dict[GraphDigest, GraphPagePosition] | None = None
    effects: list[DisplayEffect]
    data_objects: list[GraphDataObject]
    has_details: bool
    step: GraphStep
    module: GraphModule
    evidence: list[GraphEvidence]


class GraphSummary(GraphRecord):
    initial_scene: GraphScenarioResult | None = None
    initial_node: GraphNodeResult | None = None
    initial_gaps: list[GraphGapState] | None = None
    graph_key: GraphKey
    title: GraphLabel
    menu: GraphMenu
    release_id: UUID | None = None
    release_no: GraphLabel | None = None
    analysis_set_id: UUID | None = None
    source_release_id: UUID | None = None
    default_scenario_key: GraphKey | None = None
    scenarios: list[GraphScenarioSummary]


class GraphVersionSummary(GraphRecord):
    release_id: UUID
    release_no: GraphLabel


class GraphVersions(GraphRecord):
    versions: list[GraphVersionSummary]


class GraphGapLocation(GraphRecord):
    scenario_key: GraphKey
    scenario_label: GraphLabel
    step_key: GraphKey | None = None
    edge_key: GraphKey | None = None
    effect_key: GraphKey | None = None
    impact_key: GraphKey | None = None


class GraphAssessmentState(GraphRecord):
    stale_reasons: list[Literal["question_changed", "assessment_input_changed", "review_inputs_expanded", "history_only", "evidence_changed", "model_changed", "model_unavailable"]] = Field(
        default_factory=list, exclude_if=lambda value: not value,
    )
    assessment_id: UUID | None = None
    origin: Literal["service_model", "external_agent", "manual", "legacy"]
    answerability: Literal["answerable", "insufficient", "conflicting", "unknown"]
    validity: Literal["current", "stale", "unavailable", "unknown"]


class ConflictSource(GraphRecord):
    text: str
    condition: str
    actor: str
    operation: str
    evidence_key: GraphKey | None = None
    target_path: str | None = None
    document_revision_id: UUID | None = None
    section_revision_id: UUID | None = None


class GraphConflict(GraphRecord):
    cited: ConflictSource
    opposing: ConflictSource


class ReviewEvent(GraphRecord):
    answerability: Literal["answerable", "insufficient", "conflicting", "unknown"]
    change: Literal["reassessed", "scope_changed", "proof_changed"]
    recorded_at: str
    first_issue: str | None = None


class GraphReviewReceipt(GraphRecord):
    first_issue: str | None = Field(default=None, exclude_if=lambda v: v is None)
    operation_id: UUID | None
    outcome: Literal["written", "rejected", "not_sent", "unconfirmed", "failed"]
    model_calls: int = Field(ge=0)
    focused_references: int | None = Field(default=None, exclude_if=lambda v: v is None)
    chapter_count: int | None = Field(default=None, exclude_if=lambda v: v is None)
    citation_issue: str | None = Field(default=None, exclude_if=lambda v: v is None)
    auto_evolution_triggered: Literal[False] = False


class GraphGapReview(GraphGapState):
    """Status and review evidence shared by comparison and the full overview."""
    review_conflict: GraphConflict | None = Field(default=None, exclude_if=lambda v: v is None)
    review_history: list[ReviewEvent] = Field(default_factory=list, exclude_if=lambda v: not v)
    first_issue: str | None = Field(default=None, exclude_if=lambda v: v is None)
    review_receipt: GraphReviewReceipt | None = Field(default=None, exclude_if=lambda v: v is None)
    review_notice: str | None = Field(default=None, exclude_if=lambda v: v is None)
    review_detail: str | None = Field(default=None, exclude_if=lambda v: v is None)
    verification_evidence: list[GraphVerificationEvidence] = Field(default_factory=list, exclude_if=lambda value: not value)
    gap_id: GraphDigest | None = Field(default=None, exclude_if=lambda v: v is None)
    review_reason: Literal["scope_changed", "proof_changed", "missing_answer", "conflicting_proofs", "undetermined"] | None = Field(default=None, exclude_if=lambda v: v is None)
    auto_updated: bool | None = Field(default=None, exclude_if=lambda value: value is None)


ExcerptStatus = Literal["current", "migrated", "quote_missing", "quote_ambiguous", "context_changed",
                    "scope_changed", "chapter_changed", "unavailable", "revalidation_required"]


class ReceiptEvidenceCheck(GraphRecord):
    index: int = Field(ge=1)
    status: ExcerptStatus
    input_role: Literal["selected", "context", "ambiguous"] = "ambiguous"
    excerpt_status: ExcerptStatus | None = None
    selected_quote_checks: list[ExcerptStatus] = Field(default_factory=list)
    chapter_equivalent: bool | None = None
    blocking_reasons: list[ExcerptStatus] = Field(default_factory=list)
    original_document_revision_id: UUID
    original_section_revision_id: UUID | None = None
    current_document_revision_id: UUID | None = None
    current_section_revision_id: UUID | None = None
    candidate_start: int | None = None
    candidate_end: int | None = None


class ReceiptComparison(GraphRecord):
    assessment_id: UUID
    graph_release_id: UUID
    original_question: GraphText
    original_missing_evidence: GraphText
    question_changed: bool
    missing_evidence_changed: bool
    original_fingerprint_matches: bool
    original_context_count: int | None = None
    parent_context_count: int | None = None
    current_context_count: int | None = None
    context_changed: bool | None = None
    parent_inputs_extended: bool | None = None
    original_support_count: int
    current_support_count: int
    evidence: list[ReceiptEvidenceCheck]


class ChapterCoverage(GraphRecord):
    full: int = 0
    partial: int = 0
    absent: int = 0
    unproven: int = 0


class RecoveryDiagnosis(GraphRecord):
    primary_blocker: str | None
    independent_blockers: list[str]
    original_inputs: int
    current_inputs: int
    original_quotes: int
    located_quotes: int | None
    missing_scope_requirements: list[str]


class VerdictComparison(GraphRecord):
    assessment_id: UUID
    graph_release_id: UUID
    order: Literal["before", "later_receipt", "order_unproven"]
    answerability: Literal["answerable", "insufficient", "conflicting", "unknown"]
    validity: Literal["current", "stale", "unknown", "unavailable"]
    comparable: bool
    reasons: list[str]
    receipt_inputs: int
    required_inputs: int
    covered_inputs: int
    quote_count: int
    missing_quotes: list[int]
    chapter_coverage: ChapterCoverage
    quote_checks: list[Literal["located", "absent_chapter", "missing_span", "unproven"]]
    input_group: int = 0


class GapSourceCheck(GraphRecord):
    snapshot_misses: list[GraphKey]
    pending_question_keys: list[GraphKey]
    workspace_context_only_keys: list[GraphKey]
    workspace_unresolved_keys: list[GraphKey]
    pending_other_count: int = Field(ge=0)
    new_keys: list[GraphKey]


class GraphGapOverviewItem(GraphGapReview):
    source_preflight: GapSourceCheck | None = Field(default=None, exclude_if=lambda v: v is None)
    review_hold: Literal["inflight", "uncertain_send", "unknown_scope"] | None = Field(default=None, exclude_if=lambda v: v is None)
    recovery_diagnosis: RecoveryDiagnosis | None = Field(default=None, exclude_if=lambda v: v is None)
    verdict_comparisons: list[VerdictComparison] = Field(default_factory=list, exclude_if=lambda v: not v)
    recovery_checks: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    recovery_reason: Literal["later_receipt", "order_unproven"] | None = Field(default=None, exclude_if=lambda v: v is None)
    review_operation_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    receipt_comparison: ReceiptComparison | None = Field(default=None, exclude_if=lambda value: value is None)
    target_kind: Literal["graph", "scenario", "module", "step", "transition", "data_object", "effect", "impact"]
    target_label: GraphText
    locations: list[GraphGapLocation]
    evidence: list[GraphEvidence]
    assessment_state: GraphAssessmentState | None = Field(default=None, exclude_if=lambda value: value is None)


class GraphMenuGroup(GraphRecord):
    key: GraphKey
    label: GraphLabel
    order: int = Field(ge=0)


class GraphWorkspaceCheck(GraphRecord):
    analysis_set_id: UUID
    graph_key: GraphKey
    open_gap_count: int
    closed_gap_count: int
    note: str = "该图谱已写入工作区。用 analysis_set_id 和 graph_key 复查，不传 release_id。原快照保留写入前的图谱。"


class GraphGapOverviewModule(GraphRecord):
    workspace_check: GraphWorkspaceCheck | None = Field(default=None, exclude_if=lambda value: value is None)
    graph_key: GraphKey
    module_label: GraphLabel
    menu: GraphMenu
    has_graph: bool
    release_id: UUID | None = None
    release_no: GraphLabel | None = None
    source_release_id: UUID | None = None
    source_release_no: GraphLabel | None = None
    checklist_release_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    checklist_release_no: GraphLabel | None = Field(default=None, exclude_if=lambda v: v is None)
    scenarios: list[GraphScenarioSummary]
    gaps: list[GraphGapOverviewItem]
    open_gap_count: int | None = Field(default=None, ge=0)
    menu_group: GraphMenuGroup | None = None
    menu_order: int | None = Field(default=None, ge=0)
    dependency_status: Literal["current", "changed", "unknown"] | None = None


class GraphDirectory(GraphRecord):
    versioned: bool | None = None
    can_analyze: bool | None = None
    analysis_set_id: UUID | None = None
    release_id: UUID | None = None
    release_no: GraphLabel | None = None
    module_count: int
    available_count: int
    modules: list[GraphGapOverviewModule]


class GraphGapOverview(GraphRecord):
    operation_status: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    versioned: bool | None = None
    can_analyze: bool | None = None
    can_replay: bool | None = None
    analysis_set_id: UUID | None = None
    release_id: UUID | None = None
    release_no: GraphLabel | None = None
    module_count: int
    available_count: int
    gap_count: int
    closed_gap_count: int
    modules: list[GraphGapOverviewModule]


class GraphGapChange(GraphRecord):
    graph_key: GraphKey
    label: GraphLabel
    before: GraphGapReview
    gap: GraphGapReview


class GraphGapComparison(GraphRecord):
    analysis_set_id: UUID
    release_id: UUID
    matched: int
    unmatched: int
    changed: list[GraphGapChange]


class WorkspaceGraphMenu(GraphRecord):
    graph_key: GraphKey
    menu: GraphMenuInput
    source_release_id: UUID | None = None
    source_page_ref: GraphDigest | None = None

    @model_validator(mode="after")
    def source_page_scope(self):
        if self.source_page_ref and not self.source_release_id:
            raise ValueError("A saved menu page requires its source release")
        return self


class WorkspaceGraphMenus(GraphRecord):
    schema_version: Literal[1]
    project_id: UUID
    menus: list[WorkspaceGraphMenu] = Field(max_length=512)

    @model_validator(mode="after")
    def unique_menus(self):
        keys = {row.graph_key for row in self.menus}
        targets = {(row.menu.package_key, row.menu.page_ref) for row in self.menus}
        saved = [(row.source_release_id, row.menu.package_key, row.source_page_ref)
                 for row in self.menus if row.source_page_ref]
        if "entry" in keys or len(keys) != len(self.menus) or len(targets) != len(self.menus) or len(set(saved)) != len(saved):
            raise ValueError("Duplicate or reserved workspace graph menu")
        return self


def indexed(rows):
    items = {row.key: row for row in rows}
    if len(items) != len(rows):
        raise ValueError("Duplicate graph record key")
    return items


def distinct_refs(values, available):
    if len(set(values)) != len(values) or not set(values) <= available:
        raise ValueError("Graph contains duplicate or unresolved references")


def walk(start, adjacency):
    reached, todo = {start}, deque([start])
    while todo:
        for target in adjacency.get(todo.popleft(), ()):
            if target not in reached:
                reached.add(target)
                todo.append(target)
    return reached


class Lettering(GraphRecord):
    label: GraphLabel | None = None
    action: GraphText | None = None


class BusinessGraphInput(GraphRecord):
    # Display only. No model input, evidence or review keys depend on these fields.
    lettering: dict[GraphKey, dict[str, Lettering]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    dismissed: dict[GraphKey, GraphDigest] = Field(default_factory=dict, exclude_if=lambda v: not v)

    def shown(self, scene, step=None):
        row = step or scene
        text = self.lettering.get(scene.key, {}).get(step.key if step else "@")
        return row.model_copy(update=text.model_dump(exclude_none=True)) if text else row


    schema_version: Literal[1]
    project_id: UUID
    release_id: UUID
    manifest_sha256: GraphDigest
    graph_key: GraphKey
    title: GraphLabel
    default_scenario_key: GraphKey
    evidence_keys: RequiredEvidence
    menu: GraphMenuInput
    modules: list[GraphModule] = Field(min_length=1, max_length=MAX_GRAPH_MODULES)
    scenarios: list[GraphScenarioInput] = Field(min_length=1, max_length=MAX_GRAPH_SCENARIOS)
    steps: list[GraphStep] = Field(min_length=1, max_length=MAX_GRAPH_STEPS)
    transitions: list[GraphTransition] = Field(max_length=MAX_GRAPH_TRANSITIONS)
    data_objects: list[GraphDataObjectInput] = Field(max_length=MAX_GRAPH_DATA_OBJECTS)
    effects: list[GraphEffect] = Field(max_length=MAX_GRAPH_EFFECTS)
    evidence: list[GraphEvidenceInput] = Field(min_length=1)
    gaps: list[GraphGapInput] = Field(max_length=120)
    impacts: list[GraphImpact] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def connected_graph(self):
        modules = indexed(self.modules)
        scenarios = indexed(self.scenarios)
        steps = indexed(self.steps)
        transitions = indexed(self.transitions)
        data = indexed(self.data_objects)
        effects = indexed(self.effects)
        impacts = indexed(self.impacts)
        sources = indexed(self.evidence).keys()
        scoped_keys = Counter(
            key for keys in ([self.graph_key], modules, scenarios, steps, transitions, data, effects, impacts)
            for key in keys
        )
        for key, changes in self.lettering.items():
            data_keys = {"#" + e.key for e in effects.values() if key in scenarios and e.step_key in scenarios[key].step_keys}
            impact_keys = {"!" + i.key for i in impacts.values() if i.scenario_key == key}
            if key not in scenarios or not changes.keys() <= {"@", *scenarios[key].step_keys, *data_keys, *impact_keys}:
                raise ValueError("Editing would lose manual text")
            if "@" in changes and changes["@"].action:
                raise ValueError("Invalid scene title")
        if self.graph_key == "entry":
            raise ValueError("Graph key collides with the entry route")
        if self.default_scenario_key not in scenarios:
            raise ValueError("Missing default graph scenario")
        for record in (
            self,
            *self.scenarios,
            *self.steps,
            *self.transitions,
            *self.data_objects,
            *self.impacts,
            *self.effects,
            *self.gaps,
        ):
            distinct_refs(record.evidence_keys, sources)
        for step in self.steps:
            if step.module_key not in modules:
                raise ValueError("Missing graph step module")
        for transition in self.transitions:
            if transition.from_step not in steps or transition.to_step not in steps:
                raise ValueError("Missing graph transition endpoint")
        for effect in self.effects:
            if effect.step_key not in steps or effect.object_key not in data:
                raise ValueError("Missing graph effect endpoint")
        if any(scoped_keys[gap.target_key] != 1 for gap in self.gaps):
            raise ValueError("Graph gap target must resolve to exactly one record")
        self._validate_impacts(scenarios, effects, scoped_keys)
        for scenario in self.scenarios:
            self._validate_scenario(scenario, steps, transitions)
        return self

    def _validate_impacts(self, scenarios, effects, scoped_keys):
        gap_targets = {gap.target_key for gap in self.gaps}
        for impact in self.impacts:
            if scoped_keys[impact.key] != 1 or impact.target_graph_key in (self.graph_key, "entry"):
                raise ValueError("Invalid cross-module graph impact identity")
            source = scenarios.get(impact.scenario_key)
            if source is None or impact.source_step_key not in source.step_keys:
                raise ValueError("Graph impact source is outside its scenario")
            distinct_refs(impact.source_effect_keys, effects.keys())
            attached = [effects[key] for key in impact.source_effect_keys]
            if any(effect.step_key not in source.step_keys for effect in attached):
                raise ValueError("Graph impact effect is outside its scenario")
            if impact.kind == "report_metric" and not any(
                effect.step_key == impact.source_step_key and effect.operation != "read" for effect in attached
            ):
                raise ValueError("A report metric needs a data change at its source step")
            if impact.status == "needs_confirmation" and impact.key not in gap_targets:
                raise ValueError("An unconfirmed impact needs an explicit evidence gap")

    @staticmethod
    def _validate_scenario(scenario, steps, transitions):
        distinct_refs(scenario.step_keys, steps.keys())
        distinct_refs(scenario.transition_keys, transitions.keys())
        allowed = set(scenario.step_keys)
        distinct_refs(scenario.terminal_steps, allowed)
        distinct_refs(scenario.main_path, allowed)
        if scenario.main_path[0] != scenario.start_step or scenario.main_path[-1] not in scenario.terminal_steps:
            raise ValueError("Graph main path must connect the start to a terminal step")
        adjacency = defaultdict(set)
        forward = defaultdict(set)
        forward_pairs = Counter()
        for key in scenario.transition_keys:
            row = transitions[key]
            if row.from_step not in allowed or row.to_step not in allowed:
                raise ValueError("Graph transition leaves its scenario")
            adjacency[row.from_step].add(row.to_step)
            if row.kind not in ("check", "retry"):
                forward[row.from_step].add(row.to_step)
                forward_pairs[row.from_step, row.to_step] += 1
        if walk(scenario.start_step, adjacency) != allowed:
            raise ValueError("Graph scenario contains unreachable steps")
        if any(forward_pairs[pair] != 1 for pair in zip(scenario.main_path, scenario.main_path[1:])):
            raise ValueError("Graph main path requires one canonical forward transition per pair")
        if any(step in walk(target, forward) for step, targets in forward.items() for target in targets):
            raise ValueError("Graph cycles require an explicit check or retry edge")


class GraphImpactSidecar(GraphRecord):
    schema_version: Literal[1]
    project_id: UUID
    release_id: UUID
    manifest_sha256: GraphDigest
    graph_key: GraphKey
    source_graph_sha256: GraphDigest
    impacts: list[GraphImpact] = Field(min_length=1, max_length=24)
    evidence: list[GraphEvidenceInput] = Field(default_factory=list, max_length=60)
    gaps: list[GraphGapInput] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def attached_gaps(self):
        impacts = indexed(self.impacts)
        if any(gap.target_key not in impacts for gap in self.gaps):
            raise ValueError("A sidecar gap must target a sidecar impact")
        return self
