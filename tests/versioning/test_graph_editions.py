from uuid import uuid4

import pytest
from vks_api.graph_editions import activate, display, folder, project, read, stage
from vks_api.business_graph_contracts import GraphScenarioResult
from vks_api.service import DomainError

from tests.versioning.test_graph_auto_evolution import auto, pilot, materials, data


def test_edition_keeps_manual_and_checks_basis(auto):
    p, pid, aid, *_ = auto
    z = GraphScenarioResult.model_validate(data(p["web"].get(
        p["prefix"]+"/example/scenarios/normal", params={"analysis_set_id": aid})))
    service = p["service"]
    path = folder(service, pid, "example", z.key)
    step = z.steps[0]
    items = {s.key: [] for s in z.steps}
    items[step.key] = [{"kind": "操作", "fact": "核对原单。"}]
    version = stage(path, z, items, {})["version"]
    assert not read(path/"active.json")
    changed = z.model_copy(deep=True)
    changed.steps[0].action = "人工说明"
    with pytest.raises(DomainError):
        activate(path, changed, version)
    activate(path, z, version)
    assert display(step, items[step.key], manual=True).action == step.action
    from types import SimpleNamespace
    def render(s):
        return project(service, pid, SimpleNamespace(graph_key="example"), z, [s], {e.key:e for e in z.evidence})[0]
    assert render(step).action == "核对原单。"
    assert render(changed.steps[0]).action == "人工说明"
    activate(path, z, version, rollback=True)
    assert render(step) == step


def test_effect_caption_is_scoped_and_reversible(auto):
    p, pid, aid, _, csrf, *_ = auto
    web, rid = p["web"], p["raw"]["release_id"]
    path = p["prefix"]+"/example"
    def scene(key):
        return data(web.get(path+"/scenarios/"+key, params={"analysis_set_id":aid}))["effects"]
    original = scene("normal")
    other = scene("private_scenario")
    for kind in ("text", "restore"):
        raw = data(web.get(path+"/authoring", params={"release_id":rid}))
        change = dict(operation_id=str(uuid4()), scene="normal", kind=kind, effect="effect")
        if kind == "text":
            change.update(label="原交易金额", action="核对原单金额")
        data(web.put(path+"/authoring", headers={"X-CSRF-Token":csrf, "Idempotency-Key":change["operation_id"]},
                     json=dict(release_id=rid, base_graph_version=raw["graph_version"], patch=dict(maintenance=change))))
        assert scene("private_scenario") == other
        if kind == "text":
            assert scene("normal")[0] == dict(original[0], display_label="原交易金额", display_note="核对原单金额")
        else:
            assert scene("normal") == original


def test_reject_invented_amount_or_wrong_source():
    from types import SimpleNamespace
    from vks_api.graph_digest import Reply, check
    quote = "现金退款金额为100元。"
    reply = Reply(nodes=[dict(node=0, facts=[
        dict(kind="操作", source=0, quote=quote, fact="现金退款金额为200元。"),
        dict(kind="操作", source=1, quote=quote, fact=quote)])])
    texts = {"a":quote}
    result, issues = check(reply, {"nodes":[{"sources":[0]}], "sources":[[0,quote]]},
                           [SimpleNamespace(key="start", evidence_keys=["a"])], texts, texts)
    assert len(issues) == 2 and not result["start"]


def test_refresh_only_changed_steps_preserves_active_on_failure(auto, monkeypatch):
    from vks_api import graph_editions as editions
    from vks_api.business_graphs import BusinessGraphService

    p, pid, aid, *_ = auto
    graphs = BusinessGraphService(p["service"])
    actor = p["owner"]
    scene = graphs.scenario(actor, pid, None, "example", "normal", aid=aid)
    path = folder(p["service"], pid, "example", "normal")
    items = {s.key: [] for s in scene.steps}
    original = stage(path, scene, items, {})
    activate(path, scene, original["version"])
    calls = []
    monkeypatch.setattr(editions, "gap_model_config", lambda *args: {})
    monkeypatch.setattr(editions, "materials", lambda *args: None)

    def generate(service, actor, pid, scene, steps, *args):
        calls.append([s.key for s in steps])
        return {s.key: [] for s in steps}

    monkeypatch.setattr(editions, "compose", generate)
    editions.refresh(graphs, actor, pid, aid, "example")
    assert calls == []
    scene.steps[0].action = "已变更"
    fetch = graphs.scenario
    monkeypatch.setattr(graphs, "scenario", lambda *args, **kw: scene if args[4] == "normal" else fetch(*args, **kw))
    with pytest.raises(DomainError, match="新依据不足"):
        editions.refresh(graphs, actor, pid, aid, "example")
    assert calls == [[scene.steps[0].key]]
    assert read(path/"active.json") == original
