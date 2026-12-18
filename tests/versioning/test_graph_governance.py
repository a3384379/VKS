from uuid import uuid4

import pytest

from tests.versioning.test_graph_auto_evolution import auto, data, materials, pilot
from vks_api.business_graph_contracts import BusinessGraphInput
from vks_api.graph_governance import alter, replay, stamp
from vks_api.service import DomainError


def test_scene_delete_restore_is_local_and_versioned(auto):
    p, pid, aid, _, csrf, *_ = auto
    web, root = p["web"], p["prefix"] + "/example"
    rid = p["raw"]["release_id"]
    ctx = data(web.get(root + "/authoring", params={"release_id": rid}))
    form = dict(
        scene="normal", release_id=rid, base_graph_version=ctx["graph_version"], target="effect", kind="effects"
    )

    def post(action, **extra):
        return web.post(
            root + "/authoring/nodes",
            json={**form, "action": action, **extra},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )

    def scene(name="normal"):
        return data(web.get(root + "/scenarios/" + name, params={"analysis_set_id": aid}))

    before, shared = scene(), scene("private_scenario")
    version = data(post("list"))["version"]
    data(post("preview", version=version))
    assert scene() == before
    data(post("apply", version=version))
    assert post("apply", version=version).status_code == 409
    assert "effect" not in [x["key"] for x in scene()["effects"]]
    assert shared == scene("private_scenario")
    from tests.versioning.test_fixed_library_export import accepted, queue, job_output

    frozen = auto[-1]
    for field, present in (("release_id", True), ("commit_id", False)):
        job = accepted(
            queue(web, f"/api/v5/projects/{pid}/exports", {field: frozen[field]}, field, csrf, modules=["graphs"])
        )
        payload, _ = job_output(web, p["service"], pid, job)
        graph = next(g for g in payload["business_graphs"] if g["graph_key"] == "example")
        normal = next(x for x in graph["scenarios"] if x["key"] == "normal")
        assert any(x["key"] == "effect" for x in normal["effects"]) is present
    state = data(post("list"))
    data(post("restore", version=state["version"], rule_id=state["history"][0]["id"]))
    assert scene() == before
    assert post("preview", kind="steps", target="start", version=version).status_code == 409


def test_duplicate_rekey_and_condition_change(auto):
    g = BusinessGraphInput.model_validate(auto[0]["raw"])
    x = g.effects[0]
    copy = x.model_copy(update={"key": "extra", "evidence_keys": ["private"], "timing": "原文未明确时点"})
    g.effects.append(copy)
    rule = dict(id="id", kind="effects", src=["extra", stamp(copy)], dst=[x.key, stamp(x)])
    copy.key = "rebuilt"
    view, applied = replay(g, "normal", [rule])
    assert applied and len(view.effects) == len(g.effects) - 1
    assert "private" in view.effects[0].evidence_keys
    assert "private" not in x.evidence_keys
    copy.condition = "另一条件"
    assert not replay(g, "normal", [rule])[1]
    with pytest.raises(DomainError):
        alter(g, next(s for s in g.scenarios if s.key == "normal"), "effects", copy, x)


def test_distinct_or_ambiguous_conditions_never_inherit():
    from types import SimpleNamespace
    from vks_api.graph_evolution_projection import matching_effects, branch_text

    base = ("step", "bill", "create", "")
    row = dict(timing="落账后", before="候选", after="已生成")
    change = SimpleNamespace(**row)
    index = {(*base, "复核通过"): [row]}
    assert matching_effects(index, (*base, ""), change) == [row]
    assert not matching_effects(index, (*base, "未开启复核"), change)
    index[(*base, "未开启复核")] = [row]
    assert not matching_effects(index, (*base, ""), change)
    assert branch_text("→ 4. 对账") == "4. 对账"
    assert branch_text("→ 4.5元") == "→ 4.5元"


def test_no_cross_scene_model_votes(auto, monkeypatch):
    from vks_api import graph_duplicate_audit as audit
    from vks_api.business_graph_contracts import GraphScenarioResult

    p, pid, aid, *_ = auto
    scenes = [
        GraphScenarioResult.model_validate(
            data(p["web"].get(p["prefix"] + "/example/scenarios/" + key, params={"analysis_set_id": aid}))
        )
        for key in ("normal", "private_scenario")
    ]
    monkeypatch.setattr(audit, "materials", lambda db, pid, s, c: ({e.key: e.claim for e in s.evidence}, {}, set()))

    def model(*args, **kwargs):
        return audit.Audit(
            pairs=[
                audit.Pair(keep=0, remove=len(args[4]) - 1, confidence="high"),
                audit.Pair(keep=0, remove=999, confidence="high"),
            ]
        )

    monkeypatch.setattr(audit, "model", model)
    result = audit.audit(p["service"], p["owner"], pid, scenes, {})
    assert result["sent"] and not result["pairs"]
