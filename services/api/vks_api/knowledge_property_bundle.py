"""Move declared properties between bundles without rewriting original files."""

from sqlalchemy import select

from .knowledge_properties import (
    PropertyDefinition,
    _by_id,
    _schema,
    _validate_schema,
    fail,
    freeze_property_schema,
    normalize_value,
)
from .models import KnowledgePropertySchema, Project
from .service import DomainError

SCHEMA_VERSION = "1.0"


def portable_properties(service, s, release, rows, paths, selected):
    from .knowledge_properties import read_property_schema

    schema = read_property_schema(service, s, release.project_id, release)
    if not schema["available"]:
        return None
    sections = {entity.stable_key: row for entity, row, _ in rows if entity.type == "section" and row.id in selected}
    output = []
    for entity, row, artifact in rows:
        if entity.type != "document" or not artifact or row.id not in selected or artifact.id not in paths:
            continue
        layers = row.metadata_json.get("knowledge_properties")
        if not layers:
            continue
        # Port only explicit values. Imported layers will be reconstructed from the original Markdown bytes.
        written = []
        for key, values in layers.get("sections", {}).items():
            chapter = sections.get(key)
            if chapter and chapter.metadata_json.get("document_key") == entity.stable_key:
                written.append({"sectionKey": key, "contentSha256": chapter.semantic_content_sha256, "values": values})
        if layers.get("document") or written:
            output.append(
                {
                    "documentKey": entity.stable_key,
                    "artifactPath": paths[artifact.id],
                    "contentSha256": row.semantic_content_sha256,
                    "document": layers.get("document", {}),
                    "sections": written,
                }
            )
    return {"definitions": schema["properties"], "documents": output}


def install_portable_properties(service, s, actor, pid, definitions, entities):
    if definitions is None:
        return
    try:
        incoming = [PropertyDefinition.model_validate(item).model_dump(mode="json") for item in definitions]
    except ValueError as exc:
        raise DomainError("VKS_INVALID_INPUT", "导入属性类型或选项无效") from exc
    s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
    output = freeze_property_schema(s, pid)
    previous = _by_id(output)
    if any(len({item[field] for item in incoming}) != len(incoming) for field in ("property_id", "key")):
        fail("导入属性 ID 或键重复", field="properties")
    by_key = {item["key"]: item for item in previous.values()}
    add = [item for item in incoming if item["property_id"] not in previous and item["key"] not in by_key]
    for item in incoming:
        current = previous.get(item["property_id"]) or by_key.get(item["key"])
        if current and current != item:
            # A portable ID has the same meaning in both projects. Reject collisions instead of replacing a definition.
            fail("导入属性定义与当前项目冲突", field=item["key"], code="VKS_STATE_CONFLICT", status=409)
    if add:
        service.require(s, actor, pid, "knowledge:edit")
        merged = [*previous.values(), *add]
        _validate_schema(merged, output)
        output = _schema(output["schema_version"] + 1, merged)
        s.add(
            KnowledgePropertySchema(
                project_id=pid,
                schema_version=output["schema_version"],
                definitions_json=merged,
                sha256=output["sha256"],
                created_by=actor.id,
            )
        )
        s.flush()
        service.audit(s, actor, pid, "knowledge.property_schema.import", pid)
        previous = _by_id(output)

    def layer(values):
        normalized = {}
        for key, item in values.items():
            if key not in previous:
                fail("导入值缺少准确的属性定义", field=key)
            if "inherit" in item:
                normalized[key] = {"inherit": False}
            else:
                normalized[key] = {"value": normalize_value(previous[key], item["value"], allow_retired=True)}
        return normalized

    for item in entities:
        if portable := item["metadata"].pop("portable_knowledge_properties", None):
            item["metadata"]["knowledge_properties"] = {
                "version": 1,
                "schema_version": output["schema_version"],
                "document": layer(portable["document"]),
                "sections": {key: layer(values) for key, values in portable["sections"].items()},
            }
