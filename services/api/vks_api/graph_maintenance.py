"""Presentation overrides and bounded changes to a single graph revision."""
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import ValidationError

from .business_graph_append import scene_label
from .business_graph_contracts import BusinessGraphInput, GraphKey, GraphLabel, GraphRecord, GraphText, Lettering
from .service import DomainError


def require(ok, message):
    if not ok:
        raise DomainError("VKS_STATE_CONFLICT", message, 409)


def find(rows, key):
    row = next((row for row in rows if row.key == key), None)
    require(row is not None, "调整目标已变化，请重新打开图谱")
    return row


def signature(label):
    return sha256(scene_label(label).encode()).hexdigest()


def detach(graph, scene, *, replacing=False):
    """Remove only members owned exclusively by this scene, never source documents."""
    others = [s for s in graph.scenarios if s.key != scene.key]
    require(others or replacing, "请保留至少一个场景")
    steps = set(scene.step_keys).difference(*(s.step_keys for s in others))
    links = set(scene.transition_keys).difference(*(s.transition_keys for s in others))
    effects = {row.key for row in graph.effects if row.step_key in steps}
    impacts = {row.key for row in graph.impacts if row.scenario_key == scene.key}
    removed = steps | links | effects | impacts
    if not replacing:
        removed.add(scene.key)
    graph.scenarios = others
    graph.steps = [row for row in graph.steps if row.key not in steps]
    graph.transitions = [row for row in graph.transitions if row.key not in links]
    graph.effects = [row for row in graph.effects if row.key not in effects]
    graph.impacts = [row for row in graph.impacts if row.key not in impacts]
    graph.gaps = [row for row in graph.gaps if row.target_key not in removed]
    return removed


class Maintenance(GraphRecord):
    # Distinguish applying the same words again after an explicit restore from retrying a lost response.
    operation_id: UUID
    kind: Literal["text", "restore", "default", "delete"]
    scene: GraphKey
    step: GraphKey | None = None
    effect: GraphKey | None = None
    impact: GraphKey | None = None
    label: GraphLabel | None = None
    action: GraphText | None = None
    successor: GraphKey | None = None

    def apply(self, base):
        graph = base.model_copy(deep=True)
        scene = find(graph.scenarios, self.scene)
        key, source = "@", scene
        if self.impact:
            key, source = "!" + self.impact, find(graph.impacts, self.impact)
            require(not self.step and not self.effect and source.scenario_key == scene.key
                    and self.kind in ("text", "restore"), "下游影响不属于此场景")
        elif self.effect:
            change = find(graph.effects, self.effect)
            require(not self.step and change.step_key in scene.step_keys and self.kind in ("text", "restore"),
                    "数据变化不属于此场景")
            key, source = "#" + self.effect, find(graph.data_objects, change.object_key)
        elif self.step:
            key, source = self.step, find(graph.steps, self.step)
            require(self.step in scene.step_keys and self.kind in ("text", "restore"), "节点不属于此场景")
        if self.kind == "default":
            graph.default_scenario_key = self.scene
        elif self.kind == "delete":
            if graph.default_scenario_key == scene.key:
                require(self.successor and self.successor != scene.key, "请指定新的默认场景")
                graph.default_scenario_key = find(graph.scenarios, self.successor).key
            detach(graph, scene)
            graph.lettering.pop(scene.key, None)
            graph.dismissed[scene.key] = signature(scene.label)
        else:
            fields = graph.lettering.setdefault(scene.key, {})
            if self.kind == "restore":
                fields.pop(key, None)
            else:
                label = (self.label or "").strip()
                action = (self.action or "").strip()
                require(label and (not self.step or action), "请填写名称和节点说明")
                if key == "@":
                    require(not action, "场景只能微调名称")
                    require(all(s.key == scene.key or scene_label(graph.shown(s).label) != scene_label(label)
                                for s in graph.scenarios), "已有同名场景")
                if self.step and action == source.action:
                    action = ""
                fields[key] = Lettering(label=label if label != source.label else None, action=action or None)
                if not fields[key].label and not fields[key].action:
                    fields.pop(key)
            if not fields:
                graph.lettering.pop(scene.key, None)
        return validate(graph)


def validate(graph):
    try:
        return BusinessGraphInput.model_validate(graph.model_dump())
    except ValidationError:
        raise DomainError("VKS_INVALID_INPUT", "调整后的场景存在无效引用或超过图谱容量", 422) from None


def protect(before, after):
    require(before.lettering == after.lettering and before.dismissed == after.dismissed,
            "请先处理手动文字或已移除场景，不能直接覆盖")
    # An unchanged key alone does not establish that an override still describes the same action.
    for scene_key, changes in before.lettering.items():
        for key in changes:
            if key.startswith(("#", "!")):
                a, b = (find(g.effects if key.startswith("#") else g.impacts, key[1:]) for g in (before, after))
                same = a.model_copy(update={"evidence_keys": []}) == b.model_copy(update={"evidence_keys": []})
            elif key == "@":
                a, b = (find(g.scenarios, scene_key) for g in (before, after))
                same = (a.label, a.applicability, a.start_step) == (b.label, b.applicability, b.start_step)
            else:
                a, b = (find(g.steps, key) for g in (before, after))
                same = (a.module_key, a.label, a.action) == (b.module_key, b.label, b.action)
            require(same, "调整会改变已微调文字对应的业务内容，请保留原含义或先恢复自动生成内容")
    old = {s.key for s in before.scenarios}
    for scene in after.scenarios:
        if scene.key not in old:
            require(scene.key not in before.dismissed and signature(scene.label) not in before.dismissed.values(),
                    "此场景已由用户移除，无法自动添加")


def check_inbound(service, session, pid, tree, root, key, removed):
    if not removed:
        return
    from .versioning.graphs import graph_revision

    for other, record in tree.records(pid, root, "graphs"):
        if other != key:
            graph = graph_revision(service, session, pid, record).graph
            require(not any(i.target_graph_key == key and i.target_scenario_key in removed for i in graph.impacts),
                    "其他图谱仍引用该场景，请先调整关联")


def focus(base, form):
    scene = find(base.scenarios, form.scene_key)
    if form.node_key:
        require(form.node_key in scene.step_keys, "节点不属于当前场景")
        require(sum(form.node_key in s.step_keys for s in base.scenarios) == 1,
                "此节点由多个场景共用，请使用仅限当前场景的文字微调，或调整整个场景")
    return scene


def display_title(value):
    """Ignore only layout whitespace and terminal full stops, never question marks or rule text."""
    return " ".join(value.split()).rstrip("。．.").rstrip()


def adjust(base, draft, form, namespace):
    from .business_graph_append import append_scenarios

    scene = focus(base, form)
    require(len(draft.scenarios) == 1, "定向调整只能生成一个场景")
    require(draft.scenarios[0].key == scene.key, "模型未保留指定场景编号，请重新生成")
    graph = base.model_copy(deep=True)
    if form.node_key:
        require(len(draft.steps) == 1 and not any((draft.effects, draft.transitions, draft.data_objects, draft.gaps)),
                "节点调整不能修改流程结构或资料缺口，请缩小调整范围")
        current = find(graph.steps, form.node_key)
        source = draft.steps[0]
        require(source.key == current.key, "模型未返回指定节点，请重新调整")
        refs = {}
        for i, row in enumerate(draft.evidence):
            existing = next((e.key for e in graph.evidence if e.document_revision_id == row.document_revision_id
                             and e.section_revision_id == row.section_revision_id and e.claim == row.claim
                             and e.content_sha256 == row.content_sha256), None)
            if existing:
                refs[row.key] = existing
                if existing not in current.evidence_keys:
                    current.evidence_keys.append(existing)
                continue
            key = f"fact-{namespace.hex}-{i}"
            refs[row.key] = key
            graph.evidence.append(row.model_copy(update={"key": key}))
            current.evidence_keys.append(key)
        current.action = source.action
        # Do not rewrite an assertion for a cosmetic sentence terminator.
        if display_title(source.label) != display_title(current.label):
            current.label = source.label
        for entry in source.knowledge:
            item = entry.model_copy(update={"evidence_key": refs[entry.evidence_key]})
            if item not in current.knowledge:
                current.knowledge.append(item)
        return validate(graph), [scene.key]

    local = draft.scenarios[0]
    targets = {local.key, *local.step_keys, *local.transition_keys}
    require(all(g.target_key in targets and g.target_key != base.graph_key for g in draft.gaps),
            "场景调整只能补充当前场景、节点和连线的缺口")
    position = graph.scenarios.index(scene)
    old_gaps = list(graph.gaps)
    removed = detach(graph, scene, replacing=True)
    # The independent proposal can reuse private ids, never mutate shared rows.
    require(all(g.target_key in set(draft.scenarios[0].step_keys + draft.scenarios[0].transition_keys)
                for g in old_gaps if g.target_key in removed),
            "调整会移除仍有关联缺口的记录，请保留对应步骤或先处理缺口")
    require(not any(i.scenario_key == scene.key for i in base.impacts),
            "此场景含跨模块关联，请先核对下游影响或改用节点调整")
    graph.gaps = old_gaps
    try:
        merged, keys = append_scenarios(graph, draft, namespace)
    except ValidationError:
        raise DomainError("VKS_STATE_CONFLICT", "调整会丢失手动文字或引用，请保留原步骤编号", 409) from None
    require(keys == [scene.key], "场景编号发生冲突，请重新生成")
    merged.scenarios.insert(position, merged.scenarios.pop())
    return merged, keys
