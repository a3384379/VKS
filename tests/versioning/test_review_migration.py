"""Shared evidence may move to a new revision. Decisions never move between graphs."""

from types import SimpleNamespace as Row

import pytest
from vks_api import graph_gap_migration as migration
from vks_api import graph_review_sources as sources
from vks_api.service import DomainError


@pytest.mark.parametrize("fault", ["none", "hidden", "changed", "missing", "different_document"])
def test_indirect_selection_requires_own_authority_and_strict_equivalence(monkeypatch, fault):
    revisions = {
        "old": Row(entity_id="other" if fault == "different_document" else "doc", project_id="p"),
        "release": Row(created_at="1"),
    }
    session = Row(get=lambda kind, key: revisions[key])
    tree = Row(items=lambda *a: [("secondary", "ptr")], record=lambda ref: {"graph_key": "secondary"})
    original = Row(document_revision_id="old", key="local")
    graph = Row(graph_key="secondary", evidence=[original])
    target = Row(choices={"doc": "new"})
    checked = []

    def authorize(*args):
        checked.append(args[-1])
        if fault == "hidden":
            raise DomainError("VKS_FORBIDDEN", "hidden", 403)
        return graph, Row(), "preview"

    evolution = Row(
        _versioned_base=authorize,
        _target=lambda *a: target,
        _version=lambda *a: 1,
        _tracked=lambda *a: ([], []),
        _reanchor=lambda *a: (graph, []),
        authoring=Row(_validate_links=lambda *a, **kw: None),
    )
    alignment = Row(original=original, current=None if fault == "missing" else Row(key="local"), hidden=False)
    monkeypatch.setattr(migration, "GraphEvolution", lambda graphs: evolution)
    monkeypatch.setattr(migration, "graph_revision", lambda *a: Row(graph=graph))
    monkeypatch.setattr(migration, "inspect_citations", lambda *a: {"local": alignment})
    monkeypatch.setattr(sources, "write_equivalence", lambda *a: lambda old, new: fault != "changed")
    reference = Row(
        graph_key="primary",
        gap_key="primary-only",
        document_id="doc",
        document_revision_id="new",
        source_release_id="release",
    )
    plans, blocked = migration.migration_plans(
        Row(service=None, graphs=None), session, "actor", "p", (tree, "root"), target.choices, [reference]
    )
    assert not blocked
    assert checked == ([] if fault == "different_document" else ["secondary"])
    assert len(plans) == int(fault == "none")
    if plans:
        assert plans[0].graph.graph_key == "secondary" and not plans[0].gaps


@pytest.mark.parametrize("fault", ["member", "identity", "judgment"])
def test_partial_regression_stops_entire_write(monkeypatch, fault):
    from vks_api import business_graph_generation as generation
    from vks_api import graph_gap_context as context
    from vks_api import graph_review_recovery as recovery

    refs = [Row(key=k, claim=k, document_revision_id="doc", section_revision_id=k) for k in ("a", "b")]
    before = Row(graph_key="graph", evidence=refs)
    prior = {
        "gap_proof_sets": {"same": ["a", "b"]},
        "gap_ids": {"same": "stable"},
        "gap_judgments": {"same": {"answerability": "answerable", "inputs": ["a", "b"]}},
    }
    updates = {
        "member": {"gap_proof_sets": {"same": ["a"]}},
        "identity": {"gap_ids": {"same": "other"}},
        "judgment": {"gap_judgments": {"same": {"answerability": "unknown"}}},
    }
    monkeypatch.setattr(generation, "review_contexts", lambda graph: {"same": ("fact", ["a", "b"])})
    monkeypatch.setattr(context, "inheritance_view", lambda old, new: new)
    monkeypatch.setattr(recovery, "resolve_review_refs", lambda *a: {r.key: r for r in refs})
    with pytest.raises(DomainError) as exc:
        recovery.guard_regressions(None, None, None, "p", {}, before, before, prior, prior | updates[fault], (), set())
    assert exc.value.details["reason"] == "verification_regression"
