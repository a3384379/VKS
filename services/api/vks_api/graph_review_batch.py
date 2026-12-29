"""An explicitly pinned workspace review, entirely within one read transaction."""

from typing import Annotated
from uuid import UUID

from fastapi import BackgroundTasks, Depends, Request
from pydantic import Field, field_serializer, model_validator

from .business_graph_authoring import GraphAuthoringContext
from .business_graph_contracts import GraphDigest, GraphGapOverview, GraphGapOverviewItem, GraphKey, GraphRecord
from .business_graph_overview import gap_overview
from .business_graphs import _graph_read_sequence, missing
from .graph_gap_review import GapQuery, gap_detail
from .graph_read_facts import read_facts
from .graph_read_qos import foreground_graph_read
from .graph_review_dispatch import mark_review_holds
from .project_tools import ProjectTools, WorkspaceDocumentList, WorkspaceDocumentQuery
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError


class ReviewTarget(GraphRecord):
    graph_key: GraphKey
    gap_id: GraphDigest


class GraphReviewBatch(GraphRecord):
    selection_version: int = Field(ge=0, strict=True)
    gaps: list[ReviewTarget] = Field(min_length=1, max_length=8, json_schema_extra={"uniqueItems": True})
    authoring_graph_key: GraphKey | None = None

    @model_validator(mode="after")
    def unique_targets(self):
        if len({(t.graph_key, t.gap_id) for t in self.gaps}) != len(self.gaps):
            raise ValueError("复核目标重复")
        return self


class GraphReviewRequest(GraphRecord):
    analysis_set_id: UUID
    review_batch: GraphReviewBatch


class ReviewDetail(GraphRecord):
    graph_key: GraphKey
    gap: GraphGapOverviewItem


class GraphReviewItems(GraphRecord):
    documents: WorkspaceDocumentList
    details: list[ReviewDetail] = Field(min_length=1, max_length=8)
    authoring: GraphAuthoringContext | None = Field(default=None, exclude_if=lambda value: value is None)


class GraphReviewSnapshot(GraphRecord):
    overview: GraphGapOverview
    review_batch: GraphReviewItems

    @field_serializer("overview")
    def serialize_overview(self, value):
        # Match the overview GET exactly, including absent assessment IDs.
        # Documents and authoring have required nullable fields of their own.
        return value.model_dump(mode="json", exclude_none=True)


def install_review_batch(app, authoring, envelope, actor):
    graphs = authoring.graphs
    service = graphs.links.service
    tools = ProjectTools(service)
    principal = Annotated[Actor, Depends(actor)]

    @app.post("/api/v3/projects/{pid}/business-graphs/gaps/review-snapshot",
              response_model=PrototypeEnvelope[GraphReviewSnapshot])
    def read_review(pid: UUID, form: GraphReviewRequest, request: Request, a: principal, background_tasks: BackgroundTasks):
        project, aid, batch = str(pid), str(form.analysis_set_id), form.review_batch
        with graphs.reading.db() as s:
            # This scope requires a working selection and the editor-only sequence.
            # Never open a draft, resolve an arbitrary release, or reuse an earlier decision.
            service.require(s, a, project, "knowledge:edit")
            documents = tools.workspace_documents(a, project, WorkspaceDocumentQuery(analysis_set_id=aid, limit=30), session=s)
            if documents.selection_version != batch.selection_version or not documents.editable:
                raise DomainError("VKS_VERSION_CONFLICT", "工作区选择已发生变化，请重新读取", 412)
            with foreground_graph_read(), read_facts(s, project, actor=a, aid=aid) as facts:
                view = gap_overview(graphs, a, project, None, aid, session=s)
                mark_review_holds(s, project, view)
                sequence = _graph_read_sequence(service, s, a, project)
                if sequence is None:
                    raise DomainError("VKS_STATE_CONFLICT", "无法确认工作区读取序列", 409)
                details = []
                for target in batch.gaps:
                    query = GapQuery(analysis_set_id=form.analysis_set_id, graph_key=target.graph_key, gap_id=target.gap_id)
                    gap = gap_detail(graphs, s, a, project, query, view)
                    details.append(ReviewDetail(graph_key=target.graph_key, gap=gap))
            context = None
            if key := batch.authoring_graph_key:
                sources = [m.source_release_id for m in view.modules if m.graph_key == key]
                if len(sources) != 1 or not sources[0]:
                    raise missing()
                context = authoring.read_in_session(s, a, project, key, sources[0], live=view)
            items = GraphReviewItems(documents=documents, details=details, authoring=context)
        if facts and facts.dirty:
            background_tasks.add_task(facts.publish, service)
        return envelope(request, GraphReviewSnapshot(overview=view, review_batch=items), graph_read_sequence=sequence)
