import subprocess
from pathlib import Path

import pytest

from scripts.ci_scope import FULL, GRAPH, changed_paths, scope
from scripts.pytest_ci_shards import TESTS, shard_for_path


@pytest.mark.parametrize(
    "path,expected",
    [
        ("README.md", "docs"),
        ("docs/upgrades/v5.2/GAP_REASSESSMENT.md", "docs"),
        ("docs/vks-self-guide/manual/使用说明.md", "graph"),
        ("services/api/vks_api/graph_gap_review.py", "graph"),
        ("tests/versioning/test_review_focus.py", "graph"),
        ("apps/studio/src/main.tsx", "frontend"),
        ("apps/web/src/theme.css", "frontend"),
        ("apps/web/package.json", "full"),
        ("services/api/vks_api/service.py", "full"),
        ("packages/vks-connect/new.py", "full"),
        (".github/workflows/check.yaml", "full"),
        ("uv.lock", "full"),
        ("unknown", "full"),
    ],
)
def test_selection(path, expected):
    assert scope(["README.md", path]) == expected
    assert scope([path, "scripts/pytest_ci_shards.py"]) == "full"


def test_merge_diff_and_fallback(monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    assert scope(changed_paths()) == "full"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")

    def diff(args):
        if args[1] == "rev-parse":
            return b"parent"
        assert "--no-renames" in args and "-z" in args
        return b"README.md\0old\nfile.py\0"

    monkeypatch.setattr(subprocess, "check_output", diff)
    assert changed_paths() == ["README.md", "old\nfile.py"]
    assert scope(changed_paths()) == "full"

    def fail(args):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(subprocess, "check_output", fail)
    assert scope(changed_paths()) == "full"


def test_shard_coverage():
    assert len(set(FULL)) == len(FULL)
    assert {shard_for_path(p) for p in TESTS.rglob("test_*.py")} == set(FULL)
    for name in ("interactive/test_business_graph_browser.py", "ui/test_readonly_business_graph.py",
                 "versioning/test_review_focus.py", "versioning/test_graph_auto_evolution.py"):
        assert shard_for_path(TESTS / Path(name)) in GRAPH
