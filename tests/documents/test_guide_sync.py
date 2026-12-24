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


def test_evidence_review_rejects_unrelated_draft_changes_and_keeps_receipt(tmp_path, monkeypatch):
    folder = Path(__file__).resolve().parents[2] / "docs/vks-self-guide"
    monkeypatch.syspath_prepend(str(folder))
    module = run_path(str(folder / "sync.py"))
    review = module["review_evidence"]
    journal = tmp_path / "pending.json"
    binding = {"id": "entry", "target": {"selector": "body"}}
    docs = {"guide.md": ({"id": "doc", "revision_id": "before"}, {"markdown": "# Original"})}
    calls = []

    def call(method, path, body=None, **options):
        calls.append(path)
        if method == "POST":
            assert options["version"] == 1 and body["binding_ids"] == ["entry"]
            return {"selection_version": 2, "added": 1, "documents": {"receipt.md": "reviewed"}}
        return {"selection_version": 2 if len(calls) > 1 else 1, "documents": []}

    args = (docs, journal, "prior")
    assert review(call, "/interactive", "draft", [binding], 0, *args) == (docs, [binding])
    assert not calls
    with pytest.raises(RuntimeError, match="复核期间"):
        review(call, "/interactive", "draft", [binding], 1, *args)
    assert module["read_json"](journal) == {
        "analysis": "draft", "prior": "prior", "documents": {"receipt.md": "reviewed"},
    }
