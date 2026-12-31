"""Target-specific proofs must not reload shared immutable text or share permissions."""

import pytest
from vks_api import corpus_cache
from vks_api.ai_gateway import ModelPolicy, PolicyInput
from vks_api.interactive_ai import InteractiveAssistant, ReassociationInput
from vks_api.material_site import site_html
from vks_api.models import Analysis, Artifact, Revision, uid
from vks_api.prototype_evidence import inspect_targets, marker, store_proofs
from vks_api.service import Actor

from tests.interactive import test_materials

materials = test_materials.materials


@pytest.fixture
def targets(materials):
    _, service, actor, manager, projects = materials
    pid, aid = projects[0]
    project = service, actor, manager, pid, aid
    labels = ("借阅", "归还", "续借")
    buttons = "".join(f'<button id="b{i}">{label}</button>' for i, label in enumerate(labels))
    raw = site_html("home.html", [("home.html", buttons.encode())])
    package = test_materials.stage(*project, "prototype", raw)
    doc = test_materials.stage(*project, "documents", "# 手册\n\n按证登记。\n\n## 规则\n\n上限 2 本。")
    test_materials.activate(*project, [package, doc])
    forms = [ReassociationInput(
        analysis_set_id=aid, package_id=package["artifact_id"],
        target={"selector": f"#b{i}", "label": label, "frame_path": [], "route": "/home.html"},
    ) for i, label in enumerate(labels)]
    with service.db() as s:
        s.add(ModelPolicy(id=uid(), project_id=pid, settings=PolicyInput(
            enabled=True, allow_external=True, model_id="synthetic", endpoint="https://api.openai.com/v1",
        ).model_dump()))
        analysis = s.get(Analysis, aid)
        art = s.get(Artifact, package["artifact_id"])
        items = [f.model_dump() for f in forms]
        facts = inspect_targets(service.read_artifact(art, session=s), items)
        assert len(facts) == len(forms)
        store_proofs(manager, s, analysis, art, {marker(item): item for item in items}, facts)
        analysis.selection_version += 1
    return service, actor, pid, forms


def test_different_proofs_reuse_only_selected_immutable_revisions(targets, monkeypatch):
    service, actor, pid, forms = targets
    engine = InteractiveAssistant(service)
    fresh = [InteractiveAssistant(service).prepare(actor, pid, form) for form in forms]
    assert len({state[2] for state in fresh}) == len(forms)
    loaded = []
    snapshot = corpus_cache.revision_fact

    def track(row):
        loaded.append(row.id)
        return snapshot(row)

    monkeypatch.setattr(corpus_cache, "revision_fact", track)
    for i in (0, 1, 2, 0, 2):
        previous = {rid for rows in getattr(engine, "corpora", {}).values() for rid in rows}
        loaded.clear()
        assert engine.prepare(actor, pid, forms[i]) == fresh[i]
        docs = [r for r in fresh[i][1] if r["name"] not in {"手册", "规则"}]
        assert len(docs) == 1 and marker(forms[i].model_dump()) in docs[0]["name"]
        assert len(engine.corpora) <= 2
        current = next(reversed(engine.corpora.values()))
        assert set(loaded) == current.keys() - previous
        if previous:
            assert len(loaded) <= 1


def test_switching_proof_rechecks_visibility_and_model_permission(targets):
    service, actor, pid, forms = targets
    engine = InteractiveAssistant(service)
    rows = engine.prepare(actor, pid, forms[0])[1]
    shared = {r["revision_id"] for r in rows if r["name"] in {"手册", "规则"}}
    assert len(shared) == 2
    with service.db() as s:
        chapter = s.get(Revision, next(iter(shared)))
        artifact = s.get(Artifact, chapter.artifact_id)
        artifact.metadata_json = {**artifact.metadata_json, "requires_source_read": True, "allow_external": False}
    limited = Actor(actor.id, frozenset({"knowledge:read", "knowledge:edit"}), True)
    for form, reader, for_model in ((forms[1], limited, False), (forms[2], actor, True), (forms[0], actor, False)):
        actual = engine.prepare(reader, pid, form, for_model=for_model)
        assert actual == InteractiveAssistant(service).prepare(reader, pid, form, for_model=for_model)
        expected = shared if reader is actor and not for_model else set()
        assert shared.intersection(r["revision_id"] for r in actual[1]) == expected
