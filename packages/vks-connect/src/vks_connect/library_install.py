"""Apply an explicitly requested local JSON MCP registration."""

import json

from .config import save_private_json

SERVER_NAME = "vks-library"
OWNER_FIELD = "VKS_LIBRARY_MANAGED_ENTRY"


def update_config(path, host, entry=None, *, remove=False):
    with_config = {"mcpServers": {}}
    try:
        with path.open(encoding="utf-8-sig") as stream:
            original = stream.read(256 * 1024 + 1)
    except FileNotFoundError:
        original = None
    if original is not None:
        if len(original) > 256 * 1024:
            raise ValueError("MCP 配置超出可处理的大小。")
        with_config = json.loads(original)
    if not isinstance(with_config, dict) or not isinstance(with_config.get("mcpServers", {}), dict):
        raise TypeError("MCP 配置必须是包含 mcpServers 对象的 JSON。")
    servers = with_config.setdefault("mcpServers", {})
    previous = servers.get(SERVER_NAME)
    marker = "vks-connect:" + host
    if SERVER_NAME in servers:
        env = previous.get("env") if isinstance(previous, dict) else None
        if not isinstance(env, dict) or env.get(OWNER_FIELD) != marker:
            raise ValueError("已有同名 MCP 配置。请在宿主中确认其来源，再选择另一个名称或手动替换。")
    elif remove:
        return "absent"

    if remove:
        del servers[SERVER_NAME]
        status = "removed"
    else:
        managed = {**entry, "env": {**(previous or {}).get("env", {}), OWNER_FIELD: marker}}
        existing = {**(previous or {}), **managed}
        if previous == existing:
            return "unchanged"
        servers[SERVER_NAME] = existing
        status = "updated" if previous else "added"

    try:
        current = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        current = None
    if current != original:
        raise ValueError("MCP 配置刚刚发生变化，请重新运行。")
    save_private_json(path, with_config)
    return status
