"""Project chosen evidence groups without rewriting unrelated graph elements."""

import re
import unicodedata
from collections import defaultdict
from itertools import combinations

from pydantic import ValidationError

from .business_graph_contracts import (
    MAX_GRAPH_DATA_OBJECTS,
    MAX_GRAPH_EFFECTS,
    BusinessGraphInput,
    GraphDataObjectInput,
    GraphEffect,
    GraphEvidenceInput,
    GraphPrototypeRef,
)
from .graph_evolution_contracts import FactElement, GraphChangeGroup
from .graph_gap_rules import change_block
from .service import DomainError, canonical, sha

OPERATION_NAMES = {"read": "读取", "create": "创建", "update": "更新", "derive": "派生", "delete": "删除"}
RULE_MODALITY = re.compile(r"必须|应当|不得(?!不)|不允许|禁止")
REQUIRED_MODALITY = {"必须", "应当"}
PUBLISHED_RULE_CONFLICT = "当前步骤对同一适用范围记录了相反规则，请先核对并处理已有规则。"


def group_id(change):
    return sha(canonical(change.model_dump(mode="json", exclude={"requires_rule"})))


def passage_key(passage):
    return passage.document_revision_id, passage.section_revision_id, passage.start, passage.end, passage.quote


def passage_evidence(source, digest):
    return GraphEvidenceInput(
        key="evolution-" + sha(canonical(source.model_dump(mode="json"))),
        claim=source.quote, document_revision_id=source.document_revision_id,
        section_revision_id=source.section_revision_id, content_sha256=digest,
    )


def evidence_for(group):
    return passage_evidence(group.change.source, group.content_sha256)


def group_evidence(group):
    if getattr(group.change, "source", None) is None:
        return []
    return [evidence_for(group), *(passage_evidence(item.passage, item.content_sha256)
                                   for item in group.supplementary_sources)]


def claim_passages(change):
    if getattr(change, "source", None) is not None:
        yield change.source
    if change.kind == "scenario":
        yield from (step.source for step in change.scene.steps if step.source is not None)


def scenario_key(graph_key, scene):
    return "scenario-" + sha(canonical([graph_key, normalized(scene.label), normalized(scene.applicability)]))


def impact_key(change):
    return "impact-" + sha(canonical([change.scenario_key, change.step_key, change.impact.kind,
                                     change.impact.target_graph_key, change.impact.target_scenario_key,
                                     normalized(change.impact.condition or "")]))


def describe_structure(graph, graph_key, change, section, document, supporting, downstream):
    if change.kind == "scenario":
        key = scenario_key(graph_key, change.scene)
        before = next((scene for scene in graph.scenarios if scene.key == key or (
            normalized(scene.label), normalized(scene.applicability)
        ) == (normalized(change.scene.label), normalized(change.scene.applicability))), None) if graph else None
        summary = " → ".join(item.label for item in change.scene.steps if item.branch_from is None)
        for branch in change.scene.steps:
            if branch.branch_from is not None:
                summary += f"\n{branch.entry_condition} → {branch.label}"
        return GraphChangeGroup(
            id=group_id(change), change=change, step_label=change.scene.label, document_label=document.name,
            section_label=section.name, content_sha256=section.content_sha256,
            before=before.label if before else "当前图谱没有这条业务场景",
            before_fingerprint=sha(canonical(before.model_dump(mode="json") if before else None)), after=summary[:2000],
            supplementary_sources=supporting, published_scenario_key=key,
            blocked_reason="同一范围已有同名场景，请核对既有场景。" if before and before.key != key else None,
        )
    key = impact_key(change)
    impact = next((item for item in graph.impacts if item.key == key), None)
    return GraphChangeGroup(
        id=group_id(change), change=change, step_label=next(row.label for row in graph.steps if row.key == change.step_key),
        document_label=document.name, section_label=section.name, content_sha256=section.content_sha256,
        before=impact.label if impact else "当前步骤没有这条下游关系",
        before_fingerprint=sha(canonical(impact.model_dump(mode="json") if impact else None)),
        after=change.impact.label + (f" → {downstream}" if downstream else " · 等待目标图谱场景"),
        downstream_label=downstream, blocked_reason=None if downstream else "目标图谱场景尚未就绪，请保留候选。",
    )


def normalized(value):
    return " ".join(value.casefold().split())


def rule_text(change):
    return f"{change.condition}：{change.source.quote}" if change.condition else change.source.quote


def rule_competition(text):
    if len(text.splitlines()) != 1:
        return None
    plain = unicodedata.normalize("NFKC", text).strip().rstrip("。.!！？?")
    terms = list(RULE_MODALITY.finditer(plain))
    if len(terms) != 1:
        return None
    marker = terms[0]
    if not (statement := normalized(plain[marker.end():])):
        return None
    scope = (normalized(plain[:marker.start()]), statement)
    return scope, marker.group() in REQUIRED_MODALITY


EFFECT_VALUES = ("timing", "before", "after")
EFFECT_DEFAULTS = {
    "condition": "原文未明确触发条件",
    "timing": "原文未明确时点",
    "before": "原文未说明此前状态",
    "after": "原文未说明具体状态值",
}
EFFECT_CONFLICT = "现有图谱对同一数据字段记录了不同变化，请核对适用依据。"
EFFECT_ACTION_PREFIXES = {
    "create": re.compile(r"(?:新增|创建|生成)(?:了|一条|一笔|新的)?"),
    "delete": re.compile(r"(?:删除|移除)(?:了|一条|一笔|新的)?"),
}


def branch_text(text):
    # Ignore a copied navigation arrow before an ordered-list number only.
    return re.sub(r"^\s*→\s*(?=\d+[.、]\s)", "", text).strip()


def effect_value(value, field, change=None):
    key = normalized(value or "")
    if field == "after" and change and (prefix := EFFECT_ACTION_PREFIXES.get(change.operation)):
        label = normalized(change.label)
        # A verb plus the object records the operation itself, with the original wording kept as evidence.
        if key.endswith(label) and prefix.fullmatch(key.removesuffix(label)):
            return OPERATION_NAMES[change.operation] + label
    return "" if key == EFFECT_DEFAULTS.get(field) else key


def matching_effects(index, identity, change):
    exact = index.get(identity, ())
    if exact or identity[-1]:
        return exact
    # An unspecified trigger alone is not proof of equivalence. Reuse only a
    # unique match with a positive, identical timing or state observation.
    candidates = [r for k, values in index.items() if k[:-1] == identity[:-1] for r in values]
    if len(candidates) == 1:
        row = candidates[0]
        for name in EFFECT_VALUES:
            value = getattr(change, name)
            existing = row[name] if isinstance(row, dict) else getattr(row, name)
            if value and value == existing and effect_value(existing, name):
                return candidates
    return ()


def effect_identity(step, object_key, operation, field, condition):
    return step, object_key, operation, normalized(field or ""), effect_value(condition, "condition")


def effect_disagrees(left, change):
    for field in EFFECT_VALUES:
        current = effect_value(left(field), field, change)
        requested = effect_value(getattr(change, field), field, change)
        if current and requested and current != requested:
            return True
    return False


def new_effect(change, object_key, source):
    parts = [change.step_key, object_key, change.operation, change.condition]
    if change.field:
        parts.append(change.field)
    return {
        "key": "effect-" + sha(canonical(parts)), "step_key": change.step_key, "object_key": object_key,
        "operation": change.operation, "field": change.field, "evidence_keys": [source],
        **{name: getattr(change, name) or default for name, default in EFFECT_DEFAULTS.items()},
    }


class EffectIndex:
    def __init__(self, graph):
        self.objects = {row.key: row for row in graph.data_objects}
        self.sources = {row.key: row for row in graph.evidence}
        self.by_passage = defaultdict(set)
        for row in graph.evidence:
            self.by_passage[row.document_revision_id, row.section_revision_id, row.claim].add(row.key)
        self.by_label = defaultdict(list)
        self.by_step = defaultdict(set)
        self.by_identity = defaultdict(list)
        self.effect_count = len(graph.effects)
        self.keys = {graph.graph_key, *(item.key for rows in (
            graph.modules, graph.scenarios, graph.steps, graph.transitions, graph.data_objects, graph.effects, graph.impacts,
        ) for item in rows)}
        for row in graph.data_objects:
            self.by_label[normalized(row.label)].append(row.key)
        for row in graph.effects:
            self.by_step[row.step_key].add(row.object_key)
            identity = effect_identity(row.step_key, row.object_key, row.operation, row.field, row.condition)
            self.by_identity[identity].append(row)

    def object_key(self, change):
        label = normalized(change.label)
        matches = self.by_label.get(label, ())
        if len(matches) == 1:
            return matches[0]
        used = self.by_step.get(change.step_key, ())
        local = [key for key in matches if key in used]
        return local[0] if len(local) == 1 else "data-" + sha(canonical([change.step_key, label]))

    def matching(self, change):
        identity = effect_identity(change.step_key, self.object_key(change), change.operation, change.field, change.condition)
        return matching_effects(self.by_identity, identity, change)

    def already_present(self, group, step, effects):
        if group.supplementary_sources:
            return None
        reference = evidence_for(group)
        prior = self.sources.get(reference.key)
        if prior is not None and prior != reference:
            raise DomainError("VKS_INVALID_EVIDENCE", "原文引用标识冲突", 422)
        if not effects:
            # Only add a locally valid record with a fresh key. Full projection
            # keeps the exact error for limits, cross-record collisions and
            # unusual input, then validates the complete selection on save.
            change = group.change
            key = self.object_key(change)
            effect = new_effect(change, key, reference.key)
            if self.effect_count >= MAX_GRAPH_EFFECTS or effect["key"] in self.keys:
                return None
            try:
                if key not in self.objects:
                    if len(self.objects) >= MAX_GRAPH_DATA_OBJECTS or key in self.keys:
                        return None
                    GraphDataObjectInput(key=key, label=change.label, evidence_keys=[reference.key])
                GraphEffect.model_validate(effect)
            except ValidationError:
                return None
            return False
        effect = next((row for row in effects if reference.key in row.evidence_keys), None)
        return (
            prior is not None and effect is not None
            and reference.key in step.evidence_keys
            and reference.key in self.objects[effect.object_key].evidence_keys
            and not any(getattr(group.change, field) and not effect_value(getattr(effect, field), field)
                        for field in EFFECT_VALUES)
        )


def competing_change(change):
    scope = (change.kind, getattr(change, "scenario_key", None), getattr(change, "step_key", None))
    if change.kind == "branch":
        return (*scope, normalized(change.condition)), normalized(change.label)
    if change.kind == "effect" and (after := effect_value(change.after, "after", change)):
        return ("effect", *effect_identity(change.step_key, normalized(change.label), change.operation,
                                           change.field, change.condition)), after
    if change.kind == "rule" and (claim := rule_competition(rule_text(change))):
        return (*scope, *claim[0]), claim[1]
    return None


def published_rule_conflicts(action, rule):
    claim = rule_competition(rule)
    return claim is not None and any(
        rule_competition(line) == (claim[0], not claim[1]) for line in action.splitlines()
    )


def contains_statement(action, statement):
    return f"\n{statement}\n" in f"\n{action}\n"


def describe_change(graph, change, step, section, document, *, existing_effects=()):
    before = step.action
    previous = step.action
    after = change.source.quote
    blocked = None
    if change.kind == "rule":
        rule = rule_text(change)
        after = before if contains_statement(before, rule) else f"{before}\n{rule}"
        structured = [item.text for item in step.knowledge if normalized(item.condition or "") == normalized(change.condition or "")]
        if published_rule_conflicts("\n".join([before, *structured]), rule):
            blocked = PUBLISHED_RULE_CONFLICT
        elif change.knowledge_kind:
            previous = [item.model_dump(mode="json") for item in step.knowledge]
            after = change.source.quote
        elif len(after) > 2000:
            blocked = "补充后的动作超过图谱长度上限，请缩短选中的原文。"
            after = rule[:2000]
    elif change.kind == "evidence":
        before = "当前步骤已引用的章节"
        previous = [ref.model_dump(mode="json") for ref in graph.evidence if ref.key in step.evidence_keys]
    elif change.kind == "effect":
        existing = existing_effects
        previous = [effect.model_dump(mode="json") for effect in existing]
        before = "；".join(f"{OPERATION_NAMES[effect.operation]} · {effect.condition}" for effect in existing)[:2000]
        before = before or "该步骤尚未记录这一数据变化"
        after = f"{OPERATION_NAMES[change.operation]}「{change.label}」"
        if change.condition:
            after += f" · {change.condition}"
        if any(effect_disagrees(lambda field, effect=effect: getattr(effect, field), change) for effect in existing):
            blocked = EFFECT_CONFLICT
    elif change.kind == "branch":
        scenario = next(row for row in graph.scenarios if row.key == change.scenario_key)
        branches = [row for row in graph.transitions if row.key in scenario.transition_keys
                    and row.from_step == step.key and row.kind == "conditional"
                    and normalized(branch_text(row.condition)) == normalized(branch_text(change.condition))]
        previous = [row.model_dump(mode="json") for row in branches]
        before = "；".join(row.outcome for row in branches)[:2000] or "当前场景尚未记录这一条件分支"
        if any(normalized(row.outcome) != normalized(change.label) for row in branches):
            blocked = "现有图谱对同一条件记录了不同去向，请核对适用依据。"
        after = f"{change.condition} → {change.label}"

    return GraphChangeGroup(
        id=group_id(change), change=change, step_label=step.label,
        document_label=document.name, section_label=section.name,
        content_sha256=section.content_sha256, before=before, before_fingerprint=sha(canonical(previous)),
        after=after, blocked_reason=blocked or change_block(change, step.model_dump()),
    )


def link_groups(groups):
    for group in groups:
        change = group.change
        if getattr(change, "requires_rule", False):
            rules = [rule.id for rule in groups if rule.change.kind == "rule"
                     and (rule.change.step_key, rule.change.scenario_key) == (change.step_key, change.scenario_key)]
            if len(rules) == 1:
                group.depends_on = rules
                if any(rule.id in rules and rule.blocked_reason for rule in groups):
                    group.blocked_reason = "同一步骤的前置规则暂时不能应用。"
            else:
                group.blocked_reason = "请选择同一步骤的一条规则作为前置变更。"
    scenarios = [group for group in groups if group.change.kind == "scenario"]
    for first, second in combinations(scenarios, 2):
        if first.published_scenario_key == second.published_scenario_key:
            first.blocked_reason = second.blocked_reason = "同一场景只能选择一份完整的步骤草案，请合并后重建候选。"
    repairs = [group for group in groups if group.change.kind == "evidence_repair"]
    for first, second in combinations(repairs, 2):
        if first.change.evidence_key == second.change.evidence_key:
            first.blocked_reason = second.blocked_reason = "同一条依据只能选择一种处理方式。"
    alternatives = [(group, claim) for group in groups
                    if group.change.kind != "effect" and (claim := competing_change(group.change)) is not None]
    for (first, (left_scope, left_value)), (second, (right_scope, right_value)) in combinations(alternatives, 2):
        if left_scope == right_scope and left_value != right_value:
            first.conflict_with.append(second.id)
            second.conflict_with.append(first.id)
    by_effect = defaultdict(list)
    for group in groups:
        change = group.change
        if change.kind == "effect":
            by_effect[effect_identity(change.step_key, normalized(change.label), change.operation,
                                      change.field, change.condition)].append(group)
    for matches in by_effect.values():
        by_value = defaultdict(list)
        for position, group in enumerate(matches):
            change = group.change
            signature = tuple(effect_value(getattr(change, field), field, change) for field in EFFECT_VALUES)
            by_value[signature].append(position)
        conflicts = defaultdict(list)
        for (left, first), (right, second) in combinations(by_value.items(), 2):
            if any(a and b and a != b for a, b in zip(left, right, strict=True)):
                for position in first:
                    conflicts[position].extend(second)
                for position in second:
                    conflicts[position].extend(first)
        for position, others in conflicts.items():
            matches[position].conflict_with.extend(matches[other].id for other in sorted(others))


def add_once(values, item):
    if item not in values:
        values.append(item)


def seed_graph(pid, graph_key, target):
    menu = target.menu
    module_key = "module-" + sha(canonical([graph_key, str(menu.package_key)]))
    return {
        "schema_version": 1, "project_id": pid, "release_id": target.release.id,
        "manifest_sha256": target.release.manifest_sha256, "graph_key": graph_key, "title": menu.label,
        "menu": menu.model_dump(mode="json"), "default_scenario_key": None, "evidence_keys": [],
        "modules": [{
            "key": module_key, "label": menu.label, "kind": "menu",
            "prototype_refs": [GraphPrototypeRef.model_validate(menu.model_dump(exclude={"kind"})).model_dump(mode="json")],
        }],
        "scenarios": [], "steps": [], "transitions": [], "data_objects": [], "effects": [], "evidence": [],
        "gaps": [], "impacts": [],
    }


def put_scenario(data, group, steps, scenes, edges, primary, refs):
    change = group.change
    outline = change.scene
    key = group.published_scenario_key
    active_menu = data["menu"]
    member = next((module for module in data["modules"] if module["kind"] == "menu"
                   and any((ref["package_key"], ref["page_ref"]) == (active_menu["package_key"], active_menu["page_ref"])
                           for ref in module["prototype_refs"])), None)
    if member is None:
        member = {"key": "module-" + sha(canonical([data["graph_key"], active_menu["package_key"]])),
                  "kind": "menu", "label": active_menu["label"],
                  "prototype_refs": [{name: value for name, value in active_menu.items() if name != "kind"}]}
        data["modules"].append(member)

    nodes = []
    transitions = []
    main_path, terminals = [], []
    for index, entry in enumerate(outline.steps):
        evidence = refs[passage_key(entry.source)] if entry.source is not None else primary
        node_key = "step-" + sha(canonical([key, index]))
        nodes.append({"key": node_key, "module_key": member["key"], "label": entry.label,
                      "action": (entry.source or change.source).quote, "evidence_keys": [evidence]})
        if entry.branch_from is None:
            main_path.append(node_key)
        elif entry.resume_at is None:
            terminals.append(node_key)
        else:
            transitions.append({
                "key": "resume-" + sha(canonical([key, index])), "from_step": node_key,
                "to_step": main_path[entry.resume_at], "kind": "next", "condition": "分支处理后继续",
                "outcome": next(row["label"] for row in nodes if row["key"] == main_path[entry.resume_at]), "evidence_keys": [evidence],
            })
        if index:
            previous = main_path[-2] if entry.branch_from is None else main_path[entry.branch_from]
            transitions.append({
                "key": "next-" + sha(canonical([key, index])), "from_step": previous, "to_step": node_key,
                "kind": "conditional" if entry.entry_condition else "next",
                "condition": entry.entry_condition or "原文未单独说明触发条件", "outcome": entry.label,
                "evidence_keys": list(dict.fromkeys([primary, evidence])),
            })
    path = [row["key"] for row in nodes]
    links = [row["key"] for row in transitions]
    record = {
        "key": key, "label": outline.label, "applicability": outline.applicability, "start_step": path[0],
        "terminal_steps": [main_path[-1], *terminals], "main_path": main_path, "step_keys": path, "transition_keys": links, "evidence_keys": [primary],
    }
    if existing := scenes.get(key):
        # Additional evidence can be adopted on an identical outline, preserving
        # any branches and auxiliary evidence added after it was first published.
        def equal_fields(left, right):
            return all(left.get(name) == value for name, value in right.items() if name != "evidence_keys")
        if (existing["main_path"] != main_path or not all(node["key"] in steps and equal_fields(steps[node["key"]], node)
                                                    for node in nodes)
                or not all(edge["key"] in edges and equal_fields(edges[edge["key"]], edge) for edge in transitions)):
            raise DomainError("VKS_STATE_CONFLICT", "同名同范围的场景已有不同步骤，请在既有场景中逐项调整", 409)
        add_once(existing["evidence_keys"], primary)
        for node in nodes:
            add_once(steps[node["key"]]["evidence_keys"], node["evidence_keys"][0])
        for edge in transitions:
            for source in edge["evidence_keys"]:
                add_once(edges[edge["key"]]["evidence_keys"], source)
        return
    scenes[key] = record
    data["scenarios"].append(record)
    for node in nodes:
        steps[node["key"]] = node
    for edge in transitions:
        edges[edge["key"]] = edge
    data["steps"].extend(nodes)
    data["transitions"].extend(transitions)
    if data["default_scenario_key"] is None:
        data["default_scenario_key"] = key
        data["evidence_keys"] = [primary]


def put_impact(data, group, source):
    change = group.change
    details = change.impact
    key = impact_key(change)
    if group.downstream_label is None or details.target_scenario_key is None:
        raise DomainError("VKS_STATE_CONFLICT", "下游图谱场景未就绪", 409)
    record = {
        "key": key, "scenario_key": change.scenario_key, "source_step_key": change.step_key,
        "source_effect_keys": details.source_effect_keys, "target_graph_key": details.target_graph_key,
        "target_scenario_key": details.target_scenario_key, "target_label": group.downstream_label,
        "kind": details.kind, "label": details.label, "condition": details.condition or "原文未单独说明触发条件",
        "basis": change.source.quote, "timing": details.timing or "原文未说明时点",
        "status": "documented", "evidence_keys": [source],
    }
    existing = next((item for item in data["impacts"] if item["key"] == key), None)
    if existing:
        if any(existing[name] != value for name, value in record.items() if name not in {"basis", "evidence_keys"}):
            raise DomainError("VKS_STATE_CONFLICT", "同一条下游关系已有不同字段，请核对现有关系", 409)
        add_once(existing["evidence_keys"], source)
    else:
        data["impacts"].append(record)


def branch_keys(change):
    digest = sha(canonical([change.scenario_key, change.step_key, normalized(change.condition), normalized(change.label)]))
    return "step-" + digest, "branch-" + digest


def project(graph, groups, *, seed=None):
    data = graph.model_dump(mode="json") if graph is not None else seed
    object_index = EffectIndex(graph) if graph is not None and any(group.change.kind == "effect" for group in groups) else None
    steps = {row["key"]: row for row in data["steps"]}
    scenes = {row["key"]: row for row in data["scenarios"]}
    edges = {row["key"]: row for row in data["transitions"]}
    effects = {}
    for row in data["effects"]:
        identity = effect_identity(row["step_key"], row["object_key"], row["operation"], row.get("field"), row["condition"])
        effects.setdefault(identity, []).append(row)
    objects = {row["key"]: row for row in data["data_objects"]}
    sources = {row["key"]: row for row in data["evidence"]}

    for group in groups:
        change = group.change
        references = group_evidence(group)
        source = references[0].key
        for ref in references:
            evidence = ref.model_dump(mode="json")
            if ref.key in sources and sources[ref.key] != evidence:
                raise DomainError("VKS_INVALID_EVIDENCE", "原文引用标识冲突", 422)
            if ref.key not in sources:
                sources[ref.key] = evidence
                data["evidence"].append(evidence)
        if change.kind == "scenario":
            refs = {passage_key(item.passage): ref.key for item, ref in zip(group.supplementary_sources, references[1:], strict=True)}
            refs[passage_key(change.source)] = source
            put_scenario(data, group, steps, scenes, edges, source, refs)
            continue
        scene = scenes.get(change.scenario_key)
        if scene is None or change.step_key not in scene["step_keys"]:
            raise DomainError("VKS_STATE_CONFLICT", "所选步骤已不在当前场景，请重新核对选中的变更", 409)
        step = steps[change.step_key]
        if change.kind == "impact":
            put_impact(data, group, source)
            continue
        if reason := change_block(change, step):
            raise DomainError("VKS_STATE_CONFLICT", reason, 409)
        add_once(step["evidence_keys"], source)
        if change.kind == "rule":
            rule = rule_text(change)
            knowledge = step.get("knowledge", [])
            relevant = [item["text"] for item in knowledge
                        if normalized(item["condition"] or "") == normalized(change.condition or "")]
            if published_rule_conflicts("\n".join([step["action"], *relevant]), rule):
                raise DomainError("VKS_STATE_CONFLICT", PUBLISHED_RULE_CONFLICT, 409)
            if change.knowledge_kind:
                # Retain each independent source on the step, but publish a fact only once.
                if not any(
                    item["kind"] == change.knowledge_kind
                    and normalized(item.get("condition") or "") == normalized(change.condition or "")
                    and normalized(item["text"]) == normalized(change.source.quote)
                    for item in knowledge
                ):
                    step.setdefault("knowledge", []).append({
                        "kind": change.knowledge_kind, "text": change.source.quote,
                        "condition": change.condition, "evidence_key": source,
                    })
            elif not contains_statement(step["action"], rule):
                step["action"] += "\n" + rule
        elif change.kind == "effect":
            from .graph_effect_quality import invalid_effect

            if error := invalid_effect(change.label, change.operation, [change.source.quote]):
                raise DomainError("VKS_INVALID_EVIDENCE", error, 422)
            key = object_index.object_key(change)
            if key not in objects:
                objects[key] = {"key": key, "label": change.label, "correlation_keys": [], "evidence_keys": []}
                data["data_objects"].append(objects[key])
            add_once(objects[key]["evidence_keys"], source)
            identity = effect_identity(change.step_key, key, change.operation, change.field, change.condition)
            existing = matching_effects(effects,identity,change)
            if any(effect_disagrees(row.get, change) for row in existing):
                raise DomainError("VKS_STATE_CONFLICT", EFFECT_CONFLICT, 409)
            if existing:
                effect = next((row for row in existing if source in row["evidence_keys"]), None)
                if effect is None:
                    effect = max(existing, key=lambda row: sum(bool(effect_value(row[name], name)) for name in EFFECT_VALUES))
            else:
                effect = new_effect(change, key, source)
                effects[identity] = [effect]
                data["effects"].append(effect)
            for field in EFFECT_VALUES:
                value = getattr(change, field)
                if value and not effect_value(effect[field], field):
                    effect[field] = value
            add_once(effect["evidence_keys"], source)
        elif change.kind == "branch":
            scene = scenes[change.scenario_key]
            existing = next((edges[key] for key in scene["transition_keys"]
                             if edges[key]["from_step"] == change.step_key and edges[key]["kind"] == "conditional"
                             and normalized(branch_text(edges[key]["condition"])) == normalized(branch_text(change.condition))
                             and normalized(edges[key]["outcome"]) == normalized(change.label)), None)
            if existing:
                add_once(existing["evidence_keys"], source)
                if change.terminates:
                    add_once(scene["terminal_steps"], existing["to_step"])
                continue
            node, edge = branch_keys(change)
            if node in steps or edge in edges:
                raise DomainError("VKS_INVALID_INPUT", "条件分支与既有图谱标识冲突", 422)
            steps[node] = {"key": node, "module_key": step["module_key"], "label": change.label,
                           "action": change.source.quote, "evidence_keys": [source]}
            edges[edge] = {"key": edge, "from_step": change.step_key, "to_step": node, "kind": "conditional",
                           "condition": change.condition, "outcome": change.label, "evidence_keys": [source]}
            data["steps"].append(steps[node])
            data["transitions"].append(edges[edge])
            scene["step_keys"].append(node)
            scene["transition_keys"].append(edge)
            if change.terminates:
                add_once(scene["terminal_steps"], node)

    try:
        return BusinessGraphInput.model_validate(data)
    except ValidationError as error:
        exceeded = any(item["type"] in ("too_long", "string_too_long") for item in error.errors(include_input=False))
        if exceeded:
            raise DomainError("VKS_LIMIT_EXCEEDED", "所选变更超过图谱容量，请减少选中项或拆分场景", 413) from None
        raise DomainError("VKS_INVALID_INPUT", "所选变更无法组成符合契约的图谱", 422) from None


def fact_targets(graph, groups):
    """Track actual published fields using the V1 projection's evidence links."""
    targets = {}
    effects = EffectIndex(graph) if any(group.fact and group.change.kind == "effect" for group in groups) else None
    for group in groups:
        if group.fact is None:
            continue
        change = group.change
        source = evidence_for(group).key
        if change.kind == "scenario":
            scene = next(row for row in graph.scenarios if row.key == group.published_scenario_key)
            members = [("scenario", scene.key, "main_path")]
            members.extend(("step", key, "action") for key in scene.main_path)
        elif change.kind == "impact":
            members = [("impact", impact_key(change), "target_scenario_key")]
        else:
            members = [("step", change.step_key, "knowledge" if change.knowledge_kind else "action" if change.kind == "rule" else "evidence_keys")]
        if change.kind == "effect":
            matching = [row for row in effects.matching(change) if source in row.evidence_keys]
            members.extend(("effect", row.key, "evidence_keys") for row in matching)
            members.extend(("data_object", row.object_key, "evidence_keys") for row in matching)
        elif change.kind == "branch":
            scene = next(row for row in graph.scenarios if row.key == change.scenario_key)
            members.extend(("transition", row.key, "evidence_keys") for row in graph.transitions
                           if row.key in scene.transition_keys and row.from_step == change.step_key
                           and source in row.evidence_keys and normalized(row.condition) == normalized(change.condition))
        for kind, key, field in members:
            targets[group.fact.digest, kind, key, field] = FactElement(
                fact=group.fact, element_kind=kind, element_key=key, field_path=field, evidence_key=source,
            )
    return list(targets.values())
