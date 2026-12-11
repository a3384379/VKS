"""Freeze the offline library MCP additions from the runtime's tool schemas."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "packages/vks-connect/src")]

from vks_connect.library_graph_contracts import DESCRIPTIONS, INPUTS, OUTPUTS

CATALOG = ROOT / "packages/contracts/vks-library-mcp.json"


def render():
    return json.dumps({
        "version": 1,
        "tools": [{
            "name": name, "description": DESCRIPTIONS[name],
            "inputSchema": INPUTS[name], "outputSchema": OUTPUTS[name],
        } for name in INPUTS],
    }, ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    CATALOG.write_text(render(), encoding="utf-8")
