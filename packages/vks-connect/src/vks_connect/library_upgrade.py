"""Local post-install MCP checks and transactional Codex marketplace upgrades."""

import asyncio
import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path

from .config import connection_path, default_directory
from .library_install import upgrade_lock

MARKET = "vks-local"
PLUGIN_ID = "vks@vks-local"
TIMEOUT = 30


def verify_library_entry(entry, preference, *, cwd=None, version=None):
    """Check the stdio tools and read a chapter when the profile has a selection."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    selected = preference.exists()
    config_dir = preference.parent
    env = {**entry.get("env", {}), "VKS_CONNECT_CONFIG_DIR": str(config_dir), "VKS_CONNECT_LIBRARY_CACHE": "off"}
    parameters = StdioServerParameters(command=entry["command"], args=entry["args"], cwd=cwd, env=env)

    async def probe():
        with open(os.devnull, "w", encoding="utf-8") as errors:
            async with asyncio.timeout(TIMEOUT):
                async with stdio_client(parameters, errlog=errors) as (reader, writer), ClientSession(
                    reader, writer, read_timeout_seconds=timedelta(seconds=TIMEOUT),
                ) as client:
                    initialized = await client.initialize()
                    if version and initialized.serverInfo.version != version:
                        raise ValueError("连接器报告的版本与候选包不一致。")
                    tools = {item.name for item in (await client.list_tools()).tools}
                    if not {"get_vks_library_context", "search_vks_library", "read_vks_library_section"} <= tools:
                        raise ValueError("新版 MCP 缺少成品库读取工具。")
                    reply = await client.call_tool("get_vks_library_context", {})
                    payload = reply.structuredContent or {}
                    if selected:
                        ref = payload.get("data", {}).get("library_ref")
                        if reply.isError or not isinstance(ref, str) or len(ref) != 64:
                            raise ValueError("新版 MCP 未能读取已选成品库。")
                        return ref
                    if not reply.isError or payload.get("error", {}).get("code") != "VKS_LIBRARY_UNAVAILABLE":
                        raise ValueError("新版 MCP 的空选库状态异常。")
                    return None

    try:
        expected_ref = asyncio.run(probe())
    except Exception as error:
        raise ValueError("新版连接器未通过本机 MCP 启动、工具发现或成品库回读检查。") from error
    if not selected:
        return

    # Reuse the existing offline doctor to read the first chapter without
    # guessing a search term or invoking a model.
    doctor = [entry["command"], "--config-dir", str(config_dir), "library", "doctor",
              "--library-profile", preference.name.removesuffix(".library.json")]
    try:
        result = subprocess.run(
            doctor, cwd=cwd, env={**os.environ, **env}, capture_output=True, check=True, timeout=TIMEOUT,
        )
        content = json.loads(result.stdout)
        if content["library_ref"] != expected_ref or content["local_check"]["ok"] is not True:
            raise ValueError("成品库选择或指纹在升级自检期间发生变化。")
        if content["section_count"] and content["local_check"]["section_read"] is not True:
            raise ValueError("新版连接器未能回读章节正文。")
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        raise ValueError("新版连接器未通过本机原文回读检查。") from error


def _package(root):
    manifest = root / ".agents/plugins/marketplace.json"
    market = json.loads(manifest.read_text(encoding="utf-8"))
    if market.get("name") != MARKET or len(market.get("plugins", [])) != 1:
        raise ValueError("请选择官方 VKS 本地候选包的解压目录。")
    desc = market["plugins"][0]
    source = desc.get("source", {})
    if desc.get("name") != "vks" or source.get("source") != "local":
        raise ValueError("该插件市场不是单插件 VKS 本地市场。")
    package = (root / source["path"]).resolve(strict=True)
    if not package.is_relative_to(root):
        raise ValueError("VKS 插件路径必须位于其市场目录内。")
    plugin = json.loads((package / "plugin.json").read_text(encoding="utf-8"))
    if plugin.get("name") != "vks" or not isinstance(plugin.get("version"), str):
        raise ValueError("VKS 插件清单无效。")
    return plugin["version"]


def _codex_entry(installed):
    data = json.loads((installed / "mcp.json").read_text(encoding="utf-8"))
    entry = data["mcpServers"]["vks"]
    command = (installed / entry["command"]).resolve(strict=True)
    supported = (["mcp", "--library", "--host", "codex"], ["mcp", "--codex-library"])
    if not command.is_file() or not command.is_relative_to(installed) or entry["args"] not in supported:
        raise ValueError("已安装插件的成品库启动清单无效。")
    return {**entry, "command": str(command)}


def upgrade_codex_marketplace(root, codex):
    """Replace only the local VKS marketplace and recover its previous release on failure."""
    root = root.resolve(strict=True)
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    with upgrade_lock(codex_home / "config.toml"):
        return _upgrade_locked(root, codex)


def _upgrade_locked(root, codex):
    version = _package(root)

    def run(*args):
        try:
            response = subprocess.run(
                [codex, "plugin", *args], cwd=root, check=True, capture_output=True, timeout=TIMEOUT,
            )
            return json.loads(response.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            raise ValueError(f"Codex 本地插件操作失败（{' '.join(args[:2])}）。") from error

    def market_source():
        markets = run("marketplace", "list", "--json")["marketplaces"]
        item = next((row for row in markets if row["name"] == MARKET), None)
        if item is None:
            return None
        source = item.get("marketplaceSource", {})
        if source.get("sourceType") != "local":
            raise ValueError("已登记的 vks-local 市场来源不是本地目录。")
        return Path(source["source"]).resolve()

    def replace_market(expected, new):
        if market_source() != expected:
            raise ValueError("VKS 市场登记已被其他操作修改。")
        if expected == new:
            return
        if expected is not None:
            run("marketplace", "remove", MARKET, "--json")
        run("marketplace", "add", str(new), "--json")

    def install(wanted):
        result = run("add", "--json", PLUGIN_ID)
        if result.get("pluginId") != PLUGIN_ID or result.get("version") != wanted:
            raise ValueError("Codex 安装结果与目标插件版本不一致。")
        return Path(result["installedPath"]).resolve(strict=True)

    original = market_source()
    if original is None:
        raise ValueError("当前未登记 VKS 本地市场。首次安装请使用包内安装说明。")
    entries = run("list", "--marketplace", MARKET, "--json")["installed"]
    previous = next((item for item in entries if item.get("pluginId") == PLUGIN_ID), None)
    if previous is None or previous.get("enabled") is not True:
        raise ValueError("请选择已安装且启用的 VKS 本地插件进行升级。")
    if _package(original) != previous["version"]:
        raise ValueError("原市场已无法提供当前安装版本。请先恢复旧版本的市场目录。")
    if original != root and version == previous["version"]:
        raise ValueError("升级包应使用不同的版本号。")

    try:
        replace_market(original, root)
        installed = install(version)
        entry = _codex_entry(installed)
        # The official Codex child may filter inherited VKS env variables.
        # Use the package's explicit env or the regular Codex default profile.
        profile_root = Path(entry.get("env", {}).get("VKS_CONNECT_CONFIG_DIR") or default_directory())
        preference = connection_path(profile_root, "default").with_suffix(".library.json")
        verify_library_entry(entry, preference, cwd=installed, version=version)
    except BaseException as error:
        try:
            current = market_source()
            if current not in {None, root, original}:
                raise ValueError("升级期间 VKS 市场已被其他操作改写。")
            replace_market(current, original)
            install(previous["version"])
        except Exception as rollback:
            raise ValueError(f"VKS 插件升级失败，自动回退未完成。{rollback}") from error
        raise ValueError(f"VKS 插件升级未通过自检，已恢复 {previous['version']}。{error}") from error
    return {"plugin": PLUGIN_ID, "version": version, "previous_version": previous["version"], "verified": True}
