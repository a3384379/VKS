"""MCP sync context is transport metadata, outside the business input hash."""

from uuid import UUID

SYNC_TOOLS = ("begin_sync_session", "report_sync_progress", "complete_sync_session", "get_sync_session")
SYNC_WRITE_TOOLS = {
    "save_workspace_document", "save_workspace_snapshot", "save_named_version",
    "save_business_graph", "import_business_graph_supplements",
}
SYNC_META = "vks/sync_id"


def merge_context(name, arguments, metadata):
    from .gateway import tool_error

    reference = metadata.get(SYNC_META) if isinstance(metadata, dict) else None
    if reference is None:
        return arguments
    if name not in SYNC_WRITE_TOOLS:
        raise tool_error("VKS_INVALID_INPUT", "此工具不接受同步上下文")
    try:
        reference = str(UUID(reference))
        explicit = arguments.get("sync_session_id")
        if explicit is not None and str(UUID(explicit)) != reference:
            raise tool_error("VKS_STATE_CONFLICT", "两处同步会话标识不一致")
    except (ValueError, TypeError, AttributeError):
        raise tool_error("VKS_INVALID_INPUT", "同步会话标识无效") from None
    return {**arguments, "sync_session_id": reference}
