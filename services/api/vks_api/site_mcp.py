"""Expose the document and graph authoring tools through the private Site."""

import json

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.requests import ClientDisconnect

from .connector_source import ROOT  # noqa: F401 - make the connector available

# isort: split
from vks_connect.sync import SYNC_TOOLS, merge_context, validate_idempotency_key

# isort: split
from .integration_requests import code_or_none, observe_site
from .service import DomainError

AUTHORING_TOOLS = (
    "configure_knowledge_maintenance",
    "list_projects",
    "open_workspace",
    "list_workspace_documents",
    "get_workspace_document",
    "save_workspace_document",
    "save_workspace_snapshot",
    "list_business_graphs",
    "inspect_business_graph",
    "get_business_graph_improvement_plan",
    "get_business_graph_authoring",
    "save_business_graph",
    "get_business_graph_gap", "submit_business_graph_gap_evidence", "reassess_business_graph_gaps", "import_business_graph_supplements",
    *SYNC_TOOLS,
)
SITE_PROTOCOL = "2026-07-28"
CLIENT_PROTOCOLS = (SITE_PROTOCOL, "2025-11-25", "2025-06-18", "2025-03-26")
MAX_REQUEST = 8 * 1024 * 1024


def rpc_error(request_id, code, message):
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


async def rpc_request(request):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > MAX_REQUEST:
            raise DomainError("VKS_LIMIT_EXCEEDED", "文档或图谱超过请求大小上限", 413)
    return json.loads(data)


def tool_reply(value, *, error=False, structured_only=False):
    from mcp.types import CallToolResult, TextContent

    content = []
    if error or not structured_only:
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        content.append(TextContent(type="text", text=serialized))
    return CallToolResult(
        isError=error, content=content, structuredContent=value,
    ).model_dump(mode="json", exclude_none=True)


def authoring_tools():
    from .mcp_gateway import TOOLS

    return {name: TOOLS[name] for name in AUTHORING_TOOLS if name in TOOLS}


def install_site_mcp(app):
    # Freeze scripts can import the API while updating the MCP catalog.
    # Resolve the same catalog as the stdio and Streamable HTTP server at runtime.
    @app.post("/api/v3/site-mcp", include_in_schema=False)
    async def site_mcp(request: Request):
        from jsonschema import Draft202012Validator, FormatChecker

        from .mcp_gateway import TOOLS, APIBridge, GatewayError, public_projection

        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return rpc_error(None, -32600, "Expected application/json")
        try:
            call = await rpc_request(request)
        except ClientDisconnect:
            return Response(status_code=499)
        except (ValueError, RecursionError):
            return rpc_error(None, -32700, "Invalid JSON")
        if not isinstance(call, dict) or call.get("jsonrpc") != "2.0" or not isinstance(call.get("method"), str):
            return rpc_error(None, -32600, "Invalid request")
        request_id = call.get("id")
        if request_id is not None and type(request_id) not in (int, str):
            return rpc_error(None, -32600, "Invalid request id")
        method = call["method"]
        if "id" not in call:
            return Response(status_code=202)
        params = call.get("params", {})
        if not isinstance(params, dict):
            return rpc_error(request_id, -32602, "Invalid params")

        if method == "server/discover":
            result = {"supportedVersions": [SITE_PROTOCOL], "capabilities": {"tools": {}}}
        elif method == "initialize":
            requested = params.get("protocolVersion")
            result = {
                "protocolVersion": requested if requested in CLIENT_PROTOCOLS else "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "vks-site-authoring", "version": app.version},
                "instructions": "用当前工作区更新 Markdown 后保存新版本。图谱只能引用该保存版的准确章节。",
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": list(authoring_tools().values())}
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(name, str) or name not in authoring_tools() or not isinstance(arguments, dict):
                return rpc_error(request_id, -32602, "Unknown authoring tool")
            try:
                arguments = merge_context(name, arguments, params.get("_meta"))
            except GatewayError:
                return rpc_error(request_id, -32602, "Invalid sync context")
            if "idempotency_key" in arguments:
                try:
                    validate_idempotency_key(arguments["idempotency_key"])
                except GatewayError as error:
                    result = tool_reply({"error": error.error}, error=True)
                    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": result})
            spec = TOOLS[name]
            checker = FormatChecker()
            if not Draft202012Validator(spec["inputSchema"], format_checker=checker).is_valid(arguments):
                return rpc_error(request_id, -32602, "Arguments do not match this tool")
            auth = request.headers.get("authorization", "")
            if not auth.startswith("Bearer ") or not auth[7:].strip():
                raise DomainError("VKS_UNAUTHENTICATED", "请连接有项目权限的 VKS 凭据", 401)
            bridge = APIBridge("http://127.0.0.1", auth[7:], transport=httpx.ASGITransport(app=app))
            with observe_site(app.state.integration_requests, name) as observation:
                try:
                    value = public_projection(await bridge.dispatch(name, arguments), spec["outputSchema"])
                    if not Draft202012Validator(spec["outputSchema"], format_checker=checker).is_valid(value):
                        raise GatewayError({"code": "VKS_CONTRACT_MISMATCH", "message": "服务结果不符合工具契约"})
                    single = name == "list_business_graphs" and arguments.get("structured_only") is True
                    result = tool_reply(value, structured_only=single)
                except GatewayError as error:
                    observation.error_code = code_or_none(error.error.get("code")) or "VKS_TOOL_FAILED"
                    if error.error.get("code") == "VKS_UNAUTHENTICATED":
                        observation.status = 401
                        raise DomainError("VKS_UNAUTHENTICATED", "VKS 凭据无效或已过期", 401) from error
                    result = tool_reply({"error": {**error.error, "request_id": observation.id}}, error=True)
                except Exception:  # noqa: BLE001 - keep internal exceptions out of the MCP transport
                    observation.error_code = "VKS_INTERNAL_ERROR"
                    observation.status = 500
                    result = tool_reply({"error": {
                        "code": observation.error_code, "request_id": observation.id, "retryable": False,
                        "message": "工具未取得完整结果，请先核对工作区和原操作回执。",
                    }}, error=True)
        else:
            return rpc_error(request_id, -32601, "Method not found")
        response = JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": result})
        if method == "tools/call" and result.get("content") == [] and result.get("isError") is False:
            response.headers["X-VKS-MCP-Layout"] = "structured-only"
        return response
