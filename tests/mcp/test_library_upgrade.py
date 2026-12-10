"""Rollback checks for VKS-owned local registrations."""

import json

import pytest
from vks_api import mcp_gateway  # noqa: F401  # Loads the source connector package.
from vks_connect.library_install import OWNER_FIELD, SERVER_NAME, update_config


def test_json_upgrade_restores_original_bytes_and_original_entry(tmp_path):
    path = tmp_path / "mcp.json"
    initial = {"command": "/old/vks-connect", "args": ["mcp"], "env": {OWNER_FIELD: "vks-connect:trae"}}
    original = {"mcpServers": {SERVER_NAME: initial, "other": {"command": "/other/agent"}}}
    raw = b"\xef\xbb\xbf" + json.dumps(original, indent=4).replace("\n", "\r\n").encode() + b"\r\n"
    path.write_bytes(raw)

    def fail(entry):
        assert entry["command"] == "/new/vks-connect"
        assert json.loads(path.read_text())["mcpServers"][SERVER_NAME] == entry
        raise ValueError("candidate stopped")

    with pytest.raises(ValueError, match="已恢复升级前"):
        update_config(path, "trae", {"command": "/new/vks-connect", "args": ["mcp"]}, verify=fail)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("edit_vks", [False, True])
def test_json_rollback_respects_concurrent_changes(tmp_path, edit_vks):
    path = tmp_path / "mcp.json"
    initial = {"command": "/old/vks-connect", "args": ["mcp"]}
    update_config(path, "qoder", initial)

    def fail(_entry):
        current = json.loads(path.read_text())
        current["mcpServers"]["other"] = {"command": "/concurrent/change"}
        if edit_vks:
            current["mcpServers"][SERVER_NAME]["command"] = "/concurrent/vks-connect"
        path.write_text(json.dumps(current))
        raise ValueError("candidate stopped")

    expected = "自动回退未完成" if edit_vks else "已恢复升级前"
    with pytest.raises(ValueError, match=expected):
        update_config(path, "qoder", {"command": "/new/vks-connect", "args": ["mcp"]}, verify=fail)
    modules = json.loads(path.read_text())["mcpServers"]
    assert modules["other"] == {"command": "/concurrent/change"}
    assert modules[SERVER_NAME]["command"] == ("/concurrent/vks-connect" if edit_vks else "/old/vks-connect")


def test_failed_first_json_install_removes_its_own_new_config(tmp_path):
    path = tmp_path / "mcp.json"

    def fail(_entry):
        raise ValueError("candidate stopped")

    with pytest.raises(ValueError, match="已恢复升级前"):
        update_config(path, "generic", {"command": "/unavailable", "args": ["mcp"]}, verify=fail)
    assert not path.exists()
