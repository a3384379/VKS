"""Apply and verify a local JSON MCP registration with a scoped rollback."""

import json
import os
import stat
from contextlib import contextmanager

from .config import encode_private_json, save_private_bytes

SERVER_NAME = "vks-library"
OWNER_FIELD = "VKS_LIBRARY_MANAGED_ENTRY"
CONFIG_LIMIT = 256 * 1024


@contextmanager
def upgrade_lock(path):
    """Serialize upgrades from VKS itself; external edits are checked separately."""
    lock_path = path.with_name(f".{path.name}.vks-upgrade.lock")
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("VKS 升级锁文件无效。")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError("已有 VKS 配置操作正在执行，请稍后重试。") from error
        yield
    finally:
        os.close(fd)


def _read_config(path):
    try:
        with path.open("rb") as stream:
            raw = stream.read(CONFIG_LIMIT + 1)
    except FileNotFoundError:
        return {"mcpServers": {}}, None
    if len(raw) > CONFIG_LIMIT:
        raise ValueError("MCP 配置超出可处理的大小。")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise TypeError("MCP 配置必须是包含 mcpServers 对象的 JSON。")
    return data, raw


def _replace_config(path, expected, content):
    if _read_config(path)[1] != expected:
        raise ValueError("MCP 配置刚刚发生变化，请重新运行。")
    if content is None:
        path.unlink(missing_ok=True)
    else:
        save_private_bytes(path, content)


def _rollback_config(path, original, staged, restored_entry, failed_entry):
    current, raw = _read_config(path)
    if raw == staged:
        _replace_config(path, raw, original)
        return
    servers = current.get("mcpServers", {})
    if servers.get(SERVER_NAME) != failed_entry:
        raise ValueError("VKS 条目在自检期间已被其他操作修改。")
    if restored_entry is None:
        del servers[SERVER_NAME]
    else:
        servers[SERVER_NAME] = restored_entry
    _replace_config(path, raw, encode_private_json(current))


def update_config(path, host, entry=None, *, remove=False, verify=None, preserve_args=False):
    with upgrade_lock(path):
        return _update_config(path, host, entry, remove, verify, preserve_args)


def _update_config(path, host, entry, remove, verify, preserve_args):
    with_config, original = _read_config(path)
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
        _replace_config(path, original, encode_private_json(with_config))
        return "removed"

    if preserve_args and previous and "args" in previous:
        entry = {**entry, "args": previous["args"]}
    managed = {**entry, "env": {**(previous or {}).get("env", {}), OWNER_FIELD: marker}}
    existing = {**(previous or {}), **managed}
    if previous == existing:
        if verify is not None:
            verify(existing)
        return "unchanged"

    servers[SERVER_NAME] = existing
    staged = encode_private_json(with_config)
    _replace_config(path, original, staged)
    if verify is not None:
        try:
            verify(existing)
            current, _ = _read_config(path)
            if current.get("mcpServers", {}).get(SERVER_NAME) != existing:
                raise ValueError("自检期间 VKS 条目已发生变化。")
        except BaseException as error:
            try:
                _rollback_config(path, original, staged, previous, existing)
            except (OSError, ValueError, TypeError) as rollback:
                raise ValueError(f"VKS 配置自检失败，自动回退未完成。{rollback}") from error
            raise ValueError(f"VKS 配置自检失败，已恢复升级前的配置。{error}") from error
    return "updated" if previous else "added"
