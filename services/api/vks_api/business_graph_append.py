"""Combine independent scenes while preserving identities in the saved graph."""

from unicodedata import normalize

from pydantic import ValidationError

from .business_graph_contracts import BusinessGraphInput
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
    sequence = 0
    for field, keys in remap.items():
        for row in incoming[field]:
            original = replacement = row["key"]
            if original in taken:
                while True:
                    sequence += 1
                    replacement = f"added-{namespace.hex}-{sequence}"
                    if replacement not in taken and replacement not in reserved:
                        break
            keys[original] = replacement
            taken.add(replacement)
            if field != "evidence":
                gap_targets[original] = replacement

    for field, references in REFERENCES.items():
        for row in incoming[field]:
            row["key"] = remap[field][row["key"]]
            if field == "steps":
                for entry in row.get("knowledge", []):
                    entry["evidence_key"] = remap["evidence"][entry["evidence_key"]]
            for name, collection in references.items():
                value = row[name]
                mapping = remap[collection]
                row[name] = [mapping[item] for item in value] if isinstance(value, list) else mapping[value]
            merged[field].append(row)
    for gap in incoming["gaps"]:
        gap["target_key"] = gap_targets[gap["target_key"]]
        gap["evidence_keys"] = [remap["evidence"][key] for key in gap["evidence_keys"]]
        merged["gaps"].append(gap)

    try:
        graph = BusinessGraphInput.model_validate(merged)
    except ValidationError as error:
        if any(row["type"] == "too_long" for row in error.errors()):
            raise DomainError("VKS_LIMIT_EXCEEDED", "合并后的图谱超出容量，请缩小新增场景的范围", 413) from None
        raise
    return graph, list(remap["scenarios"].values())


def append_inputs(existing, incoming, *, scoped=False):
    inputs = {}
    for row in (*existing, *incoming):
        identity = (row.document_revision_id, row.section_revision_id, row.content_sha256)
        inputs.setdefault(identity, row)
    # Scoped previews retain the complete, already authorized graph.
    if not scoped and len(inputs) > 120:
        raise DomainError("VKS_LIMIT_EXCEEDED", "合并后的来源记录超过容量，请缩小新增场景的范围", 413)
    return [
        row.model_copy(update={"key": f"input-{index}"})
        for index, row in enumerate(inputs.values(), start=1)
    ]
