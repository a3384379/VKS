"""Freeze self-contained MCP schemas from the supplied design contract."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "packages/contracts"


def resolve_schema(value: object, document: dict, seen: tuple[str, ...] = ()) -> object:
    if isinstance(value, list):
        return [resolve_schema(item, document, seen) for item in value]
    if not isinstance(value, dict):
        return value
    if "$ref" in value:
        reference = value["$ref"]
        if reference in seen:
            raise ValueError(f"Circular contract: {reference}")
        filename, _, pointer = reference.partition("#")
        filename = filename.removeprefix("./")
        target_document = document
        if filename:
            if filename not in {
                "openapi_1.0.yaml",
                "scenario.schema.json",
                "import_manifest.schema.json",
                "binding_manifest.schema.json",
            }:
                raise ValueError("Only the frozen local OpenAPI contract can be referenced")
            target_document = yaml.safe_load((CONTRACTS / filename).read_text())
        target: object = target_document
        for part in pointer.lstrip("/").split("/") if pointer else []:
            target = target[part.replace("~1", "/").replace("~0", "~")]
        result = resolve_schema(copy.deepcopy(target), target_document, (*seen, reference))
        result.update(resolve_schema({k: v for k, v in value.items() if k != "$ref"}, document, seen))
        return result
    # References are fully inlined above. Definitions and OpenAPI discriminator
    # mappings duplicate the model and no longer describe live anchors.
    return {
        key: resolve_schema(item, document, seen)
        for key, item in value.items() if key not in {"$defs", "discriminator"}
    }


def build(*, write=True) -> dict:
    catalog = json.loads((CONTRACTS / "mcp_tools.json").read_text())
    for tool in catalog["tools"]:
        tool["outputSchema"] = resolve_schema(tool["outputSchema"], catalog)
    extension = json.loads((CONTRACTS / "mcp_tools.v2.json").read_text())
    catalog["tools"].extend(extension["tools"])
    for version in (3, 4, 5):
        extension = json.loads((CONTRACTS / f"mcp_tools.v{version}.json").read_text())
        for tool in extension["tools"]:
            for key in ("inputSchema", "outputSchema"):
                tool[key] = resolve_schema(tool[key], tool[key])
        catalog["tools"].extend(extension["tools"])
    if len({tool["name"] for tool in catalog["tools"]}) != len(catalog["tools"]):
        raise ValueError("Duplicate MCP tool name")
    sys.path.insert(0, str(ROOT / "packages/vks-connect/src"))
    from vks_connect.sync import IDEMPOTENCY_HELP, IDEMPOTENCY_PATTERN, SYNC_OPERATION_PATTERN, SYNC_WRITE_TOOLS

    catalog["schema_version"] = extension["schema_version"]
    for tool in catalog["tools"]:
        if key := tool["inputSchema"].get("properties", {}).get("idempotency_key"):
            key.update(pattern="^" + IDEMPOTENCY_PATTERN + "$", description=IDEMPOTENCY_HELP)
        if tool["name"] in SYNC_WRITE_TOOLS:
            schema = tool["inputSchema"]
            schema["properties"].update({
                "sync_session_id": {"type": "string", "format": "uuid"},
                "sync_operation_id": {
                    "type": "string", "pattern": "^" + SYNC_OPERATION_PATTERN + "$",
                    "description": "同一必要步骤重试时沿用此标识。修改业务参数时使用新的业务幂等键。",
                },
                "sync_optional": {
                    "type": "boolean",
                    "description": "该步骤可跳过或失败而不改变同步总结果，默认属于必要步骤。",
                },
            })
            schema.setdefault("dependentRequired", {}).update({
                "sync_operation_id": ["sync_session_id"], "sync_optional": ["sync_session_id"],
            })
    search = next(item for item in catalog["tools"] if item["name"] == "search_knowledge")
    additions = json.loads((CONTRACTS / "mcp_tools.v4.json").read_text())["search_properties"]
    search["inputSchema"]["properties"].update(resolve_schema(additions["properties"], additions))
    search["inputSchema"]["if"]["anyOf"].extend(
        {"required": [key]} for key in additions["properties"]
    )
    search["description"] += (
        " 指定 reference_depth 可在同一预算内追踪 0–3 跳，并选择属性筛选或保存视图。"
        " reference_direction 可选择引用目标、引用方或双向，默认沿引用目标追踪。"
    )

    def extend_job_enums(value):
        if isinstance(value, dict):
            enum = value.get("enum", [])
            if "generate_documents" in enum and "suggest_links" in enum and "knowledge_task" not in enum:
                enum.append("knowledge_task")
            if "generate_documents" in enum and "suggest_links" in enum:
                enum.extend(kind for kind in (
                    "document_reference_rebuild", "knowledge_change_prepare", "knowledge_change_batch_prepare",
                    "knowledge_maintenance_run", "version_restore", "version_compare", "graph_generation_preview",
                ) if kind not in enum)
            if all(state in enum for state in ("queued", "running", "succeeded", "failed")) and "paused" not in enum:
                enum.append("paused")
            if "page" in enum and "action" in enum and "scenario" in enum and "journey" not in enum:
                enum.extend(item for item in ("journey", "business_point") if item not in enum)
            if {"contains", "documents", "handler_of"} <= set(enum):
                enum.extend(item for item in ("has_business_point", "supported_by_section", "references") if item not in enum)
            if {"artifact", "analysis_set", "scenario", "relation", "release", "export"} <= set(enum):
                enum[:] = [item for item in enum if item not in ("review_batch", "release_candidate")]
                enum.extend(
                    item for item in ("journey_revision", "task_report", "document_revision", "version_commit") if item not in enum
                )
            if "VKS_INTERNAL_ERROR" in enum:
                enum.extend(
                    item
                    for item in (
                        "VKS_CANCELLED",
                        "VKS_SYNC_SCOPE_ANOMALY",
                        "VKS_SYNC_SCOPE_CHANGED",
                        "VKS_HASH_MISMATCH",
                        "VKS_REFERENCE_CURSOR_STALE",
                        "VKS_REFERENCE_INDEX_UNSUPPORTED",
                        "VKS_REFERENCE_INDEX_INVALID",
                        "VKS_OBJECT_CORRUPT",
                        "VKS_RESTORE_PLAN_EXPIRED",
                        "VKS_DEPENDENCY_CONFLICT",
                        "VKS_CONTENT_PRUNED",
                    )
                    if item not in enum
                )
            for child in value.values():
                extend_job_enums(child)
        elif isinstance(value, list):
            for child in value:
                extend_job_enums(child)

    extend_job_enums(catalog)
    if write:
        destination = CONTRACTS / "mcp_tools.resolved.json"
        destination.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n")
    return catalog


if __name__ == "__main__":
    build()
