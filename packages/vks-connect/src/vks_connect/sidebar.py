"""The local Codex MCP App for opening the VKS read-only workspace."""

import os
import re
import sys
from urllib.parse import urlsplit, urlunsplit

import anyio
from mcp import types
from mcp.server.lowlevel.helper_types import ReadResourceContents

from .config import validate_url
from .sidebar_contract import (
    IMAGE_MAX_BYTES as IMAGE_MAX_BYTES,
    RASTER_TYPES as RASTER_TYPES,
    SIDEBAR_TOOL as SIDEBAR_TOOL,
    SIDEBAR_URI as SIDEBAR_URI,
    UI_EXTENSION as UI_EXTENSION,
    markdown_assets as markdown_assets,
    MIME_TYPE, is_sidebar_uri, sidebar_action_data, sidebar_page,
    sidebar_resource, sidebar_resource_meta, sidebar_tool_data,
    supports_ui_extensions,
)

STUDIO_TOOL = "open_vks_studio"
IMAGE_TOOL = "read_vks_document_image"
ID_PATTERN = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
STUDIO_FRAGMENT = re.compile(
    rf"project={ID_PATTERN}&release={ID_PATTERN}&view=documents"
    rf"(?:&doc={ID_PATTERN}&section={ID_PATTERN}&reader=standard)?"
    rf"|project={ID_PATTERN}&view=versions&version_tab=history&version_read=yes"
    rf"&selected_release={ID_PATTERN}(?:&history_domain=documents&history_object={ID_PATTERN})?"
)
def sidebar_tool(host="codex"):
    return types.Tool.model_validate(sidebar_tool_data(host))


def sidebar_actions():
    return {
        STUDIO_TOOL: sidebar_action(
            STUDIO_TOOL,
            "在系统浏览器打开已配置的 VKS Studio。",
            {"fragment": {"type": "string", "maxLength": 240}},
            ["fragment"],
        ),
        IMAGE_TOOL: sidebar_action(
            IMAGE_TOOL,
            "读取保存版本中的文档图片。",
            {
                **{
                    name: {"type": "string", "pattern": f"^{ID_PATTERN}$"}
                    for name in (
                        "project_id",
                        "release_id",
                        "document_id",
                        "document_revision_id",
                    )
                },
                "path": {"type": "string", "minLength": 1, "maxLength": 2048},
            },
            ["release_id", "document_id", "document_revision_id", "path"],
        ),
    }


def sidebar_action(name, description, properties, required, **options):
    return types.Tool.model_validate(sidebar_action_data(name, description, properties, required, **options))


async def open_browser_url(url):
    if sys.platform == "win32":
        await anyio.to_thread.run_sync(os.startfile, url)
    else:
        launcher = "/usr/bin/open" if sys.platform == "darwin" else "xdg-open"
        arguments = ["-u", url] if sys.platform == "darwin" and url.startswith("file:") else [url]
        with anyio.fail_after(8):
            await anyio.run_process([launcher, *arguments], stdin=None)


async def open_studio(base_url, fragment):
    if fragment and not STUDIO_FRAGMENT.fullmatch(fragment):
        raise ValueError("Studio 链接格式无效")
    base = urlsplit(validate_url(base_url, "Studio"))
    url = urlunsplit((base.scheme, base.netloc, "/", "", fragment))
    await open_browser_url(url)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="已请求系统打开 Studio")],
        structuredContent={"data": {"requested": True}},
    )


def supports_ui(capabilities):
    return supports_ui_extensions(getattr(capabilities, "extensions", None))


def register_sidebar(server, *, host="codex", available=lambda: True, offline=False):
    @server.list_resources()
    async def list_resources():
        if not available():
            return []
        return [types.Resource.model_validate(sidebar_resource(offline=offline))]

    @server.read_resource()
    async def read_resource(uri):
        if not available() or not is_sidebar_uri(str(uri)):
            raise ValueError("VKS_NOT_FOUND")
        return [
            ReadResourceContents(
                sidebar_page(offline=offline),
                MIME_TYPE,
                meta=sidebar_resource_meta(host),
            )
        ]


async def launch_sidebar(bridge, default_project_id, studio_base_url):
    projects = await bridge.dispatch("list_projects", {"limit": 100})
    visible = [{"id": item["id"], "name": item["name"]} for item in projects["data"]]
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="打开 VKS 知识工作台")],
        _meta={
            "vks/workspace": {
                "projects": visible,
                "defaultProjectId": default_project_id,
                "studioBaseUrl": studio_base_url,
            },
        },
    )
