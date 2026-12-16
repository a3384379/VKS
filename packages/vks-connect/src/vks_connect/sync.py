"""MCP sync context is transport metadata, outside the business input hash."""

import re
from uuid import UUID

SYNC_TOOLS = ("begin_sync_session", "report_sync_progress", "complete_sync_session", "get_sync_session")
SYNC_WRITE_TOOLS = {
    "save_workspace_document", "save_workspace_snapshot", "save_named_version",
    "save_business_graph", "import_business_graph_supplements",
}
# Business idempotency keys travel as HTTP headers across both gateways.
IDEMPOTENCY_PATTERN = r"[!-~](?:[ -~]*[!-~])?"
IDEMPOTENCY_HELP = "idempotency_key 仅允许可打印 ASCII 字符，首尾不能有空格，建议使用 UUID。重试沿用同一个键。"


def validate_idempotency_key(key):
    from .gateway import tool_error

    if not isinstance(key, str) or not re.fullmatch(IDEMPOTENCY_PATTERN, key):
        raise tool_error("VKS_INVALID_INPUT", IDEMPOTENCY_HELP)


SYNC_OPERATION_PATTERN = r"[A-Za-z0-9_.:-]{1,90}"
SYNC_METADATA = {
    "vks/sync_id": "sync_session_id",
    "vks/operation_id": "sync_operation_id",
    "vks/optional": "sync_optional",
}


def merge_context(name, arguments, metadata):
    from .gateway import tool_error

    options = {}
    if isinstance(metadata, dict):
        options = {field: metadata[key] for key, field in SYNC_METADATA.items() if key in metadata}
    if options and name not in SYNC_WRITE_TOOLS:
        raise tool_error("VKS_INVALID_INPUT", "此工具不接受同步上下文")
    if name not in SYNC_WRITE_TOOLS:
        return arguments

    merged = dict(arguments)
    for field, value in options.items():
        if field == "sync_session_id":
            try:
                value = str(UUID(value))
                if field in merged:
                    merged[field] = str(UUID(merged[field]))
            except (ValueError, TypeError, AttributeError):
                raise tool_error("VKS_INVALID_INPUT", "同步会话标识无效") from None
        if field in merged and (type(merged[field]) is not type(value) or merged[field] != value):
            raise tool_error("VKS_STATE_CONFLICT", "两处同步上下文不一致")
        merged[field] = value
    if "sync_operation_id" in merged or "sync_optional" in merged:
        if not merged.get("sync_session_id"):
            raise tool_error("VKS_INVALID_INPUT", "同步操作必须指定同步会话")
    if "sync_operation_id" in merged:
        operation = merged["sync_operation_id"]
        if not isinstance(operation, str) or not re.fullmatch(SYNC_OPERATION_PATTERN, operation):
            raise tool_error("VKS_INVALID_INPUT", "同步操作标识无效")
    return merged
