"""Shared discovery descriptors for the offline connector and MCP App."""

from base64 import b64encode
from functools import cache
from pathlib import Path

SIDEBAR_TOOL = "open_vks_workspace"
SIDEBAR_URI = "ui://vks/workspace.html"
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


def sidebar_resource():
    return {"name": "vks-workspace", "title": "VKS", "uri": SIDEBAR_URI, "mimeType": MIME_TYPE}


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
def sidebar_page():
    from importlib.resources import files

    page = files("vks_connect").joinpath("sidebar.html").read_text(encoding="utf-8")
    js, css = markdown_assets()
    return page.replace("<!-- markdown-css -->", f"<style>{css}</style>").replace(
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
