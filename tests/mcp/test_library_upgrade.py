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


@pytest.mark.parametrize("healthy", [True, False])
def test_codex_upgrade_restores_same_local_market_on_probe_failure(tmp_path, monkeypatch, healthy):
    import subprocess

    from vks_connect import library_upgrade

    previous, candidate = [tmp_path / name for name in ("older", "newer")]
    for package, version in [(previous, "5.2.1-rc.5"), (candidate, "5.2.1-rc.6")]:
        manifest = package / ".agents/plugins/marketplace.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({
            "name": "vks-local", "plugins": [{"name": "vks", "source": {"source": "local", "path": "."}}],
        }))
        (package / "plugin.json").write_text(json.dumps({"name": "vks", "version": version}))
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    state = {"source": previous, "version": "5.2.1-rc.5"}
    installations = []

    def run(args, **_options):
        command = args[2:]
        market = state["source"]
        if command[:2] == ["marketplace", "list"]:
            result = {"marketplaces": [] if market is None else [
                {"name": "vks-local", "marketplaceSource": {"sourceType": "local", "source": str(market)}},
            ]}
        elif command[:2] == ["marketplace", "remove"]:
            state["source"] = None
            result = {}
        elif command[:2] == ["marketplace", "add"]:
            state["source"] = type(candidate)(command[2])
            result = {}
        elif command[0] == "list":
            result = {"installed": [{"pluginId": "vks@vks-local", "version": state["version"], "enabled": True}]}
        else:
            assert command[0] == "add" and market is not None
            state["version"] = json.loads((market / "plugin.json").read_text())["version"]
            installations.append(market)
            result = {"pluginId": "vks@vks-local", "version": state["version"], "installedPath": str(market)}
        return subprocess.CompletedProcess(args, 0, json.dumps(result).encode())

    def verify(_entry, _profile, **kwargs):
        assert state["source"] == candidate and kwargs["version"] == "5.2.1-rc.6"
        if not healthy:
            raise ValueError("probe failed")

    monkeypatch.setattr(library_upgrade.subprocess, "run", run)
    monkeypatch.setattr(library_upgrade, "verify_library_entry", verify)
    monkeypatch.setattr(library_upgrade, "_codex_entry", lambda _: {"command": "vks-connect", "args": []})

    if healthy:
        assert library_upgrade.upgrade_codex_marketplace(candidate, "/codex")["verified"]
        assert state == {"source": candidate, "version": "5.2.1-rc.6"}
        assert installations == [candidate]
    else:
        with pytest.raises(ValueError, match="已恢复 5.2.1-rc.5"):
            library_upgrade.upgrade_codex_marketplace(candidate, "/codex")
        assert state == {"source": previous, "version": "5.2.1-rc.5"}
        assert installations == [candidate, previous]


def test_command_only_upgrade_preserves_registered_profile(tmp_path):
    path = tmp_path / "mcp.json"
    original_args = ["--config-dir", str(tmp_path/"custom"), "mcp", "--library", "--host", "trae",
                     "--library-profile", "different"]
    update_config(path, "trae", {"command": "/old/vks-connect", "args": original_args})

    def verify(entry):
        assert entry["command"] == "/new/vks-connect"
        assert entry["args"] == original_args

    assert update_config(
        path, "trae", {"command": "/new/vks-connect", "args": ["mcp", "--library", "--host", "trae"]},
        verify=verify, preserve_args=True,
    ) == "updated"
    assert json.loads(path.read_text())["mcpServers"][SERVER_NAME]["args"] == original_args
