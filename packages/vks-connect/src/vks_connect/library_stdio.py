"""Serve cached first reads, then hand the same stdio session to the MCP SDK."""

import json
import sqlite3
import sys
from dataclasses import dataclass
from queue import Queue
from threading import Event, Lock, Thread

from .library_query_cache import ProjectionFallback
from .library_query_route import QueryRoute
from .library_tool_contract import CONTEXT, INSTRUCTIONS, SEARCH, SECTION, SERVER_NAME, SIDEBAR_TOOL, library_tool_data
from .sidebar_contract import (
    MIME_TYPE,
    is_sidebar_uri,
    sidebar_page,
    sidebar_resource,
    sidebar_resource_meta,
    supports_ui_extensions,
)

# Negotiate the versions exercised by the connector's stdio clients. The SDK
# handles negotiation for every other version.
PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
REPLAY_ID = "vks-sdk-initialize"


class Cancelled(Exception):
    pass


@dataclass
class Frame:
    line: str
    message: dict
    cancelled: Event | None


def valid_id(value):
    return type(value) in (int, str)


def parse(line):
    try:
        message = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return message if isinstance(message, dict) and message.get("jsonrpc") == "2.0" else {}


class StdioInput:
    def __init__(self):
        self.frames = Queue(maxsize=64)
        self.pending = {}
        self.lock = Lock()
        self.sdk = False
        Thread(target=self._read, daemon=True, name="vks-mcp-stdin").start()

    def _read(self):
        try:
            for line in sys.stdin:
                message = parse(line)
                token = None
                with self.lock:
                    if not self.sdk:
                        ident = message.get("id")
                        params = message.get("params")
                        if (
                            "id" not in message and message.get("method") == "notifications/cancelled"
                            and isinstance(params, dict) and valid_id(params.get("requestId"))
                        ):
                            pending = self.pending.get(params["requestId"])
                            if pending is not None:
                                pending.set()
                        if valid_id(ident) and ident not in self.pending:
                            token = self.pending[ident] = Event()
                self.frames.put(Frame(line, message, token))
        finally:
            self.frames.put(None)

    def complete(self, frame):
        if frame.cancelled is not None:
            with self.lock:
                self.pending.pop(frame.message["id"], None)

    def handoff(self, frame, initialize, initialized):
        with self.lock:
            self.sdk = True
            self.pending.clear()
        return SDKInput(self.frames, frame.line, initialize, initialized)


class SDKInput:
    def __init__(self, frames, deferred, initialize, initialized):
        self.frames = frames
        self.prefix = []
        if initialize is not None:
            self.prefix.append(json.dumps({**initialize, "id": REPLAY_ID}) + "\n")
            if initialized is not None:
                self.prefix.append(initialized)
        self.prefix.append(deferred)

    async def __aiter__(self):
        from anyio import to_thread

        for line in self.prefix:
            yield line
        while (frame := await to_thread.run_sync(self.frames.get, abandon_on_cancel=True)) is not None:
            yield frame.line


class SDKOutput:
    def __init__(self, replay):
        self.replay = replay

    async def write(self, line):
        if self.replay and parse(line).get("id") == REPLAY_ID:
            # The host already received the fast initialization response.
            self.replay = False
        else:
            sys.stdout.write(line)

    async def flush(self):
        sys.stdout.flush()


def encode(message):
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


def tool_reply(data):
    return {"content": [{"type": "text", "text": encode(data)}], "structuredContent": data, "isError": False}


def initializer(message, version, has_resources):
    params = message.get("params")
    if not isinstance(params, dict) or not isinstance(params.get("protocolVersion"), str):
        raise ProjectionFallback
    version_requested = params["protocolVersion"]
    client = params.get("clientInfo")
    if (
        version_requested not in PROTOCOLS or not isinstance(params.get("capabilities"), dict)
        or not isinstance(client, dict) or not all(isinstance(client.get(key), str) for key in ("name", "version"))
    ):
        raise ProjectionFallback
    capabilities = {"tools": {"listChanged": False}, "experimental": {}}
    if has_resources:
        capabilities["resources"] = {"subscribe": False, "listChanged": False}
    return {
        "protocolVersion": version_requested, "capabilities": capabilities,
        "serverInfo": {"name": SERVER_NAME, "version": version}, "instructions": INSTRUCTIONS,
    }


def read_params(params):
    """Read discovery and tool arguments with optional host metadata."""
    if not isinstance(params, dict):
        raise ProjectionFallback
    if "_meta" not in params:
        return params
    metadata = params["_meta"]
    if metadata is None:
        return {key: value for key, value in params.items() if key != "_meta"}
    if not isinstance(metadata, dict) or metadata.keys() - {"progressToken", "threadId"}:
        raise ProjectionFallback
    if "progressToken" in metadata and not valid_id(metadata["progressToken"]):
        raise ProjectionFallback
    if "threadId" in metadata and not isinstance(metadata["threadId"], str):
        raise ProjectionFallback
    return {key: value for key, value in params.items() if key != "_meta"}


def result(method, params, route, host, has_resources, app_ui, checkpoint):
    if not params:
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": library_tool_data(host, qoder_ui=app_ui)}
        if method == "resources/list" and has_resources:
            return {"resources": [sidebar_resource(offline=True)] if host != "qoder" or app_ui else []}
    if (method == "resources/read" and (host in ("legacy", "codex") or app_ui)
            and params.keys() == {"uri"} and is_sidebar_uri(params["uri"])):
        return {"contents": [{"uri": params["uri"], "mimeType": MIME_TYPE, "text": sidebar_page(offline=True),
                              "_meta": sidebar_resource_meta(host)}]}
    if method == "tools/call" and not params.keys() - {"name", "arguments"}:
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise ProjectionFallback
        if name in (SEARCH, SECTION) or (name == CONTEXT and not arguments):
            return tool_reply(route.call(name, arguments, host, app_ui, checkpoint))
        if name == SIDEBAR_TOOL and not arguments and (host in ("legacy", "codex") or app_ui):
            data = {"library": route.call(name, {}, host, app_ui, checkpoint)["data"]}
            if app_ui:
                return tool_reply({"data": {
                    "view": "library", "host": host, "native_picker": sys.platform == "darwin", **data,
                }})
            return {"content": [{"type": "text", "text": "打开 VKL 成品库工作台"}],
                    "_meta": {"vks/library": data}, "isError": False}
    raise ProjectionFallback


def serve_cached(preference, root, version, *, host):
    """Return replay streams when a request needs the full SDK backend."""
    incoming = StdioInput()
    initialize = initialized = None
    has_resources = host in ("codex", "legacy", "qoder")
    app_ui = False
    route = QueryRoute(preference, root)
    try:
        while (frame := incoming.frames.get()) is not None:
            message = frame.message
            method, params = message.get("method"), message.get("params", {})
            if "id" not in message and initialize is not None:
                if method == "notifications/initialized" and not params:
                    initialized = frame.line
                    continue
                if method == "notifications/cancelled" and isinstance(params, dict):
                    continue
            try:
                if (
                    frame.cancelled is None or not isinstance(params, dict)
                    or message.keys() - {"jsonrpc", "id", "method", "params"}
                ):
                    raise ProjectionFallback

                def checkpoint():
                    if frame.cancelled.is_set():
                        raise Cancelled

                checkpoint()
                if method == "server/discover" and initialize is None:
                    # This connector uses the SDK's initialize handshake. Codex
                    # probes stateless discovery first and retries with initialize.
                    response = {"error": {"code": -32602, "message": "Invalid request parameters", "data": ""}}
                elif initialize is None and method == "initialize":
                    data = initializer(message, version, has_resources)
                    initialize = message
                    app_ui = host == "qoder" and supports_ui_extensions(params["capabilities"].get("extensions"))
                    response = {"result": data}
                elif initialize is not None or method == "ping":
                    params = read_params(params)
                    if not params and (
                        method in ("prompts/list", "resources/templates/list")
                        or (method == "resources/list" and not has_resources)
                    ):
                        response = {"error": {"code": -32601, "message": "Method not found"}}
                    else:
                        response = {"result": result(method, params, route, host, has_resources, app_ui, checkpoint)}
                else:
                    raise ProjectionFallback
                checkpoint()
            except Cancelled:
                response = {"error": {"code": 0, "message": "Request cancelled"}}
            except (ProjectionFallback, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                if frame.cancelled is not None and frame.cancelled.is_set():
                    response = {"error": {"code": 0, "message": "Request cancelled"}}
                else:
                    return incoming.handoff(frame, initialize, initialized), SDKOutput(initialize is not None)
            finally:
                incoming.complete(frame)
            print(encode({"jsonrpc": "2.0", "id": message["id"], **response}), flush=True)
    finally:
        route.close()
    return None
