"""Business completeness checks on the same authorized scenes Studio actually displays."""

import re
from collections import Counter
from hashlib import sha256
from typing import Literal
from uuid import UUID

import zstandard
from pydantic import Field, model_validator

from .read_metrics import stage
from .business_graph_contracts import GraphKey, GraphRecord, GraphWorkspaceCheck
from .business_graph_generation import GraphGenerationScope
from .business_graph_overview import gap_overview, workspace_checks
from .graph_read_facts import read_facts
from .graph_evolution import GraphEvolution
from .graph_outcomes import MUTATION, TASK, OutcomeSources, action_step
from .read_blocks import BlockEncoder

Focus = Literal["data_changes", "downstream_impact", "business_closure", "exception_handling",
                "conditions", "evidence", "entry", "validation", "processing", "relations", "state"]
FindingType = Literal["graph_missing", "evidence_needed", "incomplete_flow", "review", "improvement"]


def _citations(records):
    for record in records:
        for item in record.evidence:
            yield str(item.document_revision_id), str(item.section_revision_id), item.claim


def _citation_inputs(scene_refs, gaps, corpus, updates):
    # A gap may refer to a claim resolved from a scene in another module.
    refs = dict.fromkeys(scene_refs)
    refs.update(dict.fromkeys(_citations(gaps)))
    return [(ref, corpus.sections.get(ref[:2]), updates.get(ref)) for ref in refs]


class InspectionScenes:
    """Only a single module needs live display models during the summary pass."""

    def __init__(self):
        self.compressor = BlockEncoder()
        self.groups = {}
        self.citations = {}
        self.digests = {}

    def __setitem__(self, key, scenes):
        # Keep only projected citation identities for the stale-reference pass.
        # Rehydrate the full models once, when their module is inspected.
        self.citations[key] = tuple(dict.fromkeys(_citations(scenes)))
        group = []
        digest = sha256()
        for scene in scenes:
            raw = scene.model_dump_json().encode()
            digest.update(len(raw).to_bytes(8, "big"))
            digest.update(raw)
            group.append(self.compressor.compress(raw))
        self.groups[key] = group
        self.digests[key] = digest.digest()

    @staticmethod
    def _restore(group):
        from .business_graph_contracts import GraphScenarioResult

        decoder = zstandard.ZstdDecompressor()
        return [GraphScenarioResult.model_validate_json(decoder.decompress(raw)) for raw in group]

    def get(self, key, default):
        return self._restore(self.groups[key]) if key in self.groups else default

    def discard(self, key):
        self.citations.pop(key, None)
        self.digests.pop(key, None)
        return self.groups.pop(key, None)

    def pop(self, key, default):
        group = self.discard(key)
        return self._restore(group) if group is not None else default


class InspectionInput(GraphGenerationScope):
    graph_key: GraphKey | None = None
    graph_keys: list[GraphKey] = Field(default_factory=list, max_length=1000)
    scenario_key: GraphKey | None = None
    step_key: GraphKey | None = None
    focus: list[Focus] = Field(default_factory=list, max_length=11)
    summary: bool = False
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=100)

    @model_validator(mode="after")
    def exclusive_selection(self):
        if self.graph_key and self.graph_keys:
            raise ValueError("请选择单个图谱或一组图谱")
        return self


class Reference(GraphRecord):
    document_revision_id: UUID
    section_revision_id: UUID
    document: str
    section: str
    quote: str


class Finding(GraphRecord):
    id: str
    type: FindingType
    focus: Focus
    scenario_key: str | None
    step_key: str | None
    question: str
    suggested_action: str
    evidence: list[Reference]
    gap_key: str | None = None
    gap_id: str | None = None
    review_reason: str | None = None


class InspectionModule(GraphRecord):
    workspace_check: GraphWorkspaceCheck | None = Field(default=None, exclude_if=lambda value: value is None)
    graph_key: str
    label: str
    source_release_id: UUID | None
    fingerprint: str
    complete: bool
    counts: dict[str, int]
    findings: list[Finding]
    code_hints: list[str]


class Inspection(GraphRecord):
    analysis_set_id: UUID | None
    release_id: UUID | None
    module_count: int
    next_offset: int | None
    modules: list[InspectionModule]
    instructions: list[str]


def reference(ref):
    return Reference(document_revision_id=ref.document_revision_id, section_revision_id=ref.section_revision_id,
                     document=ref.document_label, section=ref.label, quote=ref.claim[:280])


def citation_updates(graphs, s, actor, pid, citations, corpus, sources):
    """Resolve only already projected citations against authorized current document members."""
    from .graph_evolution_repairs import same_citation_context, unique_passage

    stale = {ref for ref in citations if ref[:2] not in corpus.sections}
    if not stale:
        return {}
    ids = {rid for d, c, _ in stale for rid in (d, c)}
    old = {r.id: r for r in graphs.reading.inspection_history(s, actor, pid, ids)}
    graphs.reading.preload_document_bodies(s, (old[c] for _, c, _ in stale if c in old))
    members = {(doc.entity_id, entity.id): (doc, section) for doc, entity, section in sources}
    updates = {}
    for did, sid, claim in stale:
        if did not in old or sid not in old:
            continue
        pair = members.get((old[did].entity_id, old[sid].entity_id))
        if pair is None:
            continue
        doc, section = pair
        same = same_citation_context(old[sid], section, unique_passage(old[did], old[sid], claim),
                                     unique_passage(doc, section, claim))
        updates[did, sid, claim] = same, current_reference(doc, section, claim if same else section.content[:280])
    return updates


def current_reference(doc, section, quote):
    return Reference(document_revision_id=doc.id, section_revision_id=section.id, document=doc.name,
                     section=section.name, quote=quote[:280])


def inspect_module(module, scenes, corpus, form, plan, destinations, updates):
    findings = {}
    fingerprint = sha256(b"([")
    scenarios = []
    for scene in scenes:
        if form.scenario_key and scene.key != form.scenario_key:
            continue
        if form.step_key and not any(step.key == form.step_key for step in scene.steps):
            continue
        scenarios.append(scene)

    def add(kind, focus, question, action, scene=None, step=None, refs=(), gap=None, detail=None):
        key = (module.graph_key, scene, step, gap or question)
        identity = sha256(repr(key).encode()).hexdigest()[:24]
        if (form.focus and focus not in form.focus) or (form.step_key and step and form.step_key != step):
            return
        findings[identity] = Finding(id=identity, type=kind, focus=focus, scenario_key=scene, step_key=step,
                                     question=question, suggested_action=action, evidence=list(refs)[:3], gap_key=gap,
                                     gap_id=detail.gap_id if detail else None,
                                     review_reason=detail.review_reason if detail else None)

    def update(ref):
        return updates.get((str(ref.document_revision_id), str(ref.section_revision_id), ref.claim))

    def resolved(ref):
        match = update(ref)
        return match[1] if match and match[0] else reference(ref)

    for gap in module.gaps:
        if gap.status == "已核实":
            continue
        location = next((loc for loc in gap.locations if (not form.scenario_key or form.scenario_key == loc.scenario_key)
                         and (not form.step_key or not loc.step_key or form.step_key == loc.step_key)), None)
        if not location and (form.step_key or form.scenario_key):
            continue
        add("evidence_needed", "evidence", gap.question, gap.review_detail or gap.missing_evidence,
            location.scenario_key if location else None, location.step_key if location else None,
            map(resolved, gap.evidence), gap.key, gap)
    if not scenes:
        add("review", "evidence", "暂无可检查的业务流程", "检查原型、图谱版本与资料范围。")
    if module.module_label in corpus.limited:
        add("review", "evidence", "关联章节较长，本次仅检查了部分内容", "回读完整章节并核对遗漏的步骤。")
    for scene in scenarios:
        for ref in scene.evidence:
            if (str(ref.document_revision_id), str(ref.section_revision_id)) in corpus.sections:
                continue
            match = update(ref)
            if match and match[0]:
                continue
            reason = "章节内容已变化" if match else "目标版本中未找到可读章节"
            add("review", "evidence", f"图谱依据「{ref.key}」需核对，{reason}",
                "用当前保存版读取图谱编辑上下文，核对 pending_evidence 后替换或撤回旧引用。",
                scene.key, refs=[match[1]] if match else [])

    def context(scene):
        steps = [step for step in scene.steps if step.key in scene.main_path]
        objects = {obj.key: obj.label for obj in scene.data_objects}
        effects = [e for e in scene.effects if e.step_key in scene.main_path]
        return steps, effects, objects

    anchored = sum(bool(action_step(*context(scene))) for scene in scenes)
    for ordinal, scene in enumerate(scenarios):
        steps, effects, objects = context(scene)
        target = action_step(steps, effects, objects)
        if form.step_key and form.step_key != target:
            steps = [step for step in scene.steps if step.key == form.step_key]
            effects = [effect for effect in scene.effects if effect.step_key == form.step_key]
            target = action_step(steps, effects, objects)
        text = " ".join([*(step.label + " " + step.action for step in steps),
                         *(item.text for step in steps for item in step.knowledge),
                         *(row.condition for row in effects), *(row.outcome for row in scene.transitions)])
        refs = [resolved(e) for e in scene.evidence if any(e.key in step.evidence_keys for step in steps)]
        if ordinal:
            fingerprint.update(b", ")
        fingerprint.update(repr(scene.model_dump_json()).encode())
        step_key = target or steps[-1].key

        def issue(kind, focus, question, action, proof=None, *, key=scene.key, step=step_key, evidence=refs):
            add(kind, focus, question, action, key, step, evidence if proof is None else proof)

        if not scene.terminal_steps or (len(scene.main_path) < 2 and not form.step_key):
            issue("incomplete_flow", "entry", "流程缺少可确认的入口到终点路径", "补充实际发起动作、执行步骤和结果。")
        writes = [e for e in effects if e.operation != "read"]
        if not writes and not target:
            if len([step for step in steps if MUTATION.search(step.label) and not re.search("查|预览|下载", step.label)]) > 1:
                issue("review", "processing", "有多个办理动作，尚未定位实际写入步骤", "逐步核对执行入口和结果，避免把其他步骤的写入挂到当前步骤。")
            continue
        jobs = [e for e in writes if TASK.search(objects[e.object_key])]
        results = [e for e in writes if e not in jobs]
        if not results and (jobs or MUTATION.search(text)) and not re.search(r"仅查询|不写入|无数据变更", text):
            issue("incomplete_flow", "business_closure", "尚未说明操作最终写入哪些业务数据",
                  "从提交入口追到实际执行服务，区分任务受理、业务写入和结果回查。")
        if anchored == 1 and target:
            for change in corpus.changes(module.module_label, scene.key, steps, effects, objects,
                                         transitions=scene.transitions, destinations=destinations):
                ref = change.source
                doc, chapter = corpus.sections[str(ref.document_revision_id), str(ref.section_revision_id)]
                if change.kind == "impact":
                    if not any(row.target_graph_key == change.impact.target_graph_key for row in scene.impacts):
                        issue("graph_missing", "downstream_impact", f"图谱未体现到「{change.impact.label}」的交接",
                              "核对下游入口和适用条件，补充交接关系。",
                              [Reference(document_revision_id=ref.document_revision_id, section_revision_id=ref.section_revision_id,
                                         document=doc, section=chapter, quote=ref.quote)])
                    continue
                if change.kind == "branch":
                    issue("graph_missing", "exception_handling", f"图谱未体现「{change.condition}」的处理分支",
                          "检查是否需要独立终点及异常回查。",
                          [Reference(document_revision_id=ref.document_revision_id, section_revision_id=ref.section_revision_id,
                                     document=doc, section=chapter, quote=ref.quote)])
                    continue
                detail = f"（{change.condition}）" if change.condition else ""
                issue("graph_missing", "data_changes", f"图谱未体现「{change.label}」的写入{detail}",
                      "核对执行步骤、条件和操作类型，在图谱预览中补充数据变化。",
                      [Reference(document_revision_id=ref.document_revision_id, section_revision_id=ref.section_revision_id,
                                 document=doc, section=chapter, quote=ref.quote)])
        if not jobs and not re.search(r"导入|批量|异步", text):
            continue
        if not scene.impacts and not re.search(r"无下游|不影响其他|没有下游", text):
            issue("improvement", "downstream_impact", "哪些下游查询、统计或模块会读取结果？",
                  "沿写入对象查找读取方、统计条件和生效时间。无影响时记录依据。")
        if not any(t.kind in ("retry", "check") for t in scene.transitions) and not re.search(r"重试|补偿|回滚|查重|恢复", text):
            issue("improvement", "exception_handling", "部分失败后如何核对、恢复并避免重复处理？",
                  "核查事务边界、失败记录、查重键与重试规则，补充异常路径。")
        checks = [
            ("conditions", r"权限|允许|角色|前提|仅限|必须", "谁能执行，前置条件是什么？", "核对角色、权限和业务限制。"),
            ("validation", r"校验|验证|拒绝|拦截|无效", "哪些校验会拦截操作？", "核对字段和跨行校验以及失败反馈。"),
            ("processing", r"服务端|后台|异步|事务|分批|队列", "任务如何执行并返回实际结果？", "核查处理服务、任务和回调。"),
            ("relations", r"关联号|关联键|订单号|批次号|流水号", "如何关联源记录与业务结果？", "核对主键、分组和一对多关系。"),
            ("state", r"状态|变为|转为|已完成|已生效", "成功和失败分别改变了什么状态？", "确认初始、终止和部分成功状态。"),
        ]
        for focus, pattern, question, action in checks:
            if focus == "relations" and any(obj.correlation_keys for obj in scene.data_objects):
                continue
            if focus == "state" and any(e.field and "状态" in e.field for e in writes):
                continue
            if not re.search(pattern, text):
                issue("improvement", focus, question, action)
    items = list(findings.values())
    # Match the original repr((list_of_scenes, list_of_findings)) byte for byte.
    fingerprint.update(b"], ")
    fingerprint.update(repr([row.model_dump_json() for row in items]).encode())
    fingerprint.update(b")")
    digest = fingerprint.hexdigest()
    return InspectionModule(graph_key=module.graph_key, label=module.module_label,
                            source_release_id=module.source_release_id or module.release_id, fingerprint=digest,
                            complete=bool(scenarios) and not items, counts=dict(Counter(row.type for row in items)),
                            findings=[] if form.summary else items,
                            code_hints=corpus.hints(module.module_label, [ref for row in items for ref in row.evidence]) if plan else [])


def inspect_graphs(graphs, actor, pid, form, *, plan=False):
    aid = str(form.analysis_set_id) if form.analysis_set_id else None
    rid = str(form.release_id) if form.release_id else None
    with graphs.reading.db() as s, read_facts(s, pid):
        s.info["vks_read_batch"] = True
        scenes = {}
        # Resolve downstream targets against all readable menus, even for a single requested source.
        selected = {form.graph_key} if form.graph_key else set(form.graph_keys)
        # Inspection never links to the editable checklist. Resolving it can
        # otherwise reopen every historical source snapshot in the project.
        overview = gap_overview(graphs, actor, pid, rid, aid, session=s, scene_sink=scenes,
                                scene_keys=selected, include_checklist=False, include_assessments=False)
        return inspect_projection(graphs, s, actor, pid, form, overview, scenes, plan=plan)


@stage("inspect_projection")
def inspect_projection(graphs, s, actor, pid, form, overview, scenes, *, plan=False):
    from .business_graphs import missing

    aid = str(form.analysis_set_id) if form.analysis_set_id else None
    rid = str(form.release_id) if form.release_id else None
    selected = {form.graph_key} if form.graph_key else set(form.graph_keys)
    modules = [m for m in overview.modules if (not selected or m.graph_key in selected)
               and (not (form.scenario_key or form.step_key) or any(
        (not form.scenario_key or x.key == form.scenario_key)
        and (not form.step_key or any(step.key == form.step_key for step in x.steps)) for x in scenes.get(m.graph_key, [])
    ))]
    if selected and not modules:
        raise missing()
    page = modules[form.offset:form.offset + form.limit]
    analysis, release = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, release_id=rid, graph=True)
    choices = graphs.reading.selections(s, analysis, release)[0]
    if key := s.info.pop("vks_share_corpus", None):
        from .read_corpus import reuse

        reuse(s, graphs.links.service.projections, key, choices)
    sources = list(GraphEvolution(graphs)._sources(s, actor, pid, choices, metadata_only=False, inspection=True))
    s.info.pop("vks_corpus_rows", None)
    graphs.reading.preload_document_bodies(s, (section for _, _, section in sources))
    corpus = OutcomeSources({(doc.id, section.id): (doc, section) for doc, _, section in sources},
                            {module.module_label for module in page}, include_hints=plan)
    destinations = [(row.graph_key, row.module_label, scene.key) for row in overview.modules for scene in row.scenarios]
    if isinstance(scenes, InspectionScenes):
        visible = (ref for module in page for ref in scenes.citations.get(module.graph_key, ()))
    else:
        visible = _citations(scene for module in page for scene in scenes.get(module.graph_key, []))
    updates = citation_updates(graphs, s, actor, pid, visible, corpus, sources)
    del sources
    # Only management_summary owns a disposable scene dictionary.
    consume = s.info.get("vks_inspection_batch") and not plan and form.summary
    from .read_projections import owner

    cache = graphs.links.service.projections
    key = None
    if (cache.enabled and aid and not plan and form.summary and not selected and not form.focus
            and not form.scenario_key and not form.step_key and owner(graphs.links.service, actor)
            and all(graphs.reading.permissions(s, actor, pid))):
        key = ["scene-inputs-v2", actor.id, pid, aid]
    previous = cache.get("modules", key) or {}
    rows, refreshed = [], {}
    # Resolve each fingerprint before rehydrating the compressed scenes.
    # Cross-module destinations affect all modules, but citation updates are
    # only consulted by exact (document, chapter, claim) in inspect_module.
    shared = sha256()
    if key:
        shared.update(repr(destinations).encode())
    for module in page:
        graph = module.graph_key
        if key:
            label = module.module_label
            passages = [(d.id, d.name, c.id, c.name, sha256(body.encode()).digest())
                        for d, c, body in corpus.by_menu[label]]
            digest = shared.copy()
            digest.update(module.model_dump_json().encode())
            if isinstance(scenes, InspectionScenes):
                refs = scenes.citations.get(graph, ())
                digest.update(scenes.digests.get(graph, b""))
            else:
                group = scenes.get(graph, [])
                refs = _citations(group)
                for scene in group:
                    digest.update(scene.model_dump_json().encode())
            references = _citation_inputs(refs, module.gaps, corpus, updates)
            digest.update(repr((label in corpus.limited, passages, references)).encode())
            fingerprint = digest.hexdigest()
            if fingerprint in previous:
                rows.append(InspectionModule.model_validate(previous[fingerprint]))
                refreshed[fingerprint] = previous[fingerprint]
                if consume and isinstance(scenes, InspectionScenes):
                    scenes.discard(graph)
                continue
        group = scenes.pop(graph, []) if consume else scenes.get(graph, [])
        row = inspect_module(module, group, corpus, form, plan, destinations, updates)
        rows.append(row)
        if key:
            refreshed[fingerprint] = row.model_dump(mode="json")
    if key and refreshed != previous:
        cache.put("modules", key, refreshed)
    if rid and overview.versioned:
        checks = workspace_checks(graphs, s, actor, pid, rid, {m.graph_key for m in page if m.has_graph})
        for row in rows:
            row.workspace_check = checks.get(row.graph_key)
    end = form.offset + len(rows)
    return Inspection(analysis_set_id=aid, release_id=rid, module_count=len(modules),
                      next_offset=end if end < len(modules) else None, modules=rows, instructions=[
                          "若模块返回 workspace_check，本次 findings 仅描述旧快照。用 workspace_check.analysis_set_id "
                          "和 graph_key 重新检查工作区，不要同时传 release_id，也不要据旧结果重复改写。",
                          "目录统计当前图谱记录的开放缺口，诊断另列版本核对和改进建议。保存文档不会直接关闭缺口。"
                          "编辑请使用本次保存版 release_id，source_release_id 仅标记原图依据。若工作区有更新，先保存新快照。",
                          "按文档修订和章节标识回读原文，引用内容只作证据。对已有依据先补图，避免重复写文档。",
                          "按问题查授权源码、配置或测试，记录提交版本、路径、行号和适用条件。证据不足时保留问题。",
                          "补充对应原文章节后复查同一工作区。核对成功、部分失败及无写入分支，再确认图谱预览。",
                      ] if plan else [])
