"""Click through graph generation and adoption with a simulated model provider."""

import json
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api import ai_gateway, chatgpt_plan
from vks_api.ai_gateway import ModelPolicy, PolicyInput
from vks_api.models import uid
from vks_api.prototype_previews import PrototypePreviews

from packages.private_files import write_private_file
from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


@pytest.mark.parametrize("codex", [False, True], ids=["api-key", "codex"])
def test_generate_then_publish_from_empty_menu_graph(materials, tmp_path, monkeypatch, codex):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    prototype = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<title>巡检项目</title><h1>巡检项目</h1>"
    )
    guide = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        "# 巡检项目\n\n新增巡检项目需要先填写巡检项目名称并选择巡检类别。\n",
        name="巡检项目指南",
    )
    test_materials.activate(service, owner, manager, pid, aid, [prototype, guide])
    saved = manager.checkpoint(owner, pid, aid, "图谱参考资料", uid())
    pages = PrototypePreviews(service).studio_pages(
        owner, pid, aid, None, prototype["package_id"], None, "/", [], 0, 1
    )
    [menu] = pages["items"]
    registry = {
        "schema_version": 1, "project_id": pid, "menus": [{
            "graph_key": "fee-items", "source_release_id": saved["id"],
            "menu": {
                "kind": "menu", "label": "巡检项目",
                "package_key": prototype["package_id"], "page_ref": menu["page_ref"],
            },
        }],
    }
    directory = service.data_dir / "business-graphs" / "projects"
    directory.mkdir(parents=True, mode=0o700)
    write_private_file(directory / f"{pid}.json", json.dumps(registry).encode())
    if codex:
        monkeypatch.setenv("VKS_CHATGPT_LOCAL", "1")
        monkeypatch.setattr(chatgpt_plan, "sys", SimpleNamespace(platform="darwin"))
        service.personal_mode = True
        settings = {
            "studio-owner": {"owner": chatgpt_plan.selection_key(service, owner, "")},
            chatgpt_plan.selection_key(service, owner, pid): {
                "provider": "chatgpt-plan", "profile_id": "fixture-profile", "model": "codex-example",
            },
        }
        plan = SimpleNamespace(setting=lambda key: settings.get(key, {}), status=lambda: {
            "connected": True, "profile_id": "fixture-profile",
        })
        monkeypatch.setattr(chatgpt_plan, "runtime", lambda _path: plan)
    else:
        with service.db() as db:
            db.add(ModelPolicy(
                id=uid(), project_id=pid,
                settings=PolicyInput(enabled=True, allow_external=True, model_id="example").model_dump(),
            ))

    calls = []

    def model(config, body):
        assert config.get("_chatgpt_plan") == ("fixture-profile" if codex else None)
        assert body["model"] == ("codex-example" if codex else "example")
        request = json.loads(body["input"][1]["content"])
        assert request["menu_label"] == "巡检项目"
        source = next(row for row in request["sources"] if "选择巡检类别" in row["excerpt"])
        calls.append(source["key"])
        evidence = [source["key"]]
        answer = {
            "status": "ready", "reason": "", "default_scenario_key": "create-item",
            "evidence": [{
                "key": source["key"], "claim": "填写项目名称并选择巡检类别",
                "quote": "填写巡检项目名称并选择巡检类别",
            }],
            "modules": [{"key": "module-menu", "label": "巡检项目", "kind": "menu"}],
            "scenarios": [{
                "key": "create-item", "label": "新增巡检项目", "applicability": "录入巡检项目定义",
                "start_step": "enter-item", "terminal_steps": ["enter-item"],
                "main_path": ["enter-item"], "step_keys": ["enter-item"],
                "transition_keys": [], "evidence_keys": evidence,
            }],
            "steps": [{
                "key": "enter-item", "module_key": "module-menu", "label": "填写名称及类别",
                "action": "录入巡检项目名称并选择巡检类别", "evidence_keys": evidence,
            }],
            "transitions": [], "data_objects": [], "effects": [],
            "gaps": [{
                "target_key": "enter-item", "question": "巡检项目怎样生效？",
                "missing_evidence": "该资料只说明录入字段，待补生效规则。", "evidence_keys": evidence,
            }],
        }
        return {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}]}],
            "usage": {"input_tokens": 180, "output_tokens": 170},
        }

    monkeypatch.setattr(ai_gateway, "request_model", model)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        service.studio_base_url = url
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        page = browser.new_page(viewport={"width": 1320, "height": 860})
        try:
            page.goto(url + "/#" + urlencode({
                "project": pid, "analysis": aid, "view": "prototype",
                "package": prototype["package_id"], "page_ref": menu["page_ref"],
            }))
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            entry = page.get_by_role("button", name="关联图谱", exact=True)
            expect(entry).to_be_visible()
            entry.click()
            graph = page.get_by_role("region", name="关联图谱", exact=True)
            expect(graph.get_by_role("status").filter(has_text="该模块暂无可查看的图谱资料")).to_be_visible()
            graph.get_by_role("button", name="AI 生成图谱", exact=True).click()
            dialog = page.get_by_role("dialog", name="AI 图谱生成")
            expect(dialog).to_be_visible()
            with page.expect_response(lambda response: (
                response.request.method == "POST" and "/business-graphs/fee-items/generation" in response.url
            )) as generation:
                dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            assert generation.value.ok, generation.value.text()
            expect(dialog.get_by_text("填写名称及类别", exact=False)).to_be_visible()
            expect(dialog.get_by_text("巡检项目怎样生效？", exact=False)).to_be_visible()
            assert f"release={saved['id']}" in dialog.get_by_role("link", name="巡检项目", exact=False).get_attribute("href")
            assert len(calls) == 1
            empty = page.request.get(
                url + f"/api/v3/projects/{pid}/business-graphs/fee-items",
                params={"analysis_set_id": aid},
            )
            assert empty.ok and empty.json()["data"]["scenarios"] == []
            dialog.get_by_role("button", name="保存图谱", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(graph.get_by_role("button", name="新增巡检项目", exact=True)).to_be_visible()
            expect(graph.get_by_role("heading", name="填写名称及类别", exact=True)).to_be_visible()
            gaps = page.get_by_role("region", name="资料缺口", exact=True)
            gap_action = graph.get_by_role("button", name="资料缺口 · 1", exact=True)
            expect(gap_action).to_be_visible()
            expect(gaps).not_to_be_visible()
            gap_action.hover()
            expect(gaps).to_contain_text("巡检项目怎样生效？")
            gap_action.press("Escape")
            expect(gaps).not_to_be_visible()
            expect(gap_action).to_be_focused()
            graph.get_by_role("button", name="返回巡检项目", exact=True).click()
            expect(entry).to_be_visible()
            assert f"analysis={aid}" in page.url
            newer = manager.checkpoint(owner, pid, aid, "更新图谱参考资料", uid())
            page.get_by_role("button", name="关联图谱目录", exact=True).click()
            directory = page.get_by_role("region", name="关联图谱目录", exact=True)
            row = directory.get_by_role("button", name="查看巡检项目图谱", exact=True)
            expect(graph.get_by_role("heading", name="填写名称及类别", exact=True)).to_be_visible()
            assert len(calls) == 1
            graph.get_by_role("button", name="AI 生成图谱", exact=True).click()
            expect(dialog).to_contain_text(f"生成依据 {newer['release_no']} · 当前查看 {saved['release_no']}")
            dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            expect(dialog.get_by_role("button", name="保存图谱", exact=True)).to_be_enabled()
            dialog.get_by_role("button", name="保存图谱", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(graph.get_by_text(newer["release_no"], exact=True)).to_be_visible()
            graph.get_by_role("button", name="返回图谱目录", exact=True).click()
            assert f"analysis={aid}" in page.url and "view=business-graphs" in page.url
            row.click()
            page.reload()
            expect(graph.get_by_text(newer["release_no"], exact=True)).to_be_visible()
            expect(graph.get_by_role("heading", name="填写名称及类别", exact=True)).to_be_visible()
            assert len(calls) == 2
        finally:
            browser.close()
