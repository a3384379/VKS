"""Shared Studio and MCP entry points for maintenance rules and receipts."""

from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Query, Request
from pydantic import Field

from .knowledge_assessments import AssessmentInput, read_assessment, submit_assessment
from .knowledge_autopilot import control
from .knowledge_maintenance import (
    _missing,
    disable_rule,
    issues,
    list_rules,
    list_runs,
    request_run,
    run_projection,
    save_rule,
)
from .knowledge_maintenance_contracts import (
    AutopilotCommand,
    AutopilotStatus,
    Form,
    MaintenanceIssue,
    MaintenanceRule,
    MaintenanceRuleWrite,
    MaintenanceRun,
    MaintenanceRunPage,
    MaintenanceRunRequest,
    RestoreCleanup,
)
from .knowledge_maintenance_models import KnowledgeMaintenanceRun
from .knowledge_workbench_contracts import Assessment
from .prototype_contracts import PrototypeEnvelope
from .reading import ReadingService
from .service import Actor


class RuleDisable(Form):
    row_version: int = Field(ge=1, strict=True)


def install_knowledge_maintenance_routes(app, service, actor, envelope):
    prefix = "/api/v4/projects/{pid}/knowledge"
    ActorDep = Annotated[Actor, Depends(actor)]
    Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]

    @app.get(prefix + "/maintenance-rules", response_model=PrototypeEnvelope[list[MaintenanceRule]])
    def get_rules(
        pid: UUID, request: Request, a: ActorDep,
        offset: Annotated[int, Query(ge=0, le=2147483647)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
    ):
        return envelope(request, list_rules(service, a, str(pid), offset=offset, limit=limit))

    @app.put(prefix + "/maintenance-rules", response_model=PrototypeEnvelope[MaintenanceRule])
    def put_rule(pid: UUID, form: MaintenanceRuleWrite, request: Request, a: ActorDep, key: Key):
        return envelope(request, save_rule(service, a, str(pid), form, key))

    @app.post(prefix + "/maintenance-rules/{rule_id}/disable", response_model=PrototypeEnvelope[MaintenanceRule])
    def pause_rule(pid: UUID, rule_id: UUID, form: RuleDisable, request: Request, a: ActorDep, key: Key):
        return envelope(request, disable_rule(service, a, str(pid), str(rule_id), form.row_version, key))

    @app.post(prefix + "/maintenance-runs", response_model=PrototypeEnvelope[MaintenanceRun])
    def start_run(pid: UUID, form: MaintenanceRunRequest, request: Request, a: ActorDep, key: Key):
        return envelope(request, request_run(service, a, str(pid), form, key))

    @app.get(prefix + "/maintenance-runs", response_model=PrototypeEnvelope[MaintenanceRunPage])
    def get_runs(
        pid: UUID,
        request: Request,
        a: ActorDep,
        before: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=40)] = 20,
    ):
        return envelope(request, list_runs(service, a, str(pid), before=str(before) if before else None, limit=limit))

    @app.get(prefix + "/maintenance-runs/{run_id}", response_model=PrototypeEnvelope[MaintenanceRun])
    def get_run(pid: UUID, run_id: UUID, request: Request, a: ActorDep):
        with ReadingService(service).db() as s:
            service.require(s, a, str(pid), "knowledge:edit")
            row = s.get(KnowledgeMaintenanceRun, str(run_id))
            if not row or row.project_id != str(pid) or row.owner_id != a.id:
                raise _missing()
            return envelope(request, run_projection(service, s, a, row))

    @app.get(prefix + "/maintenance-issues", response_model=PrototypeEnvelope[list[MaintenanceIssue]])
    def get_issues(
        pid: UUID,
        request: Request,
        a: ActorDep,
        analysis_set_id: UUID | None = None,
        release_id: UUID | None = None,
        offset: Annotated[int, Query(ge=0, le=2147483647)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
    ):
        return envelope(
            request,
            issues(
                service,
                a,
                str(pid),
                {
                    "analysis_set_id": str(analysis_set_id) if analysis_set_id else None,
                    "release_id": str(release_id) if release_id else None,
                },
                offset=offset,
                limit=limit,
            ),
        )

    @app.post(prefix + "/assessments", response_model=PrototypeEnvelope[Assessment])
    def submit(pid: UUID, form: AssessmentInput, request: Request, a: ActorDep, key: Key):
        return envelope(request, submit_assessment(service, a, str(pid), form, key))

    @app.get(prefix + "/assessments/{assessment_id}", response_model=PrototypeEnvelope[Assessment])
    def read(pid: UUID, assessment_id: UUID, request: Request, a: ActorDep):
        return envelope(request, read_assessment(service, a, str(pid), str(assessment_id)))

    @app.get(prefix + "/autopilot", response_model=PrototypeEnvelope[AutopilotStatus])
    def autopilot_status(pid: UUID, analysis_set_id: UUID, request: Request, a: ActorDep,
                         before: UUID | None = None, compact: bool = False, grouped: bool = False, task_id: UUID | None = None):
        return envelope(request, control(service, a, str(pid), str(analysis_set_id),
                                         before=str(before) if before else None, compact=compact, grouped=grouped,
                                         task_id=str(task_id) if task_id else None))

    @app.post(prefix + "/autopilot", response_model=PrototypeEnvelope[AutopilotStatus])
    def autopilot_command(pid: UUID, form: AutopilotCommand | RestoreCleanup, request: Request, a: ActorDep, key: Key,
                          compact: bool = False, grouped: bool = False):
        return envelope(request, control(service, a, str(pid), str(form.analysis_set_id), form, key, compact=compact, grouped=grouped))
