"""Combine independent scenes while preserving identities in the saved graph."""

from unicodedata import normalize

from pydantic import ValidationError

from .business_graph_contracts import (
    MAX_GRAPH_MODULES,
    MAX_GRAPH_SCENARIOS,
    MAX_GRAPH_STEPS,
    MAX_GRAPH_TRANSITIONS,
    BusinessGraphInput,
)
from .service import DomainError

# Every reference is resolved within its own collection. Older graphs may
# reuse a key across collections, except as a gap target.
REFERENCES = {
    "modules": {},
    "scenarios": {
        "start_step": "steps", "terminal_steps": "steps", "main_path": "steps",
        "step_keys": "steps", "transition_keys": "transitions", "evidence_keys": "evidence",
    },
    "steps": {"module_key": "modules", "evidence_keys": "evidence"},
    "transitions": {"from_step": "steps", "to_step": "steps", "evidence_keys": "evidence"},
    "data_objects": {"evidence_keys": "evidence"},
    "effects": {"step_key": "steps", "object_key": "data_objects", "evidence_keys": "evidence"},
    "evidence": {},
    "impacts": {
        "scenario_key": "scenarios", "source_step_key": "steps",
        "source_effect_keys": "effects", "evidence_keys": "evidence",
    },
}


def remaining_capacity(graph):
    return (MAX_GRAPH_SCENARIOS - len(graph.scenarios), MAX_GRAPH_STEPS - len(graph.steps),
            MAX_GRAPH_TRANSITIONS - len(graph.transitions))


def check_append_capacity(graph):
    # A new independent scene needs at least one new step, but may have no edges.
    scenes, steps, _ = remaining_capacity(graph)
    if scenes <= 0:
        raise DomainError("VKS_LIMIT_EXCEEDED", f"此图谱的业务场景数量已达上限（{MAX_GRAPH_SCENARIOS} 个），请拆分模块", 413)
    if steps <= 0:
        raise DomainError("VKS_LIMIT_EXCEEDED", f"此图谱的步骤已达上限（{MAX_GRAPH_STEPS} 个），请拆分模块", 413)
    if len(graph.modules) >= MAX_GRAPH_MODULES:
        raise DomainError("VKS_LIMIT_EXCEEDED", f"此图谱的模块已达上限（{MAX_GRAPH_MODULES} 个），请拆分图谱", 413)


def check_capacity_error(error):
    labels = {"modules": "模块", "steps": "步骤", "transitions": "连线", "scenarios": "场景",
              "data_objects": "数据对象", "effects": "数据变化", "gaps": "缺口", "impacts": "跨模块影响"}
    for issue in error.errors(include_input=False):
        if issue["type"] not in ("too_long", "string_too_long"):
            continue
        location = issue["loc"]
        if len(location) == 1 and location[0] in labels:
            label = labels[location[0]]
            limit = issue["ctx"]["max_length"]
            message = f"合并后的{label}数量超过上限（{limit} 个），请减少新增内容或拆分模块"
        else:
            message = "图谱中的单项内容超过上限，请精简内容或拆分场景"
        raise DomainError("VKS_LIMIT_EXCEEDED", message, 413) from None


def source_identity(row):
    return row.document_revision_id, row.section_revision_id, row.content_sha256


def evidence_identity(row):
    return (*source_identity(row), row.claim)


def scene_label(label):
    return "".join(normalize("NFKC", label).split()).casefold()


def append_scenarios(base, addition, namespace):
    for key in ("project_id", "release_id", "manifest_sha256", "graph_key"):
        if getattr(base, key) != getattr(addition, key):
            raise DomainError("VKS_VERSION_CONFLICT", "新增场景与当前图谱的保存版本不匹配", 412)
    if (base.menu.package_key, base.menu.page_ref) != (addition.menu.package_key, addition.menu.page_ref):
        raise DomainError("VKS_VERSION_CONFLICT", "新增场景与当前图谱的原型菜单不匹配", 412)

    labels = {scene_label(scene.label) for scene in base.scenarios}
    for scene in addition.scenarios:
        label = scene_label(scene.label)
        if label in labels:
            raise DomainError("VKS_STATE_CONFLICT", f"已有同名场景「{scene.label}」，请指定一个不同的新场景", 409)
        labels.add(label)

    merged, incoming = base.model_dump(), addition.model_dump()
    taken = {base.graph_key, *(row["key"] for field in REFERENCES for row in merged[field])}
    reserved = {row["key"] for field in REFERENCES for row in incoming[field]}
    remap = {field: {} for field in REFERENCES}
    gap_targets = {base.graph_key: base.graph_key}
    # Keep every historical key intact. Only new references may be redirected.
    proofs = {}
    for item in base.evidence:
        proofs.setdefault(evidence_identity(item), item.key)
    sequence = 0
    for field, keys in remap.items():
        for item, row in zip(getattr(addition, field), incoming[field], strict=True):
            original = replacement = row["key"]
            if field == "evidence" and evidence_identity(item) in proofs:
                keys[original] = proofs[evidence_identity(item)]
                continue
            if original in taken:
                while True:
                    sequence += 1
                    replacement = f"added-{namespace.hex}-{sequence}"
                    if replacement not in taken and replacement not in reserved:
                        break
            keys[original] = replacement
            taken.add(replacement)
            if field == "evidence":
                proofs[evidence_identity(item)] = replacement
            if field != "evidence":
                gap_targets[original] = replacement

    def evidence_keys(keys):
        return list(dict.fromkeys(remap["evidence"][key] for key in keys))

    retained = {item.key for item in base.evidence}
    for field, references in REFERENCES.items():
        for row in incoming[field]:
            row["key"] = remap[field][row["key"]]
            if field == "evidence":
                if row["key"] in retained:
                    continue
                retained.add(row["key"])
            if field == "steps":
                for entry in row.get("knowledge", []):
                    entry["evidence_key"] = remap["evidence"][entry["evidence_key"]]
            for name, collection in references.items():
                value = row[name]
                if collection == "evidence":
                    row[name] = evidence_keys(value)
                    continue
                mapping = remap[collection]
                row[name] = [mapping[item] for item in value] if isinstance(value, list) else mapping[value]
            merged[field].append(row)
    for gap in incoming["gaps"]:
        gap["target_key"] = gap_targets[gap["target_key"]]
        gap["evidence_keys"] = evidence_keys(gap["evidence_keys"])
        merged["gaps"].append(gap)

    try:
        graph = BusinessGraphInput.model_validate(merged)
    except ValidationError as error:
        check_capacity_error(error)
        raise
    return graph, list(remap["scenarios"].values())


def append_inputs(existing, incoming):
    """Authorization covers all distinct source revisions, independent of the model budget."""
    inputs = {}
    for row in (*existing, *incoming):
        inputs.setdefault(source_identity(row), row)
    return [
        row.model_copy(update={"key": f"input-{index}"})
        for index, row in enumerate(inputs.values(), start=1)
    ]
