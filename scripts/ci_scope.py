"""Select CI jobs from the complete PR merge diff, defaulting to full verification."""

import json
import os
import subprocess
from pathlib import Path

from scripts.pytest_ci_shards import CORE_SHARDS, INTERACTIVE_SHARDS

GRAPH = (*CORE_SHARDS, "graph", "ui")
FULL = (*GRAPH, *INTERACTIVE_SHARDS)


def graph_path(path):
    if path.startswith("docs/vks-self-guide/manual/"):
        return path.endswith(".md")
    return path.endswith(".py") and path.startswith((
        "services/api/vks_api/graph_gap_", "services/api/vks_api/graph_review_",
        "services/api/vks_api/business_graph_gap_ai.", "services/api/vks_api/graph_auto_evolution.",
        "services/api/vks_api/business_graph_generation.", "tests/versioning/test_gap_",
        "tests/versioning/test_review_", "tests/versioning/test_graph_auto_evolution.",
        "tests/interactive/test_business_graph",
    ))


def scope(paths):
    if not paths:
        return "full"
    code = [p for p in paths if not (
        p in {"README.md", "AGENTS.md"} or p.startswith("docs/upgrades/") and p.endswith(".md")
    )]
    if not code:
        return "docs"
    if all(graph_path(p) for p in code):
        return "graph"
    if all(p.startswith(("apps/studio/src/", "apps/web/src/")) for p in code):
        return "frontend"
    return "full"


def changed_paths():
    # A PR checkout points at GitHub's test merge. Compare against its actual
    # first parent, including both sides of moves and avoiding API file caps.
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return []
    try:
        # A detached head without both merge parents has no reliable base.
        subprocess.check_output(["git", "rev-parse", "--verify", "HEAD^2"])
        result = subprocess.check_output([
            "git", "diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD",
        ])
    except subprocess.CalledProcessError:
        return []
    return [os.fsdecode(p) for p in result.split(b"\0") if p]


if __name__ == "__main__":
    selected = scope(changed_paths())
    shards = GRAPH if selected == "graph" else FULL
    print(f"Verification scope: {selected}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        print(f"scope={selected}", file=out)
        print(f"shards={json.dumps(shards)}", file=out)
