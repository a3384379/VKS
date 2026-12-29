"""Freeze VKS 3.0 HTTP and MCP contracts using the actual request and response models."""

import json
import os
import tempfile
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, TypeAdapter, create_model

if __package__:
    from .freeze_v2_contracts import ROOT, document
else:
    from freeze_v2_contracts import ROOT, document


def mcp_document():
    from vks_api.business_graph_authoring import (
        GraphAuthoringContext,
        GraphAuthoringRead,
        GraphAuthoringSave,
        GraphPatchReceipt,
    )
    from vks_api.business_graph_contracts import (
        GraphDigest,
        GraphGapOverview,
        GraphGapOverviewItem,
        GraphGapOverviewModule,
        GraphKey,
        GraphRecord,
    )
    from vks_api.business_graph_generation import GraphGenerationScope
    from vks_api.business_graph_supplements import GraphSupplementResult, InlineGraphSupplementRequest
    from vks_api.graph_gap_review import EvidenceSubmission, GapQuery, GapReview
    from vks_api.graph_inspection import Inspection, InspectionInput
    from vks_api.graph_review_batch import GraphReviewBatch, GraphReviewItems
    from vks_api.interactive import InteractiveBinding
    from vks_api.interactive_ai import AssistanceInput
    from vks_api.materials import OpenWorkspace, SaveMaterialVersion
    from vks_api.project_tools import (
        DocumentPage,
        DocumentRead,
        DocumentWrite,
        FilteredWorkspaceDocuments,
        LegacyDocument,
        QueryPage,
        ToolContext,
        WorkspaceDocumentList,
        WorkspaceExport,
    )
    from vks_api.prototype_contracts import PrototypeBindingResult, PrototypeContext, PrototypeEnvelope
    from vks_api.prototype_edit import BindingEdit
    from vks_api.prototype_previews import PreviewRead, PreviewResult

    uuid = {"type": "string", "format": "uuid"}
    key = {"type": "string", "pattern": r"^[a-z][a-z0-9._-]{0,95}$"}
    graph_path = {"graph_key": TypeAdapter(GraphKey).json_schema()}

    class OpenWorkspaceReceipt(BaseModel):
        analysis_set_id: UUID
        selection_version: int
        editable: bool

    class WorkspaceSnapshotReceipt(BaseModel):
        id: UUID
        release_no: str
        manifest_sha256: GraphDigest

    common = {"project_id": uuid, "action_key": key}
    context = {
        "type": "object",
        "properties": {
            **common,
            "page_key": key,
            "trigger_state_key": key,
            "analysis_set_id": uuid,
            "release_id": uuid,
            "policy": {"enum": ["valid", "outdated", "all"]},
        },
        "required": [*common, "page_key", "trigger_state_key"],
        "oneOf": [{"required": ["analysis_set_id"]}, {"required": ["release_id"]}],
        "additionalProperties": False,
    }
    binding = BindingEdit.model_json_schema()
    binding["properties"].update(
        common,
        selection_version={"type": "integer", "minimum": 1},
        idempotency_key={"type": "string", "minLength": 1, "maxLength": 128},
    )
    binding["required"].extend([*common, "selection_version", "idempotency_key"])

    def tool(
        name, title, description, model, *, write=False, result=dict, version=False,
        key_limit=128, idempotent=True, path_fields=None,
    ):
        schema = model.model_json_schema()
        schema["properties"]["project_id"] = uuid
        schema.setdefault("required", []).append("project_id")
        if path_fields:
            schema["properties"].update(path_fields)
            schema["required"].extend(path_fields)
        if write and key_limit is not None:
            schema["properties"]["idempotency_key"] = {"type": "string", "minLength": 1, "maxLength": key_limit}
            schema["required"].append("idempotency_key")
        if version:
            schema["properties"]["selection_version"] = {"type": "integer", "minimum": 1}
            schema["required"].append("selection_version")
        return {
            "name": name,
            "title": title,
            "description": description,
            "inputSchema": schema,
            "outputSchema": PrototypeEnvelope[result].model_json_schema(),
            "annotations": {
                "readOnlyHint": not write,
                "openWorldHint": False,
                **({"idempotentHint": idempotent} if write else {}),
            },
        }

    # The review projection uses the same required fields, enums, formats and
    # defaults as the full records for every field it exposes.
    def subset(model, *fields):
        return {key: (model.model_fields[key].annotation, model.model_fields[key]) for key in fields}

    review_gap = create_model(
        "ReviewIndexGap", __base__=GraphRecord,
        **subset(GraphGapOverviewItem, "key", "gap_id", "question", "status", "assessment_state", "review_reason",
                 "review_hold", "review_operation_id", "recovery_reason", "auto_updated"),
    )
    review_module = create_model(
        "ReviewIndexModule", __base__=GraphRecord, gaps=(list[review_gap], ...),
        **subset(GraphGapOverviewModule, "graph_key", "module_label", "has_graph", "release_id", "release_no",
                 "source_release_id", "source_release_no", "checklist_release_id", "checklist_release_no",
                 "dependency_status", "workspace_check"),
    )
    review_index = create_model(
        "GraphReviewIndex", __base__=GraphGapOverview, view=(Literal["review"], ...), modules=(list[review_module], ...),
    )
    unchanged = create_model(
        "GraphOverviewUnchanged", __base__=GraphRecord, unchanged=(Literal[True], ...),
        analysis_set_id=(UUID, ...), graph_read_digest=(GraphDigest, ...),
    )

    graph_overview = tool(
        "list_business_graphs",
        "查找关联图谱和资料缺口",
        "用 analysis_set_id 查询工作区图谱和当前缺口。批量核对题号和判断状态用 view=review，省略场景与证据，按题用 get_business_graph_gap 查详情。省略 view 返回完整图谱。工作区 review_hold 表示模型发送受限，保留原核实结果。unknown_scope 暂停发送，uncertain_send 或 inflight 隔离对应题，其他题独立预检。release_id 仅查冻结快照，有后续写入时 workspace_check 单列工作区状态。",
        GraphGenerationScope,
        result=GraphGapOverview | review_index | unchanged,
    )
    graph_overview["description"] += (
        "复查同一工作区同一视图可传上次 meta.graph_read_digest 作为 if_graph_digest。"
        "重新核对通过且内容未变时仅返回 unchanged=true、工作区和摘要，变化时返回当前内容。"
        "已知题号时，编辑者可传 review_batch（selection_version、1–8 个 gaps、可选 authoring_graph_key），"
        "在同一只读快照取得图谱、前 30 份文档、逐题详情及编写上下文。即使 data.unchanged，"
        "顶层 review_batch 也返回本次重新读取的结果。能直接读取 structuredContent 的批量客户端"
        "可指定 structured_only=true，成功时不再附带重复的 JSON 文本。"
    )
    overview_scope = graph_overview["inputSchema"]
    overview_scope["properties"].update(analysis_set_id=uuid, release_id=uuid, view={"type": "string", "enum": ["full", "review"]})
    overview_scope["properties"]["if_graph_digest"] = {
        **TypeAdapter(GraphDigest).json_schema(), "minLength": 64, "maxLength": 64,
    }
    batch = GraphReviewBatch.model_json_schema()
    overview_scope.setdefault("$defs", {}).update(batch.pop("$defs"))
    overview_scope["properties"]["review_batch"] = batch
    overview_scope["properties"]["structured_only"] = {"type": "boolean"}
    overview_scope["dependentRequired"] = {
        "if_graph_digest": ["analysis_set_id"], "review_batch": ["analysis_set_id"], "structured_only": ["review_batch"],
    }
    overview_scope["oneOf"] = [{"required": ["analysis_set_id"]}, {"required": ["release_id"]}]
    graph_overview["outputSchema"] = create_model(
        "GraphReviewResult", __base__=PrototypeEnvelope[GraphGapOverview | review_index | unchanged],
        review_batch=(GraphReviewItems, None),
    ).model_json_schema()

    diagnostics = [
        tool("inspect_business_graph", "检查业务图谱完整性",
             "检查当前工作区或保存版的业务链路、数据变化、异常和下游影响。可按模块、场景或步骤分页读取。",
             InspectionInput, result=Inspection),
        tool("get_business_graph_improvement_plan", "获取图谱及文档补充任务",
             "返回缺口、原文和源码线索。保存后用 workspace_check.analysis_set_id 复查，不传旧 release_id。",
             InspectionInput, result=Inspection),
    ]
    for item in diagnostics:
        item["inputSchema"]["properties"].update(analysis_set_id=uuid, release_id=uuid)
        item["inputSchema"]["oneOf"] = overview_scope["oneOf"]

    additions = [
        tool(
            "get_interactive_context",
            "读取交互目标的关联与文档",
            "读取准确草稿或保存版本的控件关联、可见文档和章节候选；返回保存所需的版本。",
            AssistanceInput,
            result=ToolContext,
        ),
        tool(
            "save_interactive_binding",
            "保存交互目标的关联文案",
            "共用 Studio 保存服务；修改时必须提交读取所得 binding_id、binding_version、point_revision_id 和 selection_version。保留不可变历史，相同幂等键可重试。",
            InteractiveBinding,
            write=True,
            version=True,
        ),
        tool(
            "get_workspace_document",
            "读取准确版本的文档",
            "读取准确文档修订及其章节。传 max_chars 可分页读取，section_revision_ids 可限定章节。",
            DocumentRead,
            result=DocumentPage | LegacyDocument,
        ),
        tool(
            "save_workspace_document",
            "保存文档新修订",
            "按 base_revision_id 和 row_version 保存新 Markdown；保留原始文件、历史修订与人工章节锁，相同幂等键可重试。",
            DocumentWrite,
            write=True,
        ),
        tool(
            "open_workspace",
            "打开项目当前资料",
            "打开 Studio 当前工作区，返回文档读取和保存所需的 analysis_set_id。项目无当前工作区时可由编辑者建立。",
            OpenWorkspace,
            write=True,
            key_limit=None,
            idempotent=False,
            result=OpenWorkspaceReceipt,
        ),
        tool(
            "list_workspace_documents",
            "查找当前资料的文档",
            "按标题或路径查找可读文档。可在固定版、带准确版本的保存视图或属性筛选中查询并用游标分页。",
            FilteredWorkspaceDocuments,
            result=WorkspaceDocumentList | QueryPage,
        ),
        tool(
            "save_workspace_snapshot",
            "保存当前资料版本",
            "将当前资料固定为不可变保存版本，保留日常编辑。建议传 expected_selection_version 锁定整个工作区，可另传 expected_documents 校验指定修订（最多 1000 篇）。返回保存版本 ID 和用于图谱写入的定位摘要，5.0 使用此版本的状态根摘要。",
            SaveMaterialVersion,
            write=True,
            key_limit=80,
            result=WorkspaceSnapshotReceipt,
        ),
        graph_overview,
        *diagnostics,
        tool(
            "get_business_graph_authoring",
            "读取图谱写入上下文",
            "使用目录中的保存版 release_id 读取图谱编辑稿。先检查 save_blockers 和 pending_evidence，逐项核对并替换或撤回全部旧引用后再保存。",
            GraphAuthoringRead,
            path_fields=graph_path,
            result=GraphAuthoringContext,
        ),
        tool("get_business_graph_gap", "查看单项业务缺口", "用工作区和 gap_id 回读核实依据、进度与当前缺项。receipt_comparison 对照历史提问并逐条检查原证据。候选位置仅供复核。",
             GapQuery, result=GraphGapOverviewItem),
        tool("submit_business_graph_gap_evidence", "追加缺口原文依据",
             "使用编辑稿版本和当前 gap_key，逐字引用当前工作区章节。preflight_only=true 仅检查来源和旧引用，返回 source_preflight，不保存或调用模型。补证按题保存，不迁移整图。进度填 progress_note。默认调用 Studio AI 核实，reassess=false 可只保存。发送前生成并保存 operation_id（UUID）。断线后使用 reassess_business_graph_gaps、相同图谱、原 operation_id 和 status_only=true 查询核实。回包给出 review_operation_id 时以它为准。仅保存时回读缺口，勿重复提交。",
             EvidenceSubmission, write=True, key_limit=None, idempotent=False, result=GraphGapOverviewItem),
        tool("reassess_business_graph_gaps", "重新核实业务缺口",
             "调用项目已配置的 Studio AI 核对图谱所引章节并更新工作区。明确单选可重评，多选跳过同输入已评估项，默认跳过已核实和依据未变的资料不足项。传 operation_id（UUID）防止断线重复发送。传 status_only=true 和原 operation_id 仅查询 operation_status，不调用模型。若返回 waiting_connection，等待 retry_after_seconds 后查原状态，携带原参数、原编号和最新 resume_token 仅续跑未发送项。结果不明禁止重发。usage_attempts 区分实际用量与估算。legacy_missing_receipt 表示缺少旧版回执，禁止重试，单独处理其他未隔离题。仅在 recoverable_attempt_ids 中选取一个作为 reconcile_attempt_id，沿用原操作及范围，单独恢复已留存的最终回执，不调用模型。未确认项保持隔离，明确继续其他未发送项时才能将最新 isolated_resume_token 作为 resume_token。检查 next_action 与 effective_now，历史回执不能代替当前结论。逐题检查 review_notice 和 review_receipt。模型引用格式错误时最多自动纠正一次，不触发图谱演进。",
             GapReview, write=True, key_limit=None, idempotent=False, result=GraphGapOverview),
        tool(
            "save_business_graph",
            "保存关联图谱",
            "用 base_graph_version 保存。已有图谱优先传 patch，首次传 graph，二选一。patch.upsert 按集合名和记录键局部修改，如 {\"steps\":{\"check\":{\"label\":\"核对\"}}}。remove 按集合名传删除键数组。可用 patch.gap_edits 按 gap_id 编辑 question、missing_evidence 或 progress_note，不能同时传 gaps。gaps 和嵌套数组整组替换。断线时原样重发，版本冲突先回读。返回 workspace_check 时已写入工作区，按其中的 analysis_set_id 和 graph_key 复查。原 release_id 是写入依据，冻结内容不变。",
            GraphAuthoringSave,
            write=True,
            key_limit=None,
            path_fields=graph_path,
            result=GraphAuthoringContext | GraphPatchReceipt,
        ),
        tool(
            "import_business_graph_supplements",
            "按正文导入图谱缺口补充资料",
            "在 documents 中直接提交每份 Markdown 的逻辑文件名和正文。按正文中的原图谱版本、原型和缺口编号校验，保存新资料版本并更新已匹配缺口；相同请求可用原幂等键重试。",
            InlineGraphSupplementRequest,
            write=True,
            key_limit=None,
            result=GraphSupplementResult,
        ),
        tool(
            "export_workspace_documents",
            "导出当前项目文档",
            "从草稿复制不可变导出快照，也可导出指定保存版本。readonly_html 可选 local_vectors 离线生成向量。返回任务，使用 get_job 取得下载地址。",
            WorkspaceExport,
            write=True,
        ),
        tool(
            "get_prototype_preview",
            "读取准确原型预览",
            "按已返回的定位器读取保存版本中的原型缩略图和 Studio 链接。无图时返回文字，查询不会启动采集。",
            PreviewRead,
            result=PreviewResult,
        ),
    ]
    document_tool = next(tool for tool in additions if tool["name"] == "list_workspace_documents")
    document_tool["inputSchema"]["oneOf"] = [{"required": ["analysis_set_id"]}, {"required": ["release_id"]}]
    return {
        "schema_version": "3.0-dev",
        "tools": [
            *additions,
            {
                "name": "get_prototype_action_context",
                "title": "读取原型动作与业务说明",
                "description": "读取准确版本、页面及触发状态中的可见业务点和原文章节。",
                "inputSchema": context,
                "outputSchema": PrototypeEnvelope[PrototypeContext].model_json_schema(),
                "annotations": {"readOnlyHint": True, "openWorldHint": False},
            },
            {
                "name": "save_business_point_binding",
                "title": "保存业务点与动作关联",
                "description": "按草稿版本直接保存业务点、适用状态和准确章节证据。相同幂等键可重试。",
                "inputSchema": binding,
                "outputSchema": PrototypeEnvelope[PrototypeBindingResult].model_json_schema(),
                "annotations": {"readOnlyHint": False, "idempotentHint": True, "openWorldHint": False},
            },
        ],
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vks-v3-contract-") as directory:
        os.environ.update(VKS_DATA_DIR=directory, VKS_DATABASE_URL="sqlite:///:memory:", VKS_TASK_MODE="external")
        for name, value in (("openapi_3.0.json", document(3)), ("mcp_tools.v3.json", mcp_document())):
            (Path(ROOT) / "packages/contracts" / name).write_text(
                json.dumps(value, ensure_ascii=False, indent=2) + "\n"
            )
