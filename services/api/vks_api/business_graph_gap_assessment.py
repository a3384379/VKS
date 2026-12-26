"""Apply Studio AI's answerability decisions to a bounded set of graph gaps."""

from threading import Lock
from typing import Annotated
from uuid import UUID
from weakref import WeakValueDictionary

from fastapi import Depends, Request
from pydantic import model_validator

from .business_graph_contracts import GraphRecord
from .business_graph_supplements import GraphSupplements
from .chatgpt_plan import studio_plan
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError

_LOCKS = WeakValueDictionary()
_LOCKS_GATE = Lock()
_BATCH = 4


class GraphAssessmentScope(GraphRecord):
    release_id: UUID | None = None
    analysis_set_id: UUID | None = None
    source_release_id: UUID | None = None

    @model_validator(mode="after")
    def choose_scope(self):
        if sum(value is not None for value in (self.release_id, self.analysis_set_id, self.source_release_id)) != 1:
            raise ValueError("请选择当前资料、图谱保存版本或补充资料版本")
        return self


class GraphAssessmentResult(GraphRecord):
    assessed: int = 0
    more: bool = False
    busy: bool = False


def install_gap_assessment(app, graphs, actor, envelope):
    supplements = GraphSupplements(graphs)
    service = supplements.service

    @app.post(
        "/api/v3/projects/{pid}/business-graphs/gaps/assessment",
        response_model=PrototypeEnvelope[GraphAssessmentResult],
    )
    def assess(pid: UUID, form: GraphAssessmentScope, request: Request, a: Annotated[Actor, Depends(actor)]):
        from .business_graph_gap_ai import evaluate_gap_materials, gap_model_config

        pid = str(pid)
        scope = form.model_dump(mode="json", exclude_none=True)
        with service.db() as db:
            service.require(db, a, pid, "knowledge:edit")
        with _LOCKS_GATE:
            lock = _LOCKS.get((service.data_dir, pid))
            if lock is None:
                _LOCKS[(service.data_dir, pid)] = lock = Lock()
        if not lock.acquire(blocking=False):
            return envelope(request, GraphAssessmentResult(busy=True))
        try:
            preliminary = supplements.coverage_work(a, pid, **scope, allow_source=True, limit=_BATCH)
            if not preliminary:
                return envelope(request, GraphAssessmentResult())
            with studio_plan(service, request, a, pid):
                config = gap_model_config(service, a, pid)
                allow_source = config["allow_source"]
                work = preliminary if allow_source else supplements.coverage_work(
                    a, pid, **scope, allow_source=False, limit=_BATCH,
                )
                if not work:
                    return envelope(request, GraphAssessmentResult())

                assessed = 0
                for item in work:
                    def preflight(item=item):
                        if not supplements.preflight_coverage(a, pid, [item], allow_source=allow_source):
                            raise DomainError("VKS_VERSION_CONFLICT", "补充资料已变化，请重新分析", 412)

                    decisions = evaluate_gap_materials(
                        service, a, pid, [item.model_input()], preflight=preflight, expected_config=config,
                        dispatch_context=("coverage", [item.ref.graph_key, item.ref.gap_key], item.key),
                    )
                    assessed += supplements.save_coverage(a, pid, [item], decisions, allow_source=allow_source)
                return envelope(request, GraphAssessmentResult(assessed=assessed, more=assessed > 0 and len(work) == _BATCH))
        finally:
            lock.release()
