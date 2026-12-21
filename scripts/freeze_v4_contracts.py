"""Generate the VKS 4.0 online document-reference contracts."""

import json
import os
import tempfile

if __package__:
    from .freeze_v2_contracts import ROOT, document
else:
    from freeze_v2_contracts import ROOT, document


def mcp_document():
    from typing import Literal
    from uuid import UUID

    from pydantic import BaseModel, Field
    from vks_api.document_change_set_contracts import (
        ChangeSetAccepted,
        ChangeSetAI,
        ChangeSetApply,
        ChangeSetBatch,
        ChangeSetPlan,
        ChangeSetPrepare,
        ChangeSetResult,
        ChangeSetRevert,
    )
    from vks_api.document_reference_contracts import ReferenceCheck, ReferenceCheckPage, ReferencePage, ReferenceQuery
    from vks_api.knowledge_evidence import EvidenceCollect, EvidencePage
    from vks_api.knowledge_maintenance_contracts import (
        MaintenanceRule,
        MaintenanceRuleWrite,
        MaintenanceRun,
        MaintenanceRunRequest,
    )
    from vks_api.knowledge_properties import PropertySchema, PropertySchemaWrite
    from vks_api.knowledge_views import SavedView, SavedViewPage, ViewArchive, ViewWrite, WorkspaceScope
    from vks_api.prototype_contracts import PrototypeEnvelope
    from vks_api.schemas import SearchInput

    class ViewsRead(WorkspaceScope):
        limit: int = Field(default=50, ge=1, le=100)
        cursor: str | None = Field(default=None, max_length=96)

    class PackRead(BaseModel):
        operation: Literal["read"]
        pack_id: UUID
        release_id: UUID | None = None
        cursor: str | None = Field(default=None, max_length=512)

    class PackCollect(EvidenceCollect):
        operation: Literal["collect"]

    class SaveViewArchive(ViewArchive):
        operation: Literal["archive"]
        view_id: UUID

    class ApplyChange(ChangeSetApply):
        operation: Literal["apply"]
        change_set_id: UUID

    class RevertChange(ChangeSetRevert):
        operation: Literal["revert"]
        change_set_id: UUID

    from vks_api.knowledge_maintenance_contracts import AutopilotCommand, AutopilotStatus, RestoreCleanup

    class ReadAutopilot(BaseModel):
        operation: Literal["status"]
        analysis_set_id: UUID
        before: UUID | None = None
        compact: bool = False
        grouped: bool = False
        task_id: UUID | None = None

    class ReadMaintenance(BaseModel):
        operation: Literal["get"]
        offset: int = Field(default=0, ge=0, le=2147483647)
        limit: int = Field(default=100, ge=1, le=100)

    class SaveMaintenance(MaintenanceRuleWrite):
        operation: Literal["save"]

    class DisableMaintenance(BaseModel):
        operation: Literal["disable"]
        rule_id: UUID
        row_version: int = Field(ge=1, strict=True)

    def operation_tool(name, description, models, result, *, write=False, keyless=()):
        # Keep project and key at the top level for gateway profile binding.
        properties = {"project_id": {"type": "string", "format": "uuid"}}
        common = ["project_id"]
        if write:
            properties["idempotency_key"] = {"type": "string", "minLength": 1, "maxLength": 128}
            if not keyless:
                common.append("idempotency_key")
        branches, definitions = [], {}
        all_fields = set().union(*(set(model.model_fields) for model in models))
        for model in models:
            schema = model.model_json_schema()
            definitions.update(schema.pop("$defs", {}))
            fields = schema["properties"]
            for field, definition in fields.items():
                properties[field] = definition if field not in properties or properties[field] == definition else {}
            required = schema.get("required", [])
            if write and keyless and model not in keyless:
                required = [*required, "idempotency_key"]
            # Some connector hosts expose only the selected oneOf branch.
            # Keep the root constraints too, for clients binding project profiles.
            if name == "configure_knowledge_maintenance":
                required = [*common, *required]
                fields = {**{key: properties[key] for key in required if key not in fields}, **fields}
            extra = sorted(all_fields - fields.keys())
            branches.append({
                "properties": fields,
                "required": required,
                **({"oneOf": schema["oneOf"]} if "oneOf" in schema else {}),
                **({"not": {"anyOf": [{"required": [key]} for key in extra]}} if extra else {}),
            })
        return {
            "name": name,
            "description": description,
            "required_scopes": ["knowledge:edit" if write else "knowledge:read"],
            "inputSchema": {
                "type": "object", "additionalProperties": False,
                "properties": properties, "required": common, "oneOf": branches, "$defs": definitions,
            },
            "outputSchema": PrototypeEnvelope[result].model_json_schema(),
            "annotations": {"readOnlyHint": not write, "openWorldHint": False,
                            **({"idempotentHint": True} if write else {})},
        }

    search = SearchInput.model_json_schema()
    search_properties = {key: search["properties"][key] for key in
                         ("reference_depth", "reference_direction", "view_id", "view_row_version", "property_filter",
                          "dependency_scope")}

    def tool(name, description, model, result, *, write=False, exact_scope=False):
        inputs = model.model_json_schema()
        inputs["properties"]["project_id"] = {"type": "string", "format": "uuid"}
        inputs["required"] = [*inputs.get("required", []), "project_id"]
        if write:
            inputs["properties"]["idempotency_key"] = {"type": "string", "minLength": 1, "maxLength": 128}
            inputs["required"].append("idempotency_key")
        if exact_scope:
            inputs["oneOf"] = [{"required": ["analysis_set_id"]}, {"required": ["release_id"]}]
        return {
            "name": name,
            "description": description,
            "required_scopes": ["knowledge:edit" if write else "knowledge:read"],
            "inputSchema": inputs,
            "outputSchema": PrototypeEnvelope[result].model_json_schema(),
            "annotations": {"readOnlyHint": not write, "openWorldHint": False,
                            **({"idempotentHint": True} if write else {})},
        }

    return {
        "schema_version": "4.1-dev",
        "search_properties": {"properties": search_properties, "$defs": search.get("$defs", {})},
        "tools": [
            tool("get_document_references", "读取准确文档或章节的引用与被引用。", ReferenceQuery, ReferencePage),
            tool("check_document_references", "检查当前范围内引用的定位状态与原文内容变化。", ReferenceCheck, ReferenceCheckPage),
            tool("get_knowledge_schema", "读取指定保存版本或草稿的属性定义。", WorkspaceScope, PropertySchema, exact_scope=True),
            tool("save_knowledge_schema", "按准确 schema 版本保存属性定义。", PropertySchemaWrite, PropertySchema, write=True),
            tool("list_knowledge_views", "读取当前身份可见的视图及准确版本。", ViewsRead, SavedViewPage, exact_scope=True),
            operation_tool("save_knowledge_view", "保存、更新或归档一个知识视图。", [ViewWrite, SaveViewArchive], SavedView, write=True),
            operation_tool("collect_knowledge_evidence", "按指定方向收集准确原文与引用路径，或分页续读证据包。",
                           [PackCollect, PackRead], EvidencePage),
            operation_tool("prepare_knowledge_changes", "按准确范围准备正文或批量变更。existing_ai_job 提供 document_ids 和 instruction，省略 evidence_pack_ids 自动查找原文与引用。查看计划 diffs[].cited_sources 核对每份修改的引文及修订。",
                           [ChangeSetPrepare, ChangeSetAI, ChangeSetBatch], ChangeSetPlan | ChangeSetAccepted, write=True),
            operation_tool("apply_knowledge_changes", "按计划摘要应用变更或准备可撤销的补偿计划。",
                           [ApplyChange, RevertChange], ChangeSetPlan | ChangeSetResult, write=True),
            tool("run_knowledge_maintenance", "按准确规则版本和草稿范围启动有界维护。",
                 MaintenanceRunRequest, MaintenanceRun, write=True),
            operation_tool("configure_knowledge_maintenance", "status 查看草稿 AI 维护与历史，cleanup 列出失效入口、同名去向与保留原因。restore_cleanup 携带 run_id、expected_selection_version 撤回整批归档，恢复旧关系但不恢复页面。enable 开启并检查，check 单次检查并可能自动写入保存，pause 暂停。使用 status 返回的 version 作为 expected_version。recent 中 changes 列出实际补写或纠正的文档、章节、前后摘要及判断 ID。判断数量不代表修改数。grouped=true 按任务返回最新动态和累计结果，task_id 按任务读取动态。compact=true 每页最多八条摘要，用 next_before 作为 before 翻页。inspect_prototype 表示核对原型界面，supplement_binding 表示保留有效关联并新增依据，model_ready 表示后台项目模型配置及所需凭据已就绪，不保证网络可达。refresh_pointer 是更新章节指引的次数，可能与 refresh_citation 的引用更新重叠。末批 task.totals 的 checked_bindings、remaining_bindings、remaining_citations、remaining_lectures 分别是可见关联总数、待修复关联、失效章节依据和有效关联缺少的讲解数。refresh_binding 和 save_explanation 分别表示更新关联与保存讲解。",
                           [ReadAutopilot, AutopilotCommand, RestoreCleanup, ReadMaintenance, SaveMaintenance, DisableMaintenance],
                           AutopilotStatus | MaintenanceRule | list[MaintenanceRule], write=True, keyless=(ReadAutopilot, ReadMaintenance)),
        ],
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vks-v4-contract-") as directory:
        os.environ.update(VKS_DATA_DIR=directory, VKS_DATABASE_URL="sqlite:///:memory:", VKS_TASK_MODE="external")
        for name, value in (("openapi_4.0.json", document(4)), ("mcp_tools.v4.json", mcp_document())):
            (ROOT / "packages" / "contracts" / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
