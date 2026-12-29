"""Save an externally authored business graph against an exact saved release."""

from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import Depends, Request
from pydantic import Field, ValidationError, model_validator

from .business_graph_contracts import (
    BusinessGraphInput,
    GraphDigest,
    GraphEvidenceInput,
    GraphGapInput,
    GraphKey,
    GraphLabel,
    GraphMenuInput,
    GraphRecord,
    GraphText,
    GraphWorkspaceCheck,
)
from .business_graph_generation import (
    GraphGenerationScope,
    GraphGenerator,
    StoredGraphProposal,
)
from .graph_maintenance import Maintenance, require
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError, canonical, sha


def separate_progress(previous, graph):
    """Keep old wire keys for cosmetic edits. Never infer identity between duplicate questions."""
    import re
    from collections import Counter

    def identity(g):
        return g.target_key, g.question.rstrip("？?。 ")

    counts = Counter(map(identity, previous.gaps))
    incoming = Counter(map(identity, graph.gaps))
    old = {identity(g): g for g in previous.gaps}
    for gap in graph.gaps:
        group = identity(gap)
        if counts[group] != 1 or incoming[group] != 1:
            continue
        prior = old[group]
        gap.question = prior.question
        base = prior.missing_evidence.rstrip("。 ")
        text = gap.missing_evidence.rstrip("。 ")
        if text == base:
            gap.missing_evidence = prior.missing_evidence
        elif base and text.startswith(base):
            note = text[len(base):].lstrip("。 \n")
            # Only recognize lists of materials. Unknown prose may change the rule.
            material = r"(?:\d+\s*[项张份条个]\s*)?(?:源码依据|需求说明|测试结果|实收记录|测试报告|业务文档)"
            if re.fullmatch(rf"(?:已补充?|已提供|已上传|已附|补充进度[：:])\s*{material}(?:\s*[、和及，]\s*{material})*", note):
                gap.progress_note = note
                gap.missing_evidence = prior.missing_evidence


class GraphAuthoringRead(GraphRecord):
    release_id: UUID


Collection = Literal["modules", "scenarios", "steps", "transitions", "data_objects", "effects", "impacts", "evidence"]


class GapEdit(GraphRecord):
    question: GraphText | None = None
    missing_evidence: GraphText | None = None
    progress_note: GraphText | None = None


class GraphPatch(GraphRecord):
    maintenance: Maintenance | None = Field(default=None, exclude_if=lambda value: value is None)
    gap_edits: dict[GraphDigest, GapEdit] = Field(default_factory=dict, max_length=120, exclude_if=lambda v: not v)
    # Keyed rows are shallow merged: nested arrays are always replaced as a whole.
    upsert: dict[Collection, dict[GraphKey, dict]] = Field(default_factory=dict)
    remove: dict[Collection, list[GraphKey]] = Field(default_factory=dict)
    gaps: list[GraphGapInput] | None = Field(default=None, max_length=120)
    title: GraphLabel | None = None
    default_scenario_key: GraphKey | None = None
    evidence_keys: list[GraphKey] | None = None

    def apply(self, base, *, identities=None):
        if base is None:
            raise DomainError("VKS_INVALID_INPUT", "首次创建请提供完整 graph", 422)
        if self.maintenance:
            require(self.model_fields_set == {"maintenance"}, "微调不能与其他操作合并")
            return self.maintenance.apply(base)
        data = base.model_dump(mode="json")
        fields = self.model_dump(mode="json", exclude={"upsert", "remove", "gap_edits"}, exclude_none=True)
        if self.gap_edits:
            from .business_graphs import graph_gap_key

            if self.gaps is not None or not identities:
                raise DomainError("VKS_INVALID_INPUT", "按编号编辑需使用版本化工作区，不能同时替换全部问题", 422)
            edits = dict(self.gap_edits)
            for gap, row in zip(base.gaps, data["gaps"], strict=True):
                identity = identities.get(graph_gap_key(base.graph_key, gap))
                if edit := edits.pop(identity, None):
                    changed = edit.model_dump(exclude_none=True)
                    if not changed:
                        raise DomainError("VKS_INVALID_INPUT", "请提供问题、缺项或进度", 422)
                    row.update(changed)
            if edits:
                raise DomainError("VKS_VERSION_CONFLICT", "问题标识已变化，请重新读取当前图谱", 412)
            fields["gaps"] = data["gaps"]
        if not fields and not any(self.upsert.values()) and not any(self.remove.values()):
            raise DomainError("VKS_INVALID_INPUT", "图谱增量不能为空", 422)
        data.update(fields)
        for name in sorted(self.upsert.keys() | self.remove.keys()):
            rows = {item["key"]: item for item in data[name]}
            dropped = self.remove.get(name, [])
            changes = self.upsert.get(name, {})
            for key in dropped:
                if key not in rows or key in changes:
                    raise DomainError("VKS_INVALID_INPUT", f"{name} 删除键不存在、重复或与更新冲突", 422)
                del rows[key]
            for key, values in changes.items():
                if not values or values.get("key", key) != key:
                    raise DomainError("VKS_INVALID_INPUT", f"{name} 更新不能为空或更改逻辑键", 422)
                rows[key] = {**rows.get(key, {}), **values, "key": key}
            data[name] = list(rows.values())
        try:
            return BusinessGraphInput.model_validate(data)
        except ValidationError as error:
            locations = [list(e["loc"]) for e in error.errors(include_input=False)[:12]]
            raise DomainError("VKS_INVALID_INPUT", "增量合并后图谱结构无效，请检查字段、流程连接及引用键",
                              422, {"locations": locations}) from None


class GraphAuthoringSave(GraphAuthoringRead):
    base_graph_version: GraphDigest
    graph: BusinessGraphInput | None = None
    patch: GraphPatch | None = None

    @model_validator(mode="after")
    def one_change(self):
        if (self.graph is None) == (self.patch is None):
            raise ValueError("完整图谱 graph 和增量 patch 必须且只能提交一个")
        return self


class GraphPatchReceipt(GraphRecord):
    graph_key: GraphKey
    release_id: UUID
    graph_version: GraphDigest
    workspace_check: GraphWorkspaceCheck | None = None
    evidence_count: int


class GraphAuthoringContext(GraphRecord):
    workspace_check: GraphWorkspaceCheck | None = Field(default=None, exclude_if=lambda value: value is None)
    graph_key: GraphKey
    release_id: UUID
    release_no: str
    manifest_sha256: GraphDigest
    menu: GraphMenuInput
    graph_version: GraphDigest
    graph: BusinessGraphInput | None
    write_conflict: str | None = Field(default=None, exclude_if=lambda value: value is None)
    save_blockers: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    pending_evidence: dict[GraphKey, GraphEvidenceInput | None] = Field(
        default_factory=dict, exclude_if=lambda value: not value,
        description="按证据键列出需核对的目标章节摘录。空值表示未找到。保存前须核对原文并替换或撤回旧引用。",
    )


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
        from .graph_gap_rules import branch_conflicts, branch_message

        warnings = [branch_message(edge, row) + "无关修改可继续保存。"
                    for edge, row, _ in branch_conflicts(graph)] if graph else []
        return GraphAuthoringContext(
            save_blockers=warnings,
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
            narrow=bool(selection and existing),
        )

        def matches_impact(impact):
            candidate = importing.get(impact.target_graph_key) if importing else None
            if candidate is None:
                return resolve_impact(impact)
            return candidate.menu.label == impact.target_label and any(
                scene.key == impact.target_scenario_key for scene in candidate.scenarios
            )

        invalid = [e.key for e in graph.evidence if e.key not in evidence]
        modules = [m.key for m in graph.modules if any(resolve(ref) is None for ref in m.prototype_refs)]
        impacts = [i.key for i in graph.impacts if not matches_impact(i)]
        if not (invalid or modules or impacts):
            return
        if existing:
            raise DomainError("VKS_FORBIDDEN", "当前图谱包含不可读取的依据或关联，无法读取完整图谱", 403)
        details = {"evidence_keys": invalid, "prototype_module_keys": modules, "impact_keys": impacts}
        raise DomainError(
            "VKS_INVALID_EVIDENCE",
            f"请按同一保存版核对 {len(invalid)} 条章节引用、{len(modules)} 个原型模块和 {len(impacts)} 条下游关系。"
            "章节需同时匹配文档修订、章节修订和内容摘要。", 422, details,
        )

    def _snapshot(self, s, actor, pid, key, rid, selection, active, *, writing):
        # A named snapshot pins a graph revision whose sources may predate the snapshot.
        from .graph_evolution import GraphEvolution, inspect_citations

        evolution = GraphEvolution(self.graphs, scoped_origins=True)
        base, origin, revision = evolution._versioned_base(s, actor, pid, selection, key)
        target = evolution._target(s, actor, pid, base, origin, rid, evolution._version(base, revision))
        aligned = inspect_citations(evolution, s, actor, pid, base, origin, target)
        if any(item.hidden for item in aligned.values()):
            raise DomainError("VKS_FORBIDDEN", "目标版本包含不可读取的图谱依据", 403)
        # Keep unresolved references at their authorized origin in the draft only.
        # The write path always validates the full proposal against the new snapshot.
        pending = {k: item for k, item in aligned.items() if item.current is None}
        graph, _ = evolution._reanchor(
            s, actor, pid, base, origin, target, aligned, repaired=pending.values(), manual_preview=True,
        )
        visible = graph.model_copy(update={"evidence": [e for e in graph.evidence if e.key not in pending]})
        self._validate_links(s, actor, pid, target, visible, existing=True, selection=selection)
        result = self._context(pid, key, target, graph)
        tree, root = active or (None, None)
        ref = tree.find(pid, root, "graphs", key) if tree else None
        if not ref or tree.record(ref)["revision_id"] != str(revision):
            result.write_conflict = "工作区图谱已变化，请保存当前工作区为新快照，用新 release_id 重新读取并合并修改。"
            if writing:
                raise DomainError("VKS_VERSION_CONFLICT", result.write_conflict, 412)
        result.pending_evidence = {k: item.candidate for k, item in pending.items()}
        if result.write_conflict:
            result.save_blockers.append(result.write_conflict)
        if pending:
            result.save_blockers.append(
                f"有 {len(pending)} 条旧引用需逐项核对。请先处理 pending_evidence 所有键，"
                "按原文替换整条证据或撤回对应内容，再提交图谱。"
            )
        return target, result

    def _read(self, s, actor, pid, key, release_id, *, writing=False):
        target, result = self._draft(s, actor, pid, key, release_id, writing=writing)
        return target, self._with_version(s, pid, key, result)

    def _with_version(self, s, pid, key, result):
        from .graph_gap_materials import version
        from .versioning.models import ProjectCommit, ProjectHead
        from .versioning.state_tree import StateTree

        if head := s.get(ProjectHead, pid):
            root = s.get(ProjectCommit, head.head_commit_id).root_hash
            tree = StateTree.for_read(self.generator.service.objects, s)
            if ref := tree.find(pid, root, "graphs", key):
                result.graph_version = version(result.graph_version, tree.record(ref))
        return result

    def _draft(self, s, actor, pid, key, release_id, *, writing=False):
        self.generator.service.require(s, actor, pid, "knowledge:edit")
        rid = str(release_id)
        selection = self.graphs._selected_graphs(s, actor, pid, rid, None)
        if selection:
            tree, root = selection
            if tree.find(pid, root, "graphs", key):
                # Subsequent edits based on this very snapshot use its working revision.
                # A different source may only be migrated from the pinned revision.
                active, proposal = self.generator._workspace_proposal(s, pid, rid, key)
                return self._snapshot(
                    s, actor, pid, key, rid, active if proposal else selection, active, writing=writing,
                )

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

    def _checked(self, s, actor, pid, key, result, *, live=None):
        from .business_graph_overview import workspace_checks

        checks = workspace_checks(self.graphs, s, actor, pid, str(result.release_id), {key}, live=live)
        result.workspace_check = checks.get(key)
        return result

    def read(self, actor, pid, key, release_id):
        with self.graphs.reading.db() as s:
            return self.read_in_session(s, actor, pid, key, release_id)

    def read_in_session(self, s, actor, pid, key, release_id, *, live=None):
        from .graph_read_facts import read_facts

        with read_facts(s, pid, actor=actor):
            _, result = self._read(s, actor, pid, key, release_id)
            return self._checked(s, actor, pid, key, result, live=live)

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
            recorded = load_graph_file(history, StoredGraphProposal, archive=True)
            if recorded is None or recorded.graph != proposal.graph:
                raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "无法读取已保留的图谱修订", 503)
        else:
            self.generator._save_file(history, proposal, create_only=True)

    def save(self, actor, pid, key, form):
        return self.save_with_replay(actor, pid, key, form)[0]

    def save_with_replay(self, actor, pid, key, form):
        from .integration_sync import bind_write_target

        bind_write_target(form.release_id)
        with self.generator._write_session(pid) as s:
            return self.save_in_session(s, actor, pid, key, form)

    def save_in_session(self, s, actor, pid, key, form):
        """Allow an authorized caller to commit a dependent intent with the graph write."""
        target, current = self._read(s, actor, pid, key, form.release_id, writing=True)
        payload = {"key": key, **form.model_dump(mode="json", exclude_none=True)}
        fingerprint = sha(canonical(payload))
        saved = None

        def write():
            nonlocal saved
            if form.patch is not None and current.graph_version != form.base_graph_version:
                raise DomainError("VKS_VERSION_CONFLICT", "图谱已更新，请重新读取后合并增量", 412)
            identities = None
            if form.patch and form.patch.gap_edits:
                from .business_graph_generation import track_gaps

                active, _ = self.generator._workspace_proposal(s, pid, str(form.release_id), key)
                if active and current.graph:
                    tree, root = active
                    ref = tree.find(pid, root, "graphs", key)
                    if ref:
                        identities = track_gaps(current.graph, current.graph, tree.record(ref))
            graph = form.patch.apply(current.graph, identities=identities) if form.patch is not None else form.graph
            saved = self._write(s, actor, pid, key, target, current, form, graph, identities)
            return {"graph_version": saved.graph_version}

        # Keep only a digest in the transaction. Never replay an old graph across permission changes.
        receipt = self.generator.service.idem(s, actor, pid, "graph.authoring", fingerprint, payload, write)
        replay = saved is None
        if replay:
            if current.graph_version != receipt["graph_version"]:
                raise DomainError("VKS_VERSION_CONFLICT", "本次保存已成功，图谱随后发生变化，请重新读取", 412)
            saved = self._checked(s, actor, pid, key, current)
        if form.patch is not None:
            return GraphPatchReceipt(
                graph_key=key, release_id=form.release_id, graph_version=saved.graph_version,
                workspace_check=saved.workspace_check, evidence_count=len(saved.graph.evidence),
            ), replay
        return saved, replay

    def _write(self, s, actor, pid, key, target, current, form, graph, identities=None):
        self._validate_identity(pid, key, current, graph)
        active, proposal = self.generator._workspace_proposal(s, pid, target.release.id, key)
        manual = form.patch and form.patch.maintenance
        if not manual:
            from .graph_reading import check_new_notes
            check_new_notes(graph.steps, current.graph.steps if current.graph else ())
        if manual:
            require(active and proposal, "请在当前工作区维护图谱")
        if current.graph and not identities and not manual:
            separate_progress(current.graph, graph)
        if current.graph == graph and not current.pending_evidence and (not active or proposal):
            return self._checked(s, actor, pid, key, current)
        if form.base_graph_version != current.graph_version:
            raise DomainError("VKS_VERSION_CONFLICT", "图谱已更新，请先读取当前图谱再写入", 412)
        if current.pending_evidence and current.graph:
            previous = {e.key: e for e in current.graph.evidence}
            unresolved = [e.key for e in graph.evidence if e.key in current.pending_evidence and e == previous[e.key]]
            if unresolved:
                raise DomainError("VKS_INVALID_EVIDENCE",
                                  f"仍有 {len(unresolved)} 条旧引用未处理，请核对 pending_evidence 并替换或撤回。",
                                  422, {"evidence_keys": unresolved})
        self._validate_links(s, actor, pid, target, graph, selection=active)
        result = self._context(pid, key, target, graph)
        proposal = self._proposal(actor, target, graph)
        from .versioning.models import ProjectHead
        if s.get(ProjectHead, pid) is None:
            self._preserve_history(result, proposal)
        mapping = None
        if identities:
            from .business_graphs import graph_gap_key

            # This patch cannot add/remove/reorder rows. Bind their new keys to the verified base IDs.
            mapping = {graph_gap_key(key, new): identities[graph_gap_key(key, old)]
                       for old, new in zip(current.graph.gaps, graph.gaps, strict=True)}
            if len(mapping) != len(graph.gaps):
                raise DomainError("VKS_INVALID_INPUT", "编辑后存在完全重复的问题", 422)
        self.generator._publish(pid, target, [proposal], session=s, actor=actor, gap_identities=mapping, manual=bool(manual))
        return self._checked(s, actor, pid, key, self._with_version(s, pid, key, result))


class CaptionPreview(GraphRecord):
    release_id: UUID
    base_graph_version: GraphDigest
    scene: GraphKey
    kind: Literal["effect", "impact"]
    key: GraphKey
    instruction: GraphText


def preview_caption(authoring, actor, pid, key, form):
    from .graph_digest import generate, materials, gap_model_config
    from .graph_maintenance import find

    context = authoring.read(actor, pid, key, form.release_id)
    graph = context.graph
    require(graph and context.graph_version == form.base_graph_version, "图谱已变化，请重新打开")
    scene = find(graph.scenarios, form.scene)
    if form.kind == "impact":
        row = find(graph.impacts, form.key)
        require(row.scenario_key == scene.key, "下游影响不属于此场景")
        step = find(graph.steps, row.source_step_key)
        subject = f"下游影响 · {row.label} · {row.target_label} · {row.status}"
    else:
        row = find(graph.effects, form.key)
        require(row.step_key in scene.step_keys, "数据变化不属于此场景")
        step = find(graph.steps, row.step_key)
        subject = f"数据变化 · {row.operation} · {find(graph.data_objects, row.object_key).label}"
    require(not set(row.evidence_keys).intersection(context.pending_evidence), "请先更新本节点失效的依据")
    service = authoring.generator.service
    config = gap_model_config(service, actor, pid)
    with service.db() as db:
        material = materials(db, pid, graph, config)
    # Restrict both passes to this relation's own sources, never the whole upstream step.
    target = step.model_copy(update={"label": step.label + " · " + subject,
                                     "evidence_keys": row.evidence_keys, "knowledge": []})
    from types import SimpleNamespace
    scope = SimpleNamespace(label=scene.label, steps=[target])
    facts = generate(service, actor, pid, scope, [target], config, material,
                     focus=form.instruction)[step.key]
    if not facts:
        raise DomainError("VKS_INVALID_EVIDENCE", "没有足够的原文支持微调，已保留原说明", 422)
    require(sum(len(f["fact"]) + 1 for f in facts) <= 2001, "建议过长，请精简调整要求")
    require(authoring.read(actor, pid, key, form.release_id).graph_version == context.graph_version,
            "生成期间图谱已更新，请重新打开")
    return {"facts": facts}


def install_graph_authoring(app, graphs, actor, envelope):
    from .graph_governance import NodeEdit, manage
    from .graph_gap_review import install_review

    authoring = GraphAuthoring(graphs)
    install_review(app, authoring, envelope, actor)
    endpoint = "/api/v3/projects/{pid}/business-graphs/{graph_key}/authoring"
    ActorDep = Annotated[Actor, Depends(actor)]

    @app.post(endpoint + "/nodes", response_model=PrototypeEnvelope[dict])
    def manage_graph_nodes(pid: UUID, graph_key: GraphKey, form: NodeEdit, request: Request, a: ActorDep):
        return envelope(request, manage(authoring, a, str(pid), graph_key, form))

    @app.get(endpoint, response_model=PrototypeEnvelope[GraphAuthoringContext])
    def get_business_graph_authoring(
        pid: UUID, graph_key: GraphKey, release_id: UUID, request: Request, a: ActorDep,
    ):
        return envelope(request, authoring.read(a, str(pid), graph_key, release_id))

    @app.post(endpoint + "/caption-preview", response_model=PrototypeEnvelope[dict])
    def caption_preview(pid: UUID, graph_key: GraphKey, form: CaptionPreview, request: Request, a: ActorDep):
        from .chatgpt_plan import studio_plan

        with studio_plan(graphs.links.service, request, a, str(pid)):
            return envelope(request, preview_caption(authoring, a, str(pid), graph_key, form))

    @app.put(endpoint, response_model=PrototypeEnvelope[GraphAuthoringContext | GraphPatchReceipt])
    def save_business_graph(
        pid: UUID, graph_key: GraphKey, form: GraphAuthoringSave, request: Request, a: ActorDep,
    ):
        return envelope(request, authoring.save(a, str(pid), graph_key, form))
