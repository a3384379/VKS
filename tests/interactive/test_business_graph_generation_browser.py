"""Click through graph generation and adoption with a simulated model provider."""

import json
import re
from threading import Event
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
from tests.interactive.test_native_documents_browser import native_studio, studio_primary_action
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


@pytest.mark.parametrize("channel", ["api-key", "codex", "background"])
def test_generate_then_publish_from_empty_menu_graph(materials, tmp_path, monkeypatch, channel):
    codex = channel == "codex"
    background = channel == "background"
    monkeypatch.setenv("VKS_GRAPH_PREVIEW_JOBS", "1" if background else "0")
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    prototype = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<title>收费项目</title><h1>收费项目</h1>"
    )
    guide = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        "# 收费项目\n\n新增收费项目需要先填写收费项目名称并选择计费类别。\n",
        name="收费项目指南",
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
                "kind": "menu", "label": "收费项目",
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
    release_first_request = Event()

    def model(config, body):
        assert config.get("_chatgpt_plan") == ("fixture-profile" if codex else None)
        assert body["model"] == ("codex-example" if codex else "example")
        request = json.loads(body["input"][1]["content"])
        assert request["menu_label"] == "收费项目"
        passage = next(
            fragment for row in request["sources"] for fragment in row["passages"]
            if "选择计费类别" in fragment["text"]
        )
        if not calls:
            assert release_first_request.wait(timeout=30), "Studio never released the first model response"
        calls.append(passage["key"])
        evidence = [passage["key"]]
        links = {"condition": "资料齐备", "outcome": "继续办理", "evidence_keys": evidence}
        answer = {
            "status": "ready",
            "modules": [{"key": "module-menu", "label": "收费项目", "kind": "menu"}],
            "scenarios": [{
                "key": "create-item", "label": "新增收费项目", "applicability": "录入收费项目定义",
                "start_step": "enter-item",
                "path": [{**links, "key": "to-complete", "kind": "next", "to_step": "complete-item"}],
                "branches": [
                    {**links, "key": "to-wait", "kind": "conditional", "from_step": "enter-item",
                     "to_step": "wait-item", "condition": "资料待补"},
                    {**links, "key": "retry-entry", "kind": "retry", "from_step": "wait-item",
                     "to_step": "enter-item", "condition": "补齐后重新确认"},
                ],
            }, {
                "key": "review-item", "label": "回查收费项目", "applicability": "回看项目录入结果",
                "start_step": "complete-item", "path": [], "branches": [],
            }],
            "steps": [{
                "key": "enter-item", "module_key": "module-menu", "label": "填写名称及类别",
                "action": "录入收费项目名称并选择计费类别", "evidence_keys": evidence,
            }, {
                "key": "complete-item", "module_key": "module-menu", "label": "确认收费项目",
                "action": "回看录入内容", "evidence_keys": evidence,
            }, {
                "key": "wait-item", "module_key": "module-menu", "label": "等待补齐资料",
                "action": "补齐后办理", "evidence_keys": evidence,
            }],
            "data_objects": [], "effects": [],
            "gaps": [{
                "target_key": "enter-item", "question": "收费项目怎样生效？",
                "missing_evidence": "该资料只说明录入字段，待补生效规则。", "evidence_keys": evidence,
            }],
        }
        if "仅输出生成方向要求新增的业务场景" in body["input"][0]["content"]:
            assert request["instruction"] == "核验新增结果"
            answer["scenarios"] = [{
                **answer["scenarios"][1], "key": "create-item", "label": "核验新增结果",
            }]
            answer["steps"] = [answer["steps"][1]]
            answer["gaps"] = []
            # React Flow mounts its minimap only for more than six nodes.
            for i in range(6):
                key = f"check-{i}"
                answer["steps"].append({**answer["steps"][0], "key": key, "label": f"检查第{i+1}项"})
                answer["scenarios"][0]["path"].append({**links, "key": f"to-{key}", "kind": "next", "to_step": key})
        return {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}]}],
            "usage": {"input_tokens": 180, "output_tokens": 170},
        }

    monkeypatch.setattr(ai_gateway, "request_model", model)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        service.studio_base_url = url
        if background:
            monkeypatch.setenv("VKS_TASK_MODE", "local")
            service.start_worker()
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        page = browser.new_page(viewport={"width": 1320, "height": 860})
        try:
            page.goto(url + "/?graph_diagnostic=1#" + urlencode({
                "project": pid, "analysis": aid, "view": "prototype",
                "package": prototype["package_id"], "page_ref": menu["page_ref"],
            }))
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            entry = page.locator(".business-graph-entry")
            expect(entry).to_be_visible(timeout=30000)
            entry.click()
            page.get_by_role("dialog", name="关联图谱预览").get_by_role("button", name="进入图谱").click()
            graph = page.get_by_role("region", name="图谱", exact=True)
            expect(graph.get_by_role("status").filter(has_text="该模块暂无可查看的图谱资料")).to_be_visible()
            graph.get_by_role("button", name="AI 生成图谱", exact=True).click()
            dialog = page.get_by_role("dialog", name="AI 图谱生成")
            expect(dialog).to_be_visible()
            generate = dialog.get_by_role("button", name="生成图谱预览", exact=True)
            generate.click()
            if background:
                pending = dialog.get_by_role("status").filter(has_text="可收起后从项目任务找回")
                expect(pending).to_be_visible()
                job_id = pending.locator("code").inner_text()
                expect(pending).to_contain_text("模型生成中")
                page.reload()
                trigger = page.get_by_role("button", name=re.compile("项目任务"))
                expect(trigger).to_contain_text("1")
                trigger.click()
                tasks = page.get_by_role("dialog", name="项目任务")
                tasks.get_by_role("button", name="任务详情", exact=True).click()
                task_detail = page.locator(".studio-task-detail[open]")
                expect(task_detail.get_by_text("任务编号", exact=True)).to_be_visible()
                task_detail.get_by_text("任务编号", exact=True).click()
                expect(task_detail.get_by_text(job_id, exact=True)).to_be_visible()
                task_detail.get_by_role("button", name="关闭详情", exact=True).click()
                release_first_request.set()
                tasks.get_by_role("button", name="全部任务", exact=True).click()
                tasks.get_by_role("button", name="查看预览", exact=True).click(timeout=15000)
                expect(dialog).to_be_visible()
                dialog.get_by_role("button", name="归档预览", exact=True).click()
                expect(dialog).to_be_hidden()
                records = url + "/#" + urlencode({
                    "project": pid, "analysis": aid, "view": "links", "reference_tab": "graph-gaps", "graph_tab": "records",
                })
                page.goto(records.replace("graph_tab=records", "graph_tab=progress"))
                progress = page.get_by_role("region", name="构建进度", exact=True)
                expect(progress.get_by_text("当前范围没有任务记录。")).to_be_visible()
                expect(progress.get_by_text("预览就绪", exact=True)).to_have_count(0)
                page.goto(records)
                history = page.get_by_role("region", name="构建记录", exact=True)
                expect(history.get_by_text("预览已归档", exact=True)).to_be_visible()
                history.get_by_role("button", name="查看归档预览", exact=True).click()
                expect(dialog.get_by_text("此预览已归档", exact=True)).to_be_visible()
                expect(dialog.get_by_role("button", name="保存图谱", exact=True)).to_have_count(0)
                dialog.get_by_role("button", name="恢复待处理", exact=True).click()
                expect(dialog.get_by_role("button", name="归档预览", exact=True)).to_be_visible()
                print("graph job and preview", job_id, "graph", "fee-items", "source release", saved["id"])
            else:
                pending = dialog.get_by_role("status").filter(has_text="完整结果生成后一次性显示")
                expect(pending).to_be_visible()
                expect(pending).to_contain_text(re.compile(r"已等待 [1-9][0-9]* 秒"))
                expect(dialog.get_by_text("预计剩余", exact=False)).to_have_count(0)
                expect(dialog.get_by_text("等待首项结果", exact=False)).to_have_count(0)
                expect(generate).to_be_disabled()
                release_first_request.set()
                expect(pending).to_have_count(0, timeout=15000)
            canvas = dialog.get_by_role("region", name="业务流程节点画布", exact=True)
            inspector = dialog.get_by_role("region", name="预览选中项", exact=True)
            expect(canvas).to_be_visible()
            expect(inspector.get_by_role("heading", name="填写名称及类别", exact=True)).to_be_visible()
            expect(canvas.locator(".react-flow__edge")).to_have_count(3)
            expect(canvas.locator(".business-graph-canvas-edge-label[data-kind=branch]")).to_be_visible()
            canvas.locator(".business-graph-canvas-edge-label[data-kind=feedback]").click()
            expect(inspector.get_by_text("补齐后重新确认", exact=True)).to_be_visible()
            canvas.get_by_role("button", name="确认收费项目，收费项目", exact=True).click()
            expect(inspector.get_by_text("回看录入内容", exact=True)).to_be_visible()
            expect(dialog.get_by_text("流转条件", exact=True)).to_be_hidden()
            scenarios = dialog.get_by_role("group", name="预览业务场景", exact=True)
            scenarios.get_by_role("button", name="回查收费项目", exact=True).click()
            expect(canvas.locator(".react-flow__node")).to_have_count(1)
            scenarios.get_by_role("button", name="新增收费项目", exact=True).click()
            expect(canvas.locator(".react-flow__edge")).to_have_count(3)
            page.set_viewport_size({"width": 390, "height": 844})
            expect(canvas).to_be_visible()
            assert dialog.bounding_box()["width"] <= 390
            page.set_viewport_size({"width": 1320, "height": 860})
            expect(dialog.get_by_text("收费项目怎样生效？", exact=False)).to_be_visible()
            assert f"release={saved['id']}" in inspector.get_by_role("link", name="收费项目", exact=True).get_attribute("href")
            assert len(calls) == 1
            empty = page.request.get(
                url + f"/api/v3/projects/{pid}/business-graphs/fee-items",
                params={"analysis_set_id": aid},
            )
            assert empty.ok and empty.json()["data"]["scenarios"] == []
            dialog.get_by_role("button", name="保存图谱", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(graph.get_by_role("button", name="新增收费项目", exact=True)).to_be_visible()
            expect(graph.get_by_role("heading", name="填写名称及类别", exact=True)).to_be_visible()
            gaps = page.get_by_role("region", name="资料缺口", exact=True)
            gap_action = graph.get_by_role("button", name="资料缺口 · 1", exact=True)
            expect(gap_action).to_be_visible()
            expect(gaps).not_to_be_visible()
            gap_action.hover()
            expect(gaps).to_contain_text("收费项目怎样生效？")
            gap_action.press("Escape")
            expect(gaps).not_to_be_visible()
            expect(gap_action).to_be_focused()
            if background:
                graph.get_by_role("button", name="返回构建记录", exact=True).click()
                expect(history.get_by_text("已保存", exact=True)).to_be_visible()
                page.goto(url + "/?graph_diagnostic=1#" + urlencode({
                    "project": pid, "analysis": aid, "view": "prototype",
                    "package": prototype["package_id"], "page_ref": menu["page_ref"],
                }))
            else:
                graph.get_by_role("button", name="返回收费项目", exact=True).click()
            expect(entry).to_be_visible(timeout=30000)
            assert f"analysis={aid}" in page.url
            newer = manager.checkpoint(owner, pid, aid, "更新图谱参考资料", uid())
            studio_primary_action(page, "图谱").click()
            expect(graph.get_by_role("heading", name="填写名称及类别", exact=True)).to_be_visible()
            assert len(calls) == 1
            graph.get_by_role("button", name="AI 生成图谱", exact=True).click()
            modes = dialog.get_by_role("group", name="图谱生成方式", exact=True)
            expect(modes.get_by_role("button", name="新增场景", exact=True)).to_have_attribute("aria-pressed", "true")
            expect(dialog).to_contain_text(f"生成依据 {saved['release_no']}")
            expect(dialog.get_by_role("button", name="生成图谱预览", exact=True)).to_be_disabled()
            dialog.get_by_role("textbox", name="要新增的业务场景").fill("核验新增结果")
            dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            expect(dialog.get_by_text("保留原有 2 个场景 · 新增 1 个场景", exact=False)).to_be_visible()
            expect(dialog.get_by_role("region", name="业务流程节点画布", exact=True)).to_be_visible()
            expect(dialog.get_by_role("button", name="核验新增结果 · 新增", exact=True)).to_have_attribute("aria-pressed", "true")
            mini = dialog.locator(".react-flow__minimap")
            expect(mini).to_be_visible()
            for width, height in [(1320, 740), (1024, 600)]:
                page.set_viewport_size({"width": width, "height": height})
                assert dialog.evaluate("""dialog => {
                    const map = dialog.querySelector('.react-flow__minimap')
                    const save = dialog.querySelector('footer button.primary')
                    const center = el => el.getBoundingClientRect().top + el.offsetHeight / 2
                    dialog.scrollTop += center(map) - center(save)
                    const a = map.getBoundingClientRect(), b = save.getBoundingClientRect()
                    const x = (Math.max(a.left, b.left) + Math.min(a.right, b.right)) / 2
                    return Math.abs(center(map) - center(save)) < 2 && x >= a.left && x <= a.right
                        && save.contains(document.elementFromPoint(x, center(save)))
                }""")
                dialog.locator("footer button.primary").click(trial=True)
            page.set_viewport_size({"width": 1320, "height": 860})
            modes.get_by_role("button", name="替换整张图谱", exact=True).click()
            expect(dialog.get_by_role("button", name="保存新增场景", exact=True)).to_have_count(0)
            expect(dialog).to_contain_text(f"生成依据 {newer['release_no']} · 当前查看 {saved['release_no']}")
            modes.get_by_role("button", name="新增场景", exact=True).click()
            dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            dialog.get_by_role("button", name="保存新增场景", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(graph.get_by_role("button", name="核验新增结果", exact=True)).to_have_attribute("aria-pressed", "true")
            expect(graph.get_by_role("button", name="新增收费项目", exact=True)).to_be_visible()
            expect(graph.get_by_role("button", name="回查收费项目", exact=True)).to_be_visible()
            page.reload()
            expect(graph.get_by_role("button", name="核验新增结果", exact=True)).to_have_attribute("aria-pressed", "true")
            graph.get_by_role("button", name="AI 生成图谱", exact=True).click()
            dialog.get_by_role("button", name="替换整张图谱", exact=True).click()
            expect(dialog).to_contain_text(f"生成依据 {saved['release_no']}")
            dialog.get_by_role("button", name="生成图谱预览", exact=True).click()
            replace = dialog.get_by_role("button", name="替换图谱", exact=True)
            expect(replace).to_be_visible(timeout=30000)
            expect(replace).to_be_disabled()
            dialog.get_by_role("checkbox", name="确认替换此版本的已有图谱").check()
            expect(replace).to_be_enabled()
            replace.click()
            expect(dialog).to_have_count(0)
            expect(graph.get_by_text(saved["release_no"], exact=True)).to_be_visible()
            expect(graph.get_by_role("button", name="核验新增结果", exact=True)).to_have_count(0)
            expect(graph.get_by_role("heading", name="填写名称及类别", exact=True)).to_be_visible()
            assert len(calls) == 4
            if background:
                page.goto(url + "/#" + urlencode({
                    "project": pid, "release": saved["id"], "view": "business-graph",
                    "graph": "fee-items", "graph_revision": job_id,
                }))
                expect(graph.get_by_text("固定图谱修订（只读）", exact=True)).to_be_visible(timeout=30000)
                expect(graph.get_by_role("heading", name="填写名称及类别", exact=True)).to_be_visible()
                expect(graph.get_by_role("button", name="AI 生成图谱", exact=True)).to_have_count(0)
        finally:
            release_first_request.set()
            browser.close()
            if background:
                service.stop_worker()
