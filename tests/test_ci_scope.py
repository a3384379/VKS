"""Keep full coverage available while the pull request path stays small."""
from pathlib import Path

import yaml

from scripts.pytest_ci_shards import CORE_SHARDS, INTERACTIVE_SHARDS, TESTS, shard_for_path


def workflow(name):
    path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / f"{name}.yaml"
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_manual_matrix_covers_all_partitions():
    jobs = workflow("check")["jobs"]
    shards = jobs["verify"]["strategy"]["matrix"]["pytest-shard"]
    assert len(set(shards)) == len(shards)
    assert set(shards) == {*CORE_SHARDS, *INTERACTIVE_SHARDS, "graph", "ui"}
    assert {shard_for_path(p) for p in TESTS.rglob("test_*.py")} == set(shards)
    for job, name in (("windows", "collector"), ("connector", "vks-connector")):
        assert jobs[job]["uses"] == f"./.github/workflows/{name}.yaml"
        assert "workflow_call" in workflow(name)["on"]


def test_pr_and_package_triggers_are_separate():
    assert set(workflow("pr")["on"]) == {"pull_request"}
    assert set(workflow("check")["on"]) == {"workflow_dispatch"}
    for name in ("collector", "vks-connector"):
        triggers = workflow(name)["on"]
        assert "pull_request" not in triggers
        assert triggers["push"]["branches"] == ["main"]
        assert triggers["push"]["paths"]
