"""Freeze VKS 5.0 public REST and MCP contracts."""

import json
import os
import tempfile
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

if __package__:
    from .freeze_v2_contracts import ROOT, document
else:
    from freeze_v2_contracts import ROOT, document


def mcp_document():
    from vks_api.integration_sync import EventView, SyncBegin, SyncComplete, SyncProgress, SyncView
    from vks_api.prototype_contracts import PrototypeEnvelope
    from vks_api.versioning.contracts import (
        DocumentSnippet,
        ObjectHistory,
        RestorePlanOutput,
        RestoreResult,
        VersionComparison,
        VersionComparisonTask,
        VersionHistory,
        VersionInfo,
        VersionSearch,
    )
    from vks_api.versioning.routes import ComparisonInput, RestoreConfirmation, RestoreInput, VersionName

    class Input(BaseModel):
        model_config = ConfigDict(extra="forbid")

    class Context(Input):
        commit_id: str | None = Field(default=None, min_length=1, max_length=36)
        release_id: str | None = Field(default=None, min_length=1, max_length=36)
        selector: Literal["latest_saved", "default"] | None = None

    class History(Input):
        after: str | None = Field(default=None, max_length=77)
        limit: int = Field(default=50, ge=1, le=100)

    class Changes(Input):
        commit_id: str = Field(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
        offset: int = Field(default=0, ge=0, le=500000)
        limit: int = Field(default=100, ge=1, le=100)

    class ComparisonPage(Input):
        job_id: str = Field(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
        offset: int = Field(default=0, ge=0, le=500000)
        limit: int = Field(default=100, ge=1, le=200)

    class Object(Input):
        stable_id: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
        before: int | None = Field(default=None, ge=1)
        limit: int = Field(default=50, ge=1, le=100)

    class ReadDocument(Input):
        document_id: str = Field(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
        commit_id: str | None = Field(default=None, min_length=1, max_length=36)
        release_id: str | None = Field(default=None, min_length=1, max_length=36)
        section_revision_id: str | None = Field(default=None, min_length=1, max_length=96)
        offset: int = Field(default=0, ge=0)
        max_chars: int = Field(default=12000, ge=100, le=30000)

    class Name(VersionName):
        workspace_generation: int = Field(ge=0)

    class Search(Input):
        commit_id: str | None = Field(default=None, min_length=1, max_length=36)
        release_id: str | None = Field(default=None, min_length=1, max_length=36)
        query: str = Field(min_length=1, max_length=2000)
        limit: int = Field(default=20, ge=1, le=50)
        retrieval_mode: Literal["keyword", "hybrid"] = "keyword"

    class Prepare(RestoreInput):
        workspace_generation: int = Field(ge=0)

    class Apply(RestoreConfirmation):
        plan_id: str = Field(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

    class SyncReference(Input):
        sync_session_id: UUID
        offset: int = Field(default=0, ge=0, le=10000)
        events_offset: int | None = Field(default=None, ge=0, le=10000)
        changes_offset: int | None = Field(default=None, ge=0, le=10000)
        failures_offset: int | None = Field(default=None, ge=0, le=10000)

    class Progress(SyncProgress):
        sync_session_id: UUID

    class Complete(SyncComplete):
        sync_session_id: UUID

    def tool(name, description, input_type, output, *, write=False, key=False, scope_choice=(), named_reader=False,
             required_scopes=None):
        schema = input_type.model_json_schema()
        schema.setdefault("required", []).append("project_id")
        schema["properties"]["project_id"] = {"type": "string", "format": "uuid"}
        if key:
            schema["properties"]["idempotency_key"] = {"type": "string", "minLength": 1, "maxLength": 90}
            schema["required"].append("idempotency_key")
        if scope_choice:
            schema["oneOf"] = [{"required": [item]} for item in scope_choice]
        return {
            "name": name,
            "description": description,
            "required_scopes": required_scopes or (
                ["knowledge:read"] if named_reader
                else ["knowledge:edit" if write else "knowledge:read", "source:read", "trace:read"]
            ),
            "inputSchema": schema,
            "outputSchema": PrototypeEnvelope[output].model_json_schema(),
            "annotations": {"readOnlyHint": not write, "openWorldHint": False, "idempotentHint": key},
        }

    return {
        "schema_version": "5.2-dev",
        "tools": [
            tool("begin_sync_session", "使用获准编辑的项目凭据开启资料同步，首次使用自动识别客户端。重试使用原幂等键。",
                 SyncBegin, SyncView, write=True, key=True, required_scopes=["knowledge:edit"]),
            tool("report_sync_progress", "记录本机同步阶段；有明确分母时可提供完成数。",
                 Progress, EventView, write=True, required_scopes=["knowledge:edit"]),
            tool("complete_sync_session", "封口同步，待已登记的后台任务结束后核实结果。",
                 Complete, SyncView, write=True, required_scopes=["knowledge:edit"]),
            tool("get_sync_session", "读取本次同步的阶段和有权访问的实际回执。graph_scan 为独立后台任务，请按 job_state 确认执行状态，同步完成不代表已演进。",
                 SyncReference, SyncView, named_reader=True),
            tool(
                "get_project_version_context",
                "解析 5.0 命名或默认阅读版本，后续固定返回的版本身份。解析自动提交另需来源与追踪读取权限。",
                Context,
                VersionInfo,
                named_reader=True,
            ),
            tool("list_project_versions", "按准确游标列出自动提交与命名版本。", History, VersionHistory),
            tool("get_version_changes", "读取一条自动提交相对父提交的变化。", Changes, VersionComparison),
            tool(
                "compare_versions",
                "比较同一项目的两个准确版本。返回 job_id 时，通过 get_version_comparison 查询结果。",
                ComparisonInput,
                VersionComparison | VersionComparisonTask,
            ),
            tool(
                "get_version_comparison",
                "查询版本对比任务状态，按偏移分页读取完成后的差异。",
                ComparisonPage,
                VersionComparison | VersionComparisonTask,
            ),
            tool("get_object_history", "读取稳定对象涉及的版本记录。", Object, ObjectHistory),
            tool(
                "read_version_document",
                "分段回读指定版本的原文，可指定命中的章节修订。按自动提交读取另需来源与追踪读取权限。",
                ReadDocument,
                DocumentSnippet,
                scope_choice=("commit_id", "release_id"),
                named_reader=True,
            ),
            tool(
                "search_version_documents",
                "检索指定命名版本中有权访问的文档和章节。按自动提交检索另需来源与追踪读取权限。",
                Search,
                VersionSearch,
                scope_choice=("commit_id", "release_id"),
                named_reader=True,
            ),
            tool("save_named_version", "给指定提交或当前状态命名。", Name, VersionInfo, write=True, key=True),
            tool(
                "prepare_version_restore",
                "在准确工作区代次下计算恢复对象和影响。",
                Prepare,
                RestorePlanOutput,
                write=True,
            ),
            tool(
                "apply_version_restore",
                "核对计划后恢复到工作区并追加操作记录。大范围恢复返回后台任务 ID，可用 get_job 查询进度和恢复提交。",
                Apply,
                RestoreResult,
                write=True,
                key=True,
            ),
        ],
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vks-v5-contract-") as temporary:
        os.environ.update(VKS_DATA_DIR=temporary, VKS_DATABASE_URL="sqlite:///:memory:", VKS_TASK_MODE="external")
        for name, value in (("openapi_5.0.json", document(5)), ("mcp_tools.v5.json", mcp_document())):
            (ROOT / "packages" / "contracts" / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
