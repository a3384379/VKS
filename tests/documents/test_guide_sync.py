"""Managed manual synchronization must preserve generated evidence."""

from hashlib import sha256
from pathlib import Path
from runpy import run_path

import pytest


def test_guide_only_retains_unchanged_saved_observations(monkeypatch):
    folder = Path(__file__).resolve().parents[2] / "docs/vks-self-guide"
    monkeypatch.syspath_prepend(str(folder))
    retain = run_path(str(folder / "sync.py"))["retained_observations"]
    content = "# 原型界面核对记录\\n"
    name = f"原型界面核对记录-{sha256(content.encode()).hexdigest()[:16]}.md"
    row = ({"id": "doc", "revision_id": "v2"}, {"markdown": content})
    prior = {name: "v2", "other.md": "v2"}
    assert retain({name: row}, prior, {}) == {name: ("doc", "v2")}
    for docs in ({"other.md": row}, {name: (row[0], {"markdown": "modified"})}):
        with pytest.raises(RuntimeError):
            retain(docs, prior, {})
    with pytest.raises(RuntimeError):
        retain({name: row}, {name: "v1"}, {})
