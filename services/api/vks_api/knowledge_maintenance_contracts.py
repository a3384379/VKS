"""Finite wire types for the built-in maintenance rules."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .document_reference_contracts import LogicalKey
from .knowledge_workbench_contracts import Assessment, OriginEvent

Trigger = Literal["referenced_content_changed", "source_imported", "assessment_current", "manual"]
Action = Literal[
    "collect_evidence",
    "reevaluate",
    "prepare_document_changes",
    "apply_changes",
    "acknowledge_handled_references",
    "save_snapshot",
]
Mode = Literal["plan_only", "automatic"]
RunState = Literal[
    "queued", "running", "prepared", "completed", "waiting_input", "conflict", "failed", "cancelled", "skipped"
]


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MaintenanceScope(Form):
    view_id: UUID | None = None
    view_row_version: int | None = Field(default=None, ge=1, strict=True)
    graph_release_id: UUID | None = None
    graph_key: LogicalKey | None = None
    gap_key: LogicalKey | None = None
    target_document_ids: list[UUID] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def exact_scope(self):
        if bool(self.view_id) != bool(self.view_row_version) or (self.gap_key or self.graph_release_id) and not self.graph_key:
            raise ValueError("请指定准确的视图版本或问题所属图谱")
        if len(self.target_document_ids) != len(set(self.target_document_ids)):
            raise ValueError("目标文档不能重复")
        return self


class MaintenanceConditions(Form):
    assessment_origin: list[Literal["service_model", "external_agent"]] = Field(
        default_factory=lambda: ["service_model"],
        min_length=1,
        max_length=2,
    )
    answerability: list[Literal["answerable"]] = Field(
        default_factory=lambda: ["answerable"], min_length=1, max_length=1
    )
    validity: Literal["current"] = "current"


class MaintenanceLimits(Form):
    max_documents: int = Field(default=20, ge=1, le=20, strict=True)
    max_model_calls: int = Field(default=8, ge=0, le=8, strict=True)
    max_rounds: int = Field(default=3, ge=1, le=3, strict=True)


class MaintenanceRuleFields(Form):
    name: str = Field(min_length=1, max_length=160)
    enabled: bool = False
    scope: MaintenanceScope
    trigger: Trigger
    conditions: MaintenanceConditions = Field(default_factory=MaintenanceConditions)
    actions: list[Action] = Field(min_length=1, max_length=6)
    mode: Mode = "plan_only"
    limits: MaintenanceLimits = Field(default_factory=MaintenanceLimits)

    @model_validator(mode="after")
    def allowed_actions(self):
        actions = set(self.actions)
        if not self.name.strip() or len(actions) != len(self.actions):
            raise ValueError("维护规则需要名称及互不重复的固定动作")
        if "reevaluate" in actions and "collect_evidence" not in actions:
            raise ValueError("重新评估需要收集证据")
        if "apply_changes" in actions and ("prepare_document_changes" not in actions or self.mode != "automatic"):
            raise ValueError("应用变更需要自动执行模式和已准备的变更")
        if "acknowledge_handled_references" in actions and "prepare_document_changes" not in actions:
            raise ValueError("确认引用需要同一批次的文档变更")
        if "save_snapshot" in actions and "apply_changes" not in actions:
            raise ValueError("另存版本需要自动完整应用变更")
        return self


class MaintenanceRuleWrite(MaintenanceRuleFields):
    rule_id: UUID | None = None
    row_version: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def exact_version(self):
        if bool(self.rule_id) != bool(self.row_version):
            raise ValueError("更新规则需要 rule_id 和 row_version")
        return self


class MaintenanceRule(MaintenanceRuleFields):
    rule_id: UUID
    row_version: int
    updated_at: str


class MaintenanceRunRequest(Form):
    rule_id: UUID
    expected_rule_version: int = Field(ge=1, strict=True)
    analysis_set_id: UUID
    expected_selection_version: int = Field(ge=1, strict=True)
    event_id: UUID | None = None


class RunStep(Form):
    action: str
    state: Literal["completed", "skipped", "waiting_input", "conflict", "failed"]
    code: str | None = None
    assessment_id: UUID | None = None
    pack_id: UUID | None = None


class MaintenanceChange(Form):
    document_id: UUID
    assessment_id: UUID
    title: str
    section: str
    kind: Literal["supplement", "refresh"]
    before: str
    after: str


class MaintenanceTask(Form):
    id: UUID
    started: str
    trigger: str
    count: int
    totals: dict[str, int]
    attention: bool


class CleanupItem(Form):
    title: str
    route: str
    selector: str
    reason: Literal["removed", "covered", "renamed", "moved", "merged", "shared", "uncertain", "retained"]
    destination: str | None = None
    citations: int
    supplements: int


class RestoreCleanup(Form):
    operation: Literal["restore_cleanup"]
    analysis_set_id: UUID
    run_id: UUID
    expected_version: int = Field(ge=0, strict=True)
    expected_selection_version: int = Field(ge=1, strict=True)


class MaintenanceRun(Form):
    cleanup: list[CleanupItem] = Field(default_factory=list)
    cleanup_release_id: UUID | None = None
    restored_release_id: UUID | None = None
    task: MaintenanceTask | None = None
    prototype_title: str | None = None
    changed_title: str | None = None
    changes: list[MaintenanceChange] = Field(default_factory=list)
    run_id: UUID
    job_id: UUID
    rule_id: UUID
    rule_version: int
    event_kind: str
    origin: OriginEvent
    state: RunState
    steps: list[RunStep]
    change_set_id: UUID | None = None
    release_id: UUID | None = None
    assessment_ids: list[UUID] = Field(default_factory=list)
    new_revision_ids: list[UUID] = Field(default_factory=list)
    created_at: str


class MaintenanceIssue(Form):
    graph_release_id: UUID
    graph_key: LogicalKey
    gap_key: LogicalKey
    question: str
    missing_evidence: str
    assessment: Assessment | None = None


class MaintenanceRunPage(Form):
    items: list[MaintenanceRun]
    next_before: str | None = None


class AutopilotCommand(Form):
    operation: Literal["enable", "pause", "check"]
    analysis_set_id: UUID
    expected_version: int = Field(ge=0, strict=True)


class AutopilotStatus(Form):
    enabled: bool
    version: int
    selection_version: int
    model_ready: bool
    recent: list[MaintenanceRun]
    next_before: UUID | None = None
