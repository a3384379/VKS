"""Shared discovery descriptors for the offline connector and MCP App."""

import re
from base64 import b64encode
from functools import cache
from pathlib import Path

from .version import CONNECTOR_VERSION

SIDEBAR_TOOL = "open_vks_workspace"
SIDEBAR_URI = f"ui://vks/workspace-{CONNECTOR_VERSION}.html"
SIDEBAR_URI_PATTERN = re.compile(r"ui://vks/workspace(?:-[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[0-9]+)?)?\.html")
RASTER_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
IMAGE_MAX_BYTES = 2 * 1024 * 1024
MIME_TYPE = "text/html;profile=mcp-app"
UI_EXTENSION = "io.modelcontextprotocol/ui"
MARKDOWN_ASSETS = ("markdown-vendor.js", "markdown-vendor.css", "markdown-licenses.txt")

ICON = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="8" fill="#176b57"/><path d="m8 9 8 15 8-15" fill="none" stroke="#fff" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/></svg>"""


def sidebar_tool_data(host="codex"):
    return dict(
        name=SIDEBAR_TOOL,
        title="VKS",
        description=f"在 {'Qoder' if host == 'qoder' else 'Codex'} 左栏打开版本固定的 VKS 知识检索面板。",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations=dict(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
        icons=[{"src": "data:image/svg+xml;base64," + b64encode(ICON).decode(), "mimeType": "image/svg+xml"}],
        _meta={
            "ui": {"resourceUri": SIDEBAR_URI, "visibility": ["app"]},
            f"{'qoder' if host == 'qoder' else 'openai'}/ui": {"entrypoints": [{"type": "global"}]},
        },
    )


def sidebar_action_data(name, description, properties, required, *, model_visible=False, read_only=True, open_world=False):
    return dict(
        name=name,
        description=description,
        inputSchema={"type": "object", "properties": properties, "required": required, "additionalProperties": False},
        annotations=dict(readOnlyHint=read_only, destructiveHint=False, openWorldHint=open_world),
        _meta={"ui": {"visibility": ["app", "model"] if model_visible else ["app"]}},
    )


def supports_ui_extensions(extensions):
    entry = extensions.get(UI_EXTENSION) if isinstance(extensions, dict) else None
    types_supported = entry.get("mimeTypes") if isinstance(entry, dict) else None
    return isinstance(types_supported, list) and MIME_TYPE in types_supported


def sidebar_resource(*, offline=False):
    if offline:
        return {"name": "vkl-workspace", "title": "VKL", "uri": SIDEBAR_URI, "mimeType": MIME_TYPE}
    return {"name": "vks-workspace", "title": "VKS", "uri": SIDEBAR_URI, "mimeType": MIME_TYPE}


def is_sidebar_uri(uri):
    # Existing conversations can reference the resource that was discovered before an upgrade.
    return isinstance(uri, str) and SIDEBAR_URI_PATTERN.fullmatch(uri) is not None


@cache
def markdown_assets():
    from importlib.resources import files

    package = files("vks_connect")
    assets = package
    if not assets.joinpath(MARKDOWN_ASSETS[0]).is_file():
        # Editable development installs share the canonical checked-in reader assets.
        assets = Path(__file__).resolve().parents[4] / "services/api/vks_api/reader_assets"
    return tuple(assets.joinpath(name).read_text(encoding="utf-8") for name in MARKDOWN_ASSETS[:2])


@cache
def sidebar_page(*, offline=False):
    from importlib.resources import files

    page = files("vks_connect").joinpath("sidebar.html").read_text(encoding="utf-8")
    js, css = markdown_assets()
    # The host theme must win over article selectors, including those with IDs.
    css = "@layer reader {" + css + "}"
    if offline:
        page = page.replace("VKS 知识工作台", "VKL 离线成品库").replace('appInfo: {name: "VKS"', 'appInfo: {name: "VKL"')
    return page.replace("__VKS_CONNECTOR_VERSION__", CONNECTOR_VERSION, 1).replace(
        "<!-- markdown-css -->", f"<style>{css}</style>"
    ).replace(
        "<!-- markdown-js -->", f"<script>{js}</script>"
    )


def sidebar_resource_meta(host):
    namespace = "qoder" if host == "qoder" else "openai"
    return {
        "ui": {
            "prefersBorder": False,
            "csp": {"connectDomains": [], "resourceDomains": [], "frameDomains": []},
        },
        f"{namespace}/ui": {"preferredDisplayMode": "fullscreen", "availableDisplayModes": ["fullscreen"]},
    }
