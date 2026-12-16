"""Preview and atomically publish a batch of externally authored graph files."""

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from pydantic import Field, model_validator

from .business_graph_authoring import GraphAuthoring, GraphAuthoringContext
from .business_graph_contracts import BusinessGraphInput, GraphDigest, GraphKey, GraphLabel, GraphRecord
from .business_graph_generation import GenerationTarget, StoredGraphProposal
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError, canonical, sha

MAX_IMPORT_BYTES = 16 * 1024 * 1024


class GraphImportRequest(GraphRecord):
    release_id: UUID
    graphs: list[BusinessGraphInput] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def exact_release(self):
        if len({graph.graph_key for graph in self.graphs}) != len(self.graphs):
            raise ValueError("导入批次存在重复的图谱键")
        if any(graph.release_id != self.release_id for graph in self.graphs):
            raise ValueError("图谱文件的保存版本必须与所选版本一致")
        return self


class GraphImportConfirm(GraphImportRequest):
    batch_digest: GraphDigest


class GraphImportItem(GraphRecord):
    graph_key: GraphKey
    title: GraphLabel
    base_graph_version: GraphDigest
    existing: bool
    changed: bool
    scenario_count: int
    gap_count: int


class GraphImportPreview(GraphRecord):
    release_id: UUID
    release_no: str
    batch_digest: GraphDigest
    graphs: list[GraphImportItem]


class GraphImportSaved(GraphRecord):
    release_id: UUID
    release_no: str
    saved_count: int
    graph_keys: list[GraphKey]


@dataclass
class ImportEntry:
    target: GenerationTarget
    current: GraphAuthoringContext
    next_context: GraphAuthoringContext
    proposal: StoredGraphProposal


class GraphImport:
    def __init__(self, graphs):
        self.authoring = GraphAuthoring(graphs)
        self.generator = self.authoring.generator

    def _prepare(self, s, actor, pid, form):
        from .business_graphs import MAX_GRAPH_BYTES

        # Resolve and validate the exact menu and release for every file before
        # reading any imported cross-graph references as possible targets.
        entries = []
        for index, graph in enumerate(form.graphs):
            try:
                if str(graph.project_id) != pid:
                    raise DomainError("VKS_INVALID_INPUT", "图谱项目与导入目标不一致", 422)
                target, current = self.authoring._read(s, actor, pid, graph.graph_key, form.release_id, writing=True)
                self.authoring._validate_identity(pid, graph.graph_key, current, graph)
                entries.append(ImportEntry(
                    target, current, self.authoring._context(pid, graph.graph_key, target, graph),
                    self.authoring._proposal(actor, target, graph),
                ))
            except DomainError as error:
                raise self._file_error(error, index, graph.graph_key) from error
        importing = {entry.proposal.graph.graph_key: entry.proposal.graph for entry in entries}
        size = 0
        for index, entry in enumerate(entries):
            graph = entry.proposal.graph
            try:
                self.authoring._validate_links(s, actor, pid, entry.target, graph, importing=importing)
                stored_size = len(entry.proposal.model_dump_json().encode())
                if stored_size > MAX_GRAPH_BYTES:
                    raise DomainError("VKS_LIMIT_EXCEEDED", "此图谱超过保存上限", 413)
                size += stored_size
                if size > MAX_IMPORT_BYTES:
                    raise DomainError("VKS_LIMIT_EXCEEDED", "此批图谱超过 16 MiB，请分批导入", 413)
            except DomainError as error:
                raise self._file_error(error, index, graph.graph_key) from error
        return entries

    @staticmethod
    def _file_error(error, index, graph_key):
        return DomainError(
            error.code, error.message, error.status,
            {**(error.details or {}), "file_index": index, "graph_key": graph_key},
            retryable=error.retryable,
        )

    @staticmethod
    def _preview(actor, entries):
        first = entries[0].current
        versions = sorted(
            (entry.current.graph_key, entry.current.graph_version, entry.next_context.graph_version)
            for entry in entries
        )
        return GraphImportPreview(
            release_id=first.release_id,
            release_no=first.release_no,
            batch_digest=sha(canonical([actor.id, first.manifest_sha256, versions])),
            graphs=[
                GraphImportItem(
                    graph_key=entry.current.graph_key, title=entry.proposal.graph.title,
                    base_graph_version=entry.current.graph_version, existing=entry.current.graph is not None,
                    changed=entry.current.graph != entry.proposal.graph,
                    scenario_count=len(entry.proposal.graph.scenarios), gap_count=len(entry.proposal.graph.gaps),
                )
                for entry in entries
            ],
        )

    def preview(self, actor, pid, form):
        with self.authoring.graphs.reading.db() as s:
            entries = self._prepare(s, actor, pid, form)
            return self._preview(actor, entries)

    def confirm(self, actor, pid, form):
        with self.generator._write_session(pid) as s:
            entries = self._prepare(s, actor, pid, form)
            preview = self._preview(actor, entries)
            changes = [entry for entry in entries if entry.current.graph != entry.proposal.graph]
            if changes:
                if form.batch_digest != preview.batch_digest:
                    raise DomainError("VKS_VERSION_CONFLICT", "图谱或导入文件已变化，请重新预览", 412)
                for entry in changes:
                    self.authoring._preserve_history(entry.next_context, entry.proposal)
                self.generator._publish(pid, changes[0].target, [entry.proposal for entry in changes], session=s, actor=actor)
            return GraphImportSaved(
                release_id=preview.release_id, release_no=preview.release_no,
                saved_count=len(changes), graph_keys=[row.graph_key for row in preview.graphs],
            )


def install_graph_import(app, graphs, actor, envelope):
    importer = GraphImport(graphs)
    endpoint = "/api/v3/projects/{pid}/business-graphs/import"
    ActorDep = Annotated[Actor, Depends(actor)]

    @app.post(endpoint + "/preview", response_model=PrototypeEnvelope[GraphImportPreview])
    def preview_business_graph_import(pid: UUID, form: GraphImportRequest, a: ActorDep, request: Request):
        return envelope(request, importer.preview(a, str(pid), form))

    @app.post(endpoint + "/confirm", response_model=PrototypeEnvelope[GraphImportSaved])
    def confirm_business_graph_import(pid: UUID, form: GraphImportConfirm, a: ActorDep, request: Request):
        return envelope(request, importer.confirm(a, str(pid), form))
