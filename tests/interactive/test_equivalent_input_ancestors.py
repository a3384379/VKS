"""A reused leaf must keep the same authorized scope, including uncited ancestors."""

from types import SimpleNamespace

import pytest
from vks_api.interactive_ai import InteractiveAssistant, ReassociationInput
from vks_api.models import Revision

from tests.interactive import test_materials

materials = test_materials.materials


@pytest.mark.parametrize(("before", "after", "equivalent"), [
    ("按证办理。", "按证办理。", True),
    ("按证办理。", "仅限教师。", False),
    ("[办理说明](rules.md)", "[办理说明](rules.md)", False),
])
def test_equivalent_leaf_requires_the_selected_authorized_ancestor_chain(materials, before, after, equivalent, monkeypatch):
    _, service, actor, manager, projects = materials
    pid, aid = projects[0]
    project = service, actor, manager, pid, aid
    prototype = test_materials.stage(*project, "prototype", '<title>借阅</title><button id="go">办理</button>')

    def manual(rule, edition):
        return f"# 手册\n\n{rule}\n\n## 借阅\n\n核对证件。\n\n### 办理\n\n请登记。\n\n## 附录\n\n{edition}"

    doc = test_materials.stage(*project, "documents", manual(before, "初版"))
    test_materials.activate(*project, [prototype, doc])
    engine = InteractiveAssistant(service)
    form = ReassociationInput(analysis_set_id=aid, package_id=prototype["artifact_id"],
                              target={"route": "/", "selector": "#go", "label": "办理", "frame_path": []})
    artifact = SimpleNamespace(metadata_json={"original_artifact_id": form.package_id})
    old = {r["name"]: r["revision_id"] for r in engine.prepare(actor, pid, form, for_model=False)[1]}
    update = test_materials.stage(*project, "documents", manual(after, "再版"), doc["package_id"])
    test_materials.activate(*project, [update])
    with service.db() as s:
        selection = engine.links.reader.scope(s, actor, pid, aid, None)[2]
        rows = engine.prepare(actor, pid, form, session=s, for_model=False)[1]
        authorized = {r["revision_id"]: r for r in rows if r["name"] != "附录"}
        current = {r["name"]: r["revision_id"] for r in authorized.values()}
        assert old["办理"] != current["办理"]

        def mapping(allowed, selected):
            return engine._equivalent_inputs(s, actor, pid, form, artifact, {old["办理"]}, selected, allowed)

        assert mapping(authorized, selection) == ({old["办理"]: current["办理"]} if equivalent else {})
        if equivalent:
            for name in ("手册", "借阅"):
                rid = current[name]
                assert not mapping({k: v for k, v in authorized.items() if k != rid}, selection)
                assert not mapping({**authorized, rid: {**authorized[rid], "document_revision_id": "other"}}, selection)
                entity = s.get(Revision, rid).entity_id
                assert not mapping(authorized, {**selection, entity: old[name]})
                visible = service._visible_revision
                for denied in (old[name], rid):
                    with monkeypatch.context() as patch:
                        def restricted(session, user, project_id, revision, denied=denied, visible=visible):
                            return revision.id != denied and visible(session, user, project_id, revision)

                        patch.setattr(service, "_visible_revision", restricted)
                        assert not mapping(authorized, selection)
