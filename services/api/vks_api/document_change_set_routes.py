"""Studio REST endpoints for saved ChangeSet plans and durable receipts."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Header, Query, Request, Response

from .document_change_set_contracts import (
    ChangeSetAcceptedEnvelope,
    ChangeSetApply,
    ChangeSetContentEnvelope,
    ChangeSetPlanEnvelope,
    ChangeSetPrepare,
    ChangeSetRequest,
    ChangeSetResultEnvelope,
    ChangeSetRevert,
)
from .document_change_set_jobs import enqueue_change_set_job
from .document_change_sets import ChangeSetService
from .service import Actor


def install_document_change_set_routes(app, service, actor, envelope):
    change_sets = ChangeSetService(service)
    prefix = "/api/v4/projects/{pid}/knowledge/change-sets"
    actor_dep = Depends(actor)
    idem = Header(min_length=1, max_length=128)

    @app.post(
        prefix,
        response_model=ChangeSetPlanEnvelope | ChangeSetAcceptedEnvelope,
        response_model_exclude_unset=True,
        responses={202: {"model": ChangeSetAcceptedEnvelope}},
    )
    def prepare(
        pid: str, form: ChangeSetRequest, request: Request, response: Response, a: Annotated[Actor, actor_dep],
        idempotency_key: Annotated[str, idem],
    ):
        if type(form) is ChangeSetPrepare:
            return envelope(request, change_sets.prepare(a, pid, form, idempotency_key))
        response.status_code = 202
        return envelope(request, enqueue_change_set_job(service, a, pid, form, idempotency_key))

    @app.get(prefix + "/{change_set_id}", response_model=ChangeSetPlanEnvelope, response_model_exclude_unset=True)
    def read(
        pid: str, change_set_id: UUID, request: Request, a: Annotated[Actor, actor_dep],
        offset: int = Query(default=0, ge=0, le=20), limit: int = Query(default=5, ge=1, le=20),
        read_offset: int = Query(default=0, ge=0, le=256),
        reference_offset: int = Query(default=0, ge=0, le=256),
    ):
        return envelope(request, change_sets.read(
            a, pid, str(change_set_id), offset=offset, limit=limit,
            read_offset=read_offset, reference_offset=reference_offset,
        ))

    @app.get(prefix + "/{change_set_id}/contents/{document_id}", response_model=ChangeSetContentEnvelope)
    def contents(
        pid: str, change_set_id: UUID, document_id: UUID, request: Request, a: Annotated[Actor, actor_dep],
        part: Literal["before", "after", "write"],
        offset: int = Query(default=0, ge=0),
    ):
        return envelope(request, change_sets.contents(a, pid, str(change_set_id), str(document_id), part, offset))

    @app.post(prefix + "/{change_set_id}/apply", response_model=ChangeSetResultEnvelope)
    def apply(
        pid: str, change_set_id: UUID, form: ChangeSetApply, request: Request,
        a: Annotated[Actor, actor_dep], idempotency_key: Annotated[str, idem],
    ):
        return envelope(request, change_sets.apply(a, pid, str(change_set_id), form.model_dump(mode="json"), idempotency_key))

    @app.post(prefix + "/{change_set_id}/revert", response_model=ChangeSetPlanEnvelope, response_model_exclude_unset=True)
    def revert(
        pid: str, change_set_id: UUID, form: ChangeSetRevert, request: Request,
        a: Annotated[Actor, actor_dep], idempotency_key: Annotated[str, idem],
    ):
        return envelope(request, change_sets.revert(a, pid, str(change_set_id), form.model_dump(mode="json"), idempotency_key))

    @app.post(prefix + "/{change_set_id}/cancel", response_model=ChangeSetResultEnvelope)
    def cancel(pid: str, change_set_id: UUID, request: Request, a: Annotated[Actor, actor_dep],
               idempotency_key: Annotated[str, idem]):
        return envelope(request, change_sets.cancel(a, pid, str(change_set_id), idempotency_key))
