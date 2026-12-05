"""Project-authorized views of the MCP registration sources."""

import json
import os
from functools import lru_cache
from hashlib import sha256
from typing import Literal

from fastapi import Depends, Query, Request

from .connector_source import ROOT
from .models import now
from .reading import ReadingService
from .service import DomainError
from .version import VERSION

PREFIX = "/api/v5/projects/{pid}/integrations"
Profile = Literal["all", "full", "requirements-readonly", "site", "sidebar", "offline", "baseline"]
PROFILES = {
    "full": ("完整网关", "bundled", "完整网关部署后可使用；实际操作还需项目、版本和对象授权。"),
    "requirements-readonly": ("在线只读", "bundled", "固定保存版本，连接器的安装版本及客户端筛选可能影响工具可见性。"),
    "site": ("Site 作者", "server", "通过私有 Site 的已授权写入入口使用。"),
    "sidebar": ("可选侧栏", "preset", "连接器配置 Studio 地址后才注册；窗口与定位动作在设备上运行。"),
    "offline": ("离线成品库", "preset", "本地选择成品库后使用；活动仅在设备上可见。"),
    "baseline": ("基础契约", "reference", "供旧目录调用方和契约对照使用。"),
}


def json_tool(tool):
    return tool.model_dump(mode="json", exclude_none=True)


@lru_cache(maxsize=len(PROFILES))
def manifest(profile):
    from vks_connect.gateway import FULL, REQUIREMENTS_READONLY, registered_tools
    from vks_connect.library_mcp import library_tools
    from vks_connect.sidebar import sidebar_actions, sidebar_tool

    from .mcp_gateway import CATALOG, TOOLS
    from .site_mcp import authoring_tools

    if profile in (FULL, REQUIREMENTS_READONLY):
        items = [json_tool(tool) for tool in registered_tools(profile)]
    elif profile == "site":
        items = list(authoring_tools().values())
    elif profile == "sidebar":
        items = [json_tool(tool) for tool in [sidebar_tool(), *sidebar_actions().values()]]
    elif profile == "offline":
        items = [json_tool(tool) for tool in library_tools()]
    else:
        items = json.loads((ROOT / "packages/contracts/mcp_tools.json").read_text())["tools"]
    tools = {
        tool["name"]: {**tool, "required_scopes": TOOLS.get(tool["name"], {}).get("required_scopes", [])}
        if profile in (FULL, REQUIREMENTS_READONLY, "site") else tool
        for tool in items
    }
    label, source, note = PROFILES[profile]
    digest = sha256(json.dumps(tools, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    info = {
        "profile": profile, "label": label, "source": source, "note": note,
        "version": VERSION, "contract_version": CATALOG["schema_version"], "digest": digest,
        "tool_count": len(tools),
        "resource_count": len(CATALOG.get("resources", [])) if profile == FULL else 0,
        "prompt_count": len(CATALOG.get("prompts", [])) if profile == FULL else 0,
    }
    return info, tools


@lru_cache(maxsize=1)
def directories():
    counts, entries = [], {}
    for profile in PROFILES:
        info, tools = manifest(profile)
        counts.append({"profile": profile, "label": info["label"], "tool_count": len(tools)})
        for name in tools:
            entries.setdefault(name, []).append(profile)
    return counts, entries


def summary(service, session, actor, pid, tool, source):
    annotations = tool.get("annotations", {})
    scopes = tool.get("required_scopes", [])
    can_attempt = None
    if source in ("server", "bundled") and scopes:
        can_attempt = all(service._can(session, actor, pid, scope) for scope in scopes)
    return {
        "name": tool["name"], "description": tool.get("description", ""),
        "read_only": annotations.get("readOnlyHint"), "required_scopes": scopes, "can_attempt": can_attempt,
    }


def install_integration_catalog(app, service, actor, envelope):
    actor_dependency = Depends(actor)
    reading = ReadingService(service)

    def active():
        if os.getenv("VKS_INTEGRATION_CATALOG", "1") != "1":
            raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "接入目录暂未启用", 503)

    @app.get(PREFIX + "/catalog")
    def catalog(
        pid: str, request: Request, profile: Profile = "full",
        query: str = Query("", max_length=160), offset: int = Query(0, ge=0, le=10000),
        limit: int = Query(30, ge=1, le=100), a=actor_dependency,
    ):
        with reading.db() as session:
            service.require(session, a, pid)
            active()
            profiles, entries = directories()
            needle = query.strip().casefold()
            if profile == "all":
                matches = []
                for name, available in entries.items():
                    variants = [(manifest(key)[0]["source"], manifest(key)[1][name]) for key in available]
                    if needle not in name.casefold() and not any(
                        needle in tool.get("description", "").casefold() for _, tool in variants
                    ):
                        continue
                    matches.append((name, variants))

                tools = []
                for name, variants in matches[offset:offset + limit]:
                    source, primary = variants[0]
                    row = summary(service, session, a, pid, primary, source)
                    effects = {tool.get("annotations", {}).get("readOnlyHint") for _, tool in variants}
                    tools.append({**row, "read_only": row["read_only"] if len(effects) == 1 else None,
                                  "entries": entries[name]})
                info = {**manifest("full")[0], "profile": "all", "label": "全部入口", "tool_count": len(entries),
                        "source": "combined", "note": "同名工具只显示一次，可在详情中切换适用入口。"}
                total = len(matches)
            else:
                info, registered = manifest(profile)
                matches = [tool for name, tool in registered.items()
                           if needle in name.casefold() or needle in tool.get("description", "").casefold()]
                tools = [{**summary(service, session, a, pid, tool, info["source"]), "entries": entries[tool["name"]]}
                         for tool in matches[offset:offset + limit]]
                total = len(matches)
            return envelope(request, {
                "manifest": {**info, "checked_at": now()}, "profiles": profiles, "tools": tools,
                "total": total, "next_offset": offset + limit if offset + limit < total else None,
            })

    @app.get(PREFIX + "/catalog/tools/{name}")
    def tool_detail(pid: str, name: str, request: Request, profile: Profile = "full", a=actor_dependency):
        with reading.db() as session:
            service.require(session, a, pid)
            active()
            profiles, entries = directories()
            available = entries.get(name, [])
            if profile == "all":
                if not available:
                    raise DomainError("VKS_NOT_FOUND", "目录未注册该工具", 404)
                profile = available[0]
            info, tools = manifest(profile)
            tool = tools.get(name)
            if tool is None:
                raise DomainError("VKS_NOT_FOUND", "此入口未注册该工具", 404)
            return envelope(request, {
                "manifest": {**info, "checked_at": now()}, **summary(service, session, a, pid, tool, info["source"]),
                "entries": [row for row in profiles if row["profile"] in available],
                "input_schema": tool["inputSchema"], "output_schema": tool.get("outputSchema"),
                "annotations": tool.get("annotations", {}),
            })
