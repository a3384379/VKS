"""Move declared properties between bundles without rewriting original files."""

from sqlalchemy import select

from packages.analyzers.markdown_frontmatter import frontmatter_bounds

from .knowledge_properties import (
    FREE_TEXT_PROPERTIES,
    PropertyDefinition,
    _by_id,
    _frontmatter,
    _imported_enum,
    _schema,
    _validate_schema,
    fail,
    freeze_property_schema,
    normalize_value,
)
from .models import Entity, KnowledgePropertySchema, Project
from .service import DomainError, sha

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
        layers = row.metadata_json.get("knowledge_properties", {})
        if not layers and frontmatter_bounds(row.content) is None:
            continue
        written = []
        for key, values in layers.get("sections", {}).items():
            chapter = sections.get(key)
            if chapter and chapter.metadata_json.get("document_key") == entity.stable_key:
                written.append({"sectionKey": key, "contentSha256": chapter.semantic_content_sha256, "values": values})
        output.append({
            "documentKey": entity.stable_key,
            "artifactPath": paths[artifact.id],
            "contentSha256": row.semantic_content_sha256,
            "imported": layers.get("imported"),
            "document": layers.get("document", {}),
            "sections": written,
        })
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
    _validate_schema(incoming, {"properties": []})
    by_key = {item["key"]: item for item in previous.values()}
    fresh = output["schema_version"] == 1 and s.scalar(select(Entity.id).where(Entity.project_id == pid).limit(1)) is None
    mapped = all(
        "imported" in row["metadata"].get("portable_knowledge_properties", {})
        for row in entities if row["type"] == "document" and frontmatter_bounds(row["content"]) is not None
    )
    merged = dict(previous)
    for item in incoming:
        fid = item["property_id"]
        current = previous.get(fid) or by_key.get(item["key"])
        if current and any(current[field] != item[field] for field in ("property_id", "key", "type")):
            fail("导入属性定义与当前项目冲突", field=item["key"], code="VKS_STATE_CONFLICT", status=409)
        if not current or fresh:
            merged[fid] = item
        elif current != item:
            local_option_ids = {option["option_id"] for option in current["options"]}
            if not mapped or current["inherit_to_sections"] != item["inherit_to_sections"] or any(
                option["option_id"] not in local_option_ids for option in item["options"]
            ):
                fail("导入属性定义与当前项目冲突", field=item["key"], code="VKS_STATE_CONFLICT", status=409)
            # Complete source mappings use stable IDs, so the destination can
            # keep its own labels and retirement state without reinterpreting values.
    if merged != previous:
        service.require(s, actor, pid, "knowledge:edit")
        properties = list(merged.values())
        _validate_schema(properties, output)
        output = _schema(output["schema_version"] + 1, properties)
        s.add(
            KnowledgePropertySchema(
                project_id=pid,
                schema_version=output["schema_version"],
                definitions_json=properties,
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

    pending = []
    for item in entities:
        if portable := item["metadata"].get("portable_knowledge_properties"):
            sidecar = {
                "version": 1,
                "schema_version": output["schema_version"],
                "document": layer(portable["document"]),
                "sections": {key: layer(values) for key, values in portable["sections"].items()},
            }
            if "imported" in portable:
                sidecar["mapped_content_sha256"] = sha(item["content"])
                imported = portable["imported"]
                if imported:
                    exact = imported["source_content_sha256"] == portable["artifact_sha256"]
                    raw = _frontmatter(item["content"]) if exact else {}
                    values = layer(imported["document"])
                    for fid, entry in imported["document"].items():
                        field = previous[fid]
                        enum = field["type"] in {"select", "multi_select"} and fid not in FREE_TEXT_PROPERTIES
                        bindings = entry.get("option_bindings")
                        if bindings is not None:
                            if not enum or set(bindings.values()) != set(
                                values[fid]["value"] if field["type"] == "multi_select" else [values[fid]["value"]]
                            ):
                                fail("导入原文选项映射与已有属性值不一致", field=fid)
                            values[fid]["option_bindings"] = bindings
                        if exact:
                            original = raw.get(field["key"])
                            if original is None:
                                fail("导入属性缺少对应的原文字段", field=fid)
                            if enum:
                                tokens = original if field["type"] == "multi_select" else [original]
                                if bindings is not None and (
                                    not isinstance(tokens, list) or not all(isinstance(token, str) for token in tokens)
                                    or set(bindings) != set(tokens)
                                ):
                                    fail("导入选项映射缺少准确的原文标记", field=fid)
                                value = _imported_enum(field, original, original, values[fid])["value"]
                            else:
                                value = normalize_value(field, original, import_labels=True)
                            if value != values[fid]["value"]:
                                fail("导入属性值与原文不一致", field=fid)
                    sidecar["imported"] = {**imported, "document": values}
            pending.append((item["metadata"], sidecar))
    for metadata, sidecar in pending:
        metadata.pop("portable_knowledge_properties")
        metadata["knowledge_properties"] = sidecar
