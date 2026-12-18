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


@pytest.fixture
def linked_scene(auto):
    from tests.versioning.test_graph_auto_evolution import import_document, scene

    p = auto[0]
    job = import_document(auto, "# 退款与财务交接\n\n审批退款通过后将退款记录交接给财务对账。\n"
                          "审批退款通过后当日将退款记录状态由待审批更新为已批准。\n")
    p["service"].process_job(job)
    return scene(auto)


@pytest.mark.parametrize("auto", ["existing-effect"], indirect=True)
def test_relation_caption_preview_and_restore(auto, linked_scene, monkeypatch):
    from vks_api import graph_digest
    from tests.versioning.test_graph_auto_evolution import scene

    p, _, aid, _, csrf, *_ = auto
    web = p["web"]
    path = p["prefix"] + "/example"
    rid = data(web.get(path, params={"analysis_set_id": aid}))["source_release_id"]
    endpoint = path + "/authoring"
    headers = {"X-CSRF-Token": csrf}
    def version():
        return data(web.get(endpoint, params={"release_id": rid}))["graph_version"]

    monkeypatch.setattr(graph_digest, "gap_model_config", lambda *a: {"allow_source": False})
    requests = []
    def model(service, actor, pid, config, packet, *args, **kwargs):
        requests.append(packet)
        if "items" in packet:
            return graph_digest.Verdict(keep=[0])
        source, text = next((n, t) for n, t in packet["sources"] if "审批退款通过后" in t)
        quote = next(line for line in text.splitlines() if "审批退款通过后" in line)
        return graph_digest.Reply(nodes=[dict(node=0, facts=[dict(kind="操作", source=source, quote=quote, fact=quote)])])
    monkeypatch.setattr(graph_digest, "model", model)
    impact = linked_scene["impacts"][0]
    for kind, key in [("impact", impact["key"]), ("effect", "existing-refund-state")]:
        body = dict(release_id=rid, base_graph_version=version(), scene="normal",
                    kind=kind, key=key, instruction="精简说明")
        result = data(web.post(endpoint+"/caption-preview", headers=headers, json=body))
        assert result["facts"][0]["quote"] in requests[-1]["items"][0]["quote"]
        assert len(requests[-2]["nodes"]) == 1 and scene(auto) == linked_scene
        response = web.post(endpoint+"/caption-preview", headers=headers, json=dict(body, scene="private_scenario"))
        assert response.status_code == 409
    assert len(requests) == 4
    for kind in ("text", "restore"):
        change = dict(operation_id=str(uuid4()), scene="normal", kind=kind, impact=impact["key"])
        if kind == "text":
            change.update(label="交接财务", action="退款审批通过后交接财务。")
        data(web.put(endpoint, headers={**headers, "Idempotency-Key":change["operation_id"]},
                     json=dict(release_id=rid, base_graph_version=version(), patch=dict(maintenance=change))))
        changed = scene(auto)
        if kind == "text":
            assert changed["impacts"][0] == dict(impact, label=change["label"], display_note=change["action"])
            assert changed["effects"] == linked_scene["effects"]
        else:
            assert changed == linked_scene


@pytest.mark.parametrize("auto", ["existing-effect"], indirect=True)
def test_relation_toolbar_in_browser(auto, linked_scene, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright
    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    from vks_api import business_graph_authoring
    def suggest(authoring, actor, project, key, form):
        assert form.kind in ("impact", "effect") and form.scene == "normal"
        return {"facts": [{"fact": "核对交接依据。", "key": "test", "quote": "审批通过后核对交接依据。"}]}

    monkeypatch.setattr(business_graph_authoring, "preview_caption", suggest)
    p, pid, aid, *_ = auto
    with native_studio(p["web"].app, tmp_path, monkeypatch) as url, sync_playwright() as pw:
        with pw.chromium.launch(executable_path=chromium_path(pw)) as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(8000)
            page.goto(url + f"/#project={pid}&analysis={aid}&view=business-graph&graph=example&scenario=normal&panel=impact")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            bands = page.locator(".business-graph-canvas-bands")
            colors = [bands.locator(f'[data-kind="{kind}"]').evaluate("el => getComputedStyle(el).backgroundColor")
                      for kind in ("data", "impact")]
            assert colors[0] != colors[1]
            for kind, name in [("effect", "数据节点"), ("handoff", "下游影响")]:
                page.locator(f'.business-graph-canvas-node[data-kind="{kind}"]').first.click()
                expect(page.get_by_role("button", name="AI 微调", exact=True)).to_have_count(0)
                page.get_by_role("button", name="微调", exact=True).click()
                page.get_by_role("button", name="AI 微调", exact=True).click()
                dialog = page.get_by_role("dialog", name=name+"调整")
                expect(dialog.get_by_role("button", name="生成建议")).to_be_visible()
                expect(dialog.get_by_label(name+"名称")).to_be_visible()
                dialog.get_by_role("button", name="生成建议").click()
                dialog.get_by_text("查看原文依据").click()
                expect(dialog.locator("blockquote")).to_have_text("审批通过后核对交接依据。")
                expect(dialog.locator("textarea")).to_have_value("")
                dialog.get_by_role("button", name="填入说明").click()
                expect(dialog.locator("textarea")).to_have_value("核对交接依据。")
                dialog.get_by_role("button", name="保存文字").click()
                expect(dialog).not_to_be_visible()
                expect(page.locator(".business-graph-node-text").first).to_have_text("核对交接依据。")
                page.get_by_role("button", name="微调", exact=True).click()
                dialog.get_by_role("button", name="恢复自动生成内容").click()
                expect(dialog).not_to_be_visible()
                expect(page.get_by_text("核对交接依据。", exact=True)).to_have_count(0)
            page.get_by_role("button", name="微调", exact=True).click()
            dialog.get_by_text("删除或合并节点").click()
            dialog.get_by_role("button", name="查看影响").click()
            dialog.get_by_role("button", name="确认删除").click()
            handoffs = page.locator('.business-graph-canvas-node[data-kind="handoff"]')
            expect(dialog).not_to_be_visible()
            expect(handoffs).to_have_count(0)
            page.get_by_role("button", name="场景设置").click()
            page.locator("summary").filter(has_text="恢复节点").first.click()
            page.get_by_role("button", name="恢复节点", exact=True).click()
            expect(handoffs.first).to_be_visible()
