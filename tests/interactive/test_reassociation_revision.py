"""Rebind a draft only when all of its original inputs remain equivalent."""

import pytest
from vks_api.interactive_ai import InteractiveAssistant, ReassociationInput
from vks_api.materials import CitationReattachment
from vks_api.models import Artifact, Revision

from tests.interactive import test_materials

materials = test_materials.materials


@pytest.mark.parametrize("changed", [False, True])
def test_reuse_requires_complete_equivalence_and_current_authorization(materials, monkeypatch, changed):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package, doc = test_materials.install(service, owner, manager, pid, aid)
    test_materials.bind(service, owner, pid, aid, package, model=True)
    assistant = InteractiveAssistant(service)
    old = assistant.links.bindings(owner, pid, aid)[0]
    first = old["sections"][0]["revision_id"]
    statement = "新增收费项需要填写名称。" if not changed else "新增收费项必须填写编码。"
    update = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        f"# 收费项\n\n{statement}\n\n## 删除\n\n请先确认没有在途订单。", doc["package_id"],
    )
    with monkeypatch.context() as patch:
        patch.setattr(CitationReattachment, "apply", lambda *args, **kwargs: False)
        test_materials.activate(service, owner, manager, pid, aid, [update])
    form = ReassociationInput(analysis_set_id=aid, package_id=package["artifact_id"],
                              target=old["target"], context={"scope": "control"})
    with assistant.links.reader.reading.db() as s:
        point = s.get(Revision, old["point_revision_id"])
        artifact = s.get(Artifact, point.artifact_id)
        selection = assistant.links.reader.scope(s, owner, pid, aid, None)[2]
        current = selection[s.get(Revision, first).entity_id]
        assert current != first
        rows = assistant.prepare(owner, pid, form, session=s, for_model=False)[1]
        authorized = {r["revision_id"]: r for r in rows}
        def mapping(allowed):
            return assistant._equivalent_inputs(s, owner, pid, form, artifact, {first}, selection, allowed)

        assert mapping({}) == {}
        assert mapping(authorized) == ({} if changed else {first: current})
        [entry] = assistant._revision_context(s, owner, pid, [first], selection, authorized)
        assert entry["revision_id"] == current and entry["changed"] == changed
        assert not assistant._revision_context(s, owner, pid, [first], selection, {})


def test_renumbered_source_is_a_candidate_only_and_cannot_cross_permissions(materials, monkeypatch):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package, doc = test_materials.install(service, owner, manager, pid, aid)
    test_materials.bind(service, owner, pid, aid, package, model=True)
    assistant = InteractiveAssistant(service)
    old = assistant.links.bindings(owner, pid, aid)[0]
    first = old["sections"][0]["revision_id"]
    update = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        "# 1. 收费项\n\n新增收费项需要填写名称。\n\n## 删除\n\n请先确认没有在途订单。", doc["package_id"],
    )
    test_materials.activate(service, owner, manager, pid, aid, [update])
    form = ReassociationInput(analysis_set_id=aid, package_id=package["artifact_id"],
                              target=old["target"], context={"scope": "control"})
    with assistant.links.reader.reading.db() as s:
        selection = assistant.links.reader.scope(s, owner, pid, aid, None)[2]
        rows = assistant.prepare(owner, pid, form, session=s, for_model=False)[1]
        authorized = {r["revision_id"]: r for r in rows}
        [candidate] = assistant._revision_context(s, owner, pid, [first], selection, authorized)
        assert candidate["changed"] and candidate["name"] == "1. 收费项"
        point = s.get(Revision, old["point_revision_id"])
        artifact = s.get(Artifact, point.artifact_id)
        assert not assistant._equivalent_inputs(s, owner, pid, form, artifact, {first}, selection, authorized)
        assert not assistant._revision_context(s, owner, pid, [first], selection, {})
        monkeypatch.setattr("vks_api.reading.permits_project_model", lambda *args, **kwargs: False)
        assert not assistant._revision_context(s, owner, pid, [first], selection, authorized)
