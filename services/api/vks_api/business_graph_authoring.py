"""Save an externally authored business graph against an exact saved release."""

from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, Request

from .business_graph_contracts import BusinessGraphInput, GraphDigest, GraphKey, GraphMenuInput, GraphRecord
from .business_graph_generation import (
    GraphGenerationScope,
    GraphGenerator,
    StoredGraphProposal,
)
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError, canonical, sha


class GraphAuthoringRead(GraphRecord):
    release_id: UUID


class GraphAuthoringSave(GraphAuthoringRead):
    base_graph_version: GraphDigest
    graph: BusinessGraphInput


class GraphAuthoringContext(GraphRecord):
    graph_key: GraphKey
    release_id: UUID
    release_no: str
    manifest_sha256: GraphDigest
    menu: GraphMenuInput
    graph_version: GraphDigest
    graph: BusinessGraphInput | None


class GraphAuthoring:
    def __init__(self, graphs):
        self.graphs = graphs
        self.generator = GraphGenerator(graphs)

    @staticmethod
    def _context(pid, key, target, graph):
        release = target.release
        version = sha(canonical({
            "project_id": pid,
            "release_id": release.id,
            "manifest_sha256": release.manifest_sha256,
            "graph_key": key,
            "menu": target.menu.model_dump(mode="json"),
            "graph": graph.model_dump(mode="json") if graph is not None else None,
        }))
        return GraphAuthoringContext(
            graph_key=key,
            release_id=release.id,
            release_no=release.release_no,
            manifest_sha256=release.manifest_sha256,
            menu=target.menu,
            graph_version=version,
            graph=graph,
        )

    def _validate_links(self, s, actor, pid, target, graph, *, existing=False, importing=None, selection=None):
        evidence = self.graphs._evidence(s, actor, pid, target.choices, graph.evidence)
        resolve, resolve_impact = self.graphs.reference_resolvers(
            s, actor, pid, target.analysis, target.release, target.choices, selection=selection,
        )

        def matches_impact(impact):
            candidate = importing.get(impact.target_graph_key) if importing else None
            if candidate is None:
                return resolve_impact(impact)
            return candidate.menu.label == impact.target_label and any(
                scene.key == impact.target_scenario_key for scene in candidate.scenarios
            )

        if (
            len(evidence) == len(graph.evidence)
            and all(resolve(ref) is not None for module in graph.modules for ref in module.prototype_refs)
            and all(matches_impact(impact) for impact in graph.impacts)
        ):
            return
        if existing:
            raise DomainError("VKS_FORBIDDEN", "当前图谱包含不可读取的依据或关联，无法读取完整图谱", 403)
        raise DomainError(
            "VKS_INVALID_EVIDENCE", "部分依据、原型或下游图谱在指定保存版本无法读取或无法匹配", 422,
        )

    def _read(self, s, actor, pid, key, release_id):
        target = self.generator._read(s, actor, pid, key, GraphGenerationScope(release_id=release_id))
        graph = None
        if target.has_existing_graph:
            selection, selected = self.generator._workspace_proposal(s, pid, target.release.id, key)
            loaded = self.graphs._load_selection(s, actor, pid, selection, key) if selected else (
                self.graphs._load(s, actor, pid, target.release.id, key, include_impacts=True, pinned=False)
            )
            if loaded is None:
                raise DomainError("VKS_FORBIDDEN", "当前图谱无法完整读取", 403)
            graph = loaded[4].graph
            self._validate_links(s, actor, pid, target, graph, existing=True)
        return target, self._context(pid, key, target, graph)

    def read(self, actor, pid, key, release_id):
        with self.graphs.reading.db() as s:
            _, result = self._read(s, actor, pid, key, release_id)
            return result

    @staticmethod
    def _validate_identity(pid, key, current, graph):
        if (
            str(graph.project_id) != pid or graph.graph_key != key
            or graph.release_id != current.release_id or graph.manifest_sha256 != current.manifest_sha256
            or graph.menu.package_key != current.menu.package_key or graph.menu.page_ref != current.menu.page_ref
        ):
            raise DomainError("VKS_INVALID_INPUT", "图谱项目、菜单或保存版与写入目标不一致", 422)
        if graph.menu != current.menu:
            raise DomainError("VKS_INVALID_INPUT", "请使用当前保存版登记的菜单信息", 422)

    @staticmethod
    def _proposal(actor, target, graph):
        return StoredGraphProposal(
            preview_id=uuid4(),
            created_by=actor.id,
            analysis_set_id=None,
            graph=graph,
            inputs=graph.evidence,
            input_fingerprint=sha(canonical([item.model_dump(mode="json") for item in graph.evidence])),
            existing_version=target.existing_version,
            origin="authored",
        )

    def _preserve_history(self, result, proposal):
        from .business_graphs import load_graph_file

        history = self.graphs.directory / "authored" / str(result.release_id) / result.graph_key / f"{result.graph_version}.json"
        if history.exists():
            recorded = load_graph_file(history, StoredGraphProposal)
            if recorded is None or recorded.graph != proposal.graph:
                raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "无法读取已保留的图谱修订", 503)
        else:
            self.generator._save_file(history, proposal, create_only=True)

    def save(self, actor, pid, key, form):
        from .integration_sync import bind_write_target

        bind_write_target(form.release_id)
        with self.generator._write_session(pid) as s:
            target, current = self._read(s, actor, pid, key, form.release_id)
            graph = form.graph
            self._validate_identity(pid, key, current, graph)
            if current.graph == graph:
                return current
            if form.base_graph_version != current.graph_version:
                raise DomainError("VKS_VERSION_CONFLICT", "图谱已更新，请先读取当前图谱再写入", 412)
            self._validate_links(s, actor, pid, target, graph)
            result = self._context(pid, key, target, graph)
            proposal = self._proposal(actor, target, graph)
            from .versioning.models import ProjectHead

            if s.get(ProjectHead, pid) is None:
                self._preserve_history(result, proposal)
            self.generator._publish(pid, target, [proposal], session=s, actor=actor)
            return result


def install_graph_authoring(app, graphs, actor, envelope):
    authoring = GraphAuthoring(graphs)
    endpoint = "/api/v3/projects/{pid}/business-graphs/{graph_key}/authoring"
    ActorDep = Annotated[Actor, Depends(actor)]

    @app.get(endpoint, response_model=PrototypeEnvelope[GraphAuthoringContext])
    def get_business_graph_authoring(
        pid: UUID, graph_key: GraphKey, release_id: UUID, request: Request, a: ActorDep,
    ):
        return envelope(request, authoring.read(a, str(pid), graph_key, release_id))

    @app.put(endpoint, response_model=PrototypeEnvelope[GraphAuthoringContext])
    def save_business_graph(
        pid: UUID, graph_key: GraphKey, form: GraphAuthoringSave, request: Request, a: ActorDep,
    ):
        return envelope(request, authoring.save(a, str(pid), graph_key, form))
