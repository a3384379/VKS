"""A large returned model catalog stays compact without losing exact selections."""

import json

from playwright.sync_api import expect, sync_playwright

from tests.interactive import test_materials
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def test_model_choices_expand_page_search_and_preserve_current(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    pid, aid = projects[0]
    ids = ["gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-luna", "gpt-6-astra", "gpt-6-sol"]
    ids += [f"gpt-5-{index:02d}" for index in range(35)]
    ids += ["gpt-image-2", "text-embedding-3-small", "chatgpt-4o-latest", "gpt-4o-2024-11-20"]
    models = [{"id": model, "name": model, "description": ""} for model in ids]
    settings = {
        "endpoint": "https://api.openai.com/v1",
        "protocol": "responses",
        "model_id": "gpt-5-34",
        "max_output_tokens": 2500,
        "enabled": True,
        "allow_external": True,
    }
    catalog = {
        "providers": [{"id": "openai", "name": "OpenAI", "description": "", **settings, "models": models}],
        "connections": [
            {
                "id": "fixture",
                "name": "OpenAI",
                "provider": "openai",
                "settings": settings,
                "configured": True,
                "active": True,
            }
        ],
        "policy": {"row_version": 1, **settings},
        "legacy_configured": False,
    }
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            page.route(
                "**/model-connections",
                lambda route: route.fulfill(content_type="application/json", body=json.dumps({"data": catalog})),
            )
            page.route(
                "**/model-connections/models",
                lambda route: route.fulfill(
                    content_type="application/json", body=json.dumps({"data": {"models": models}})
                ),
            )
            login(page, url, pid, aid)
            page.get_by_role("button", name="AI 设置", exact=True).click()
            select = page.get_by_label("回答模型", exact=True)
            options = select.locator("optgroup option")
            expect(options).to_have_count(5)
            expect(select).to_have_value("gpt-5-34")
            expect(options).to_have_text(["gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-astra", "gpt-6-luna", "gpt-6-sol"])
            page.get_by_role("button", name="查看全部候选（40）", exact=True).click()
            expect(options).to_have_count(20)
            expect(select).to_have_value("gpt-5-34")
            page.get_by_role("button", name="下一页", exact=True).click()
            expect(options).to_have_count(20)
            expect(page.get_by_role("button", name="下一页", exact=True)).to_be_disabled()
            expect(select).to_have_value("gpt-5-34")
            page.get_by_label("搜索模型", exact=True).fill("4o")
            expect(options).to_have_count(0)
            page.get_by_label("搜索模型", exact=True).fill("gpt-5-12")
            expect(options).to_have_text(["gpt-5-12"])
            select.select_option("gpt-5-12")
            page.get_by_role("button", name="收起其他模型", exact=True).click()
            expect(options).to_have_count(5)
            expect(select).to_have_value("gpt-5-12")
            expect(page.get_by_role("button", name="保存配置", exact=True)).to_be_enabled()
            page.get_by_label("API Key", exact=True).fill("synthetic-unsaved-key")
            page.get_by_label("回答长度", exact=True).select_option("8000")
            page.get_by_label("回答显示方式", exact=True).select_option("fast")
            page.get_by_role("tab", name="知识检索", exact=True).click()
            expect(page.get_by_role("region", name="RAG 向量知识库")).to_be_visible()
            expect(page.locator(".rag-parameters")).not_to_have_attribute("open", "")
            page.locator(".rag-parameters > summary").click()
            page.get_by_label("嵌入模型", exact=True).select_option("text-embedding-3-large")
            page.get_by_label("向量维度", exact=True).select_option("3072")
            page.get_by_role("tab", name="API Key 配置", exact=True).click()
            expect(select).to_have_value("gpt-5-12")
            expect(page.get_by_label("API Key", exact=True)).to_have_value("synthetic-unsaved-key")
            expect(page.get_by_label("回答长度", exact=True)).to_have_value("8000")
            expect(page.get_by_label("回答显示方式", exact=True)).to_have_value("fast")
            page.locator(".ai-budget > summary").click()
            expect(page.get_by_label("问答输入上限", exact=True)).to_have_value("12000")
            select.select_option("gpt-6-luna")
            expect(page.get_by_label("关联文档输入上限", exact=True)).to_have_value("128000")
            expect(page.get_by_label("关联文档输出上限", exact=True)).to_have_value("16000")
            page.get_by_label("关联文档输入上限", exact=True).fill("256000")
            page.get_by_label("关联文档输出上限", exact=True).fill("32000")
            page.get_by_role("tab", name="知识检索", exact=True).click()
            page.get_by_role("tab", name="API Key 配置", exact=True).click()
            expect(page.get_by_label("关联文档输入上限", exact=True)).to_have_value("256000")
            expect(page.get_by_label("关联文档输出上限", exact=True)).to_have_value("32000")
            expect(page.get_by_label("回答长度", exact=True)).to_have_value("8000")
            for width in (1440, 390):
                page.set_viewport_size({"width": width, "height": 1000})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                panel = page.get_by_role("tabpanel", name="API Key 配置", exact=True)
                assert panel.bounding_box()["width"] <= 1160
                page.get_by_role("tab", name="知识检索", exact=True).click()
                expect(page.get_by_label("嵌入模型", exact=True)).to_have_value("text-embedding-3-large")
                expect(page.get_by_label("向量维度", exact=True)).to_have_value("3072")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                panel = page.get_by_role("tabpanel", name="知识检索", exact=True)
                assert panel.bounding_box()["width"] <= 1160
                page.get_by_role("tab", name="API Key 配置", exact=True).click()

        finally:
            browser.close()


def test_source_switch_does_not_change_configuration_tab_or_save_drafts(materials, tmp_path, monkeypatch):
    web, _, _, _, projects = materials
    pid, aid = projects[0]
    api_model = {"id": "gpt-6-luna", "name": "Luna", "description": ""}
    settings = {
        "endpoint": "https://api.openai.com/v1",
        "protocol": "responses",
        "model_id": api_model["id"],
        "max_output_tokens": 2500,
        "enabled": True,
        "allow_external": True,
    }
    catalog = {
        "providers": [{"id": "openai", "name": "OpenAI", "description": "", **settings, "models": [api_model]}],
        "connections": [{
            "id": "fixture", "name": "OpenAI", "provider": "openai", "settings": settings,
            "configured": True, "active": True,
        }],
        "policy": {"row_version": 1, **settings},
        "legacy_configured": False,
    }
    profile = {"available": True, "can_connect": False, "selected": False, "enabled": False,
               "connected": True, "model": "", "account": "synthetic@example.test"}
    actions = []
    api_saves = []

    def connection_request(route):
        if route.request.method == "POST":
            data = route.request.post_data_json
            api_saves.append(data)
            settings["max_output_tokens"] = data["max_output_tokens"]
            catalog["policy"]["max_output_tokens"] = data["max_output_tokens"]
            catalog["policy"]["row_version"] += 1
        route.fulfill(json={"data": catalog})

    def plan_request(route):
        data = route.request.post_data_json
        action = data["action"]
        actions.append(action)
        assert action != "enable"
        if action == "save":
            assert data["model"] in {"synthetic-codex", "synthetic-codex-next"}
            assert data["allow_external"] is True
            profile.update(model=data["model"], enabled=profile["selected"])
        elif action == "disable":
            profile.update(selected=False, enabled=False)
        elif action == "resume":
            assert profile["connected"] and profile["model"]
            profile.update(selected=True, enabled=True)
        models = (
            [
                {"id": "synthetic-codex", "name": "Synthetic Codex"},
                {"id": "synthetic-codex-next", "name": "Next Synthetic Codex"},
            ]
            if action == "models" and actions.count("models") > 1 else []
        )
        route.fulfill(json={"data": {
            **profile, "models": models, "can_resume": bool(profile["connected"] and profile["model"]),
        }})

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 900, "height": 900})
            page.route("**/model-connections", connection_request)
            page.route("**/model-connections/models", lambda route: route.fulfill(json={"data": {"models": [api_model]}}))
            page.route("**/chatgpt-plan", plan_request)
            login(page, url, pid, aid)
            page.get_by_role("button", name="AI 设置", exact=True).click()
            title_bar = page.locator(".ai-title-row")
            sources = title_bar.get_by_role("group", name="项目模型来源")
            codex = sources.get_by_role("button", name="Codex 授权", exact=True)
            api_key = sources.get_by_role("button", name="API Key", exact=True)
            api_tab = page.get_by_role("tab", name="API Key 配置", exact=True)
            codex_tab = page.get_by_role("tab", name="Codex 授权配置", exact=True)
            rag_tab = page.get_by_role("tab", name="知识检索", exact=True)
            answer_length = page.get_by_label("回答长度", exact=True)
            codex_model = page.get_by_label("模型", exact=True)
            expect(page.get_by_text("当前使用 API Key", exact=True)).to_be_visible()
            expect(api_key).to_have_attribute("aria-pressed", "true")
            expect(codex).to_have_attribute("aria-pressed", "false")
            answer_length.select_option("8000")

            codex.click()
            expect(title_bar.get_by_text("Codex 授权配置", exact=False)).to_be_visible()
            expect(api_tab).to_have_attribute("aria-selected", "true")
            expect(codex).to_have_attribute("aria-pressed", "false")
            expect(answer_length).to_have_value("8000")
            assert actions.count("models") == actions.count("resume") == 0

            codex_tab.click()
            expect(page.get_by_role("button", name="退出 ChatGPT", exact=True)).to_have_count(0)
            save_codex = page.get_by_role("button", name="保存授权配置", exact=True)
            expect(save_codex).to_be_disabled()
            expect(codex_model).to_be_visible()
            expect(page.get_by_text("此账号没有返回可用模型。", exact=True)).to_be_visible()
            assert actions.count("models") == 1
            page.get_by_role("button", name="读取可用模型", exact=True).click()
            expect(codex_model).to_have_value("synthetic-codex")
            expect(save_codex).to_be_disabled()
            consent = page.get_by_role("checkbox", name="允许将项目中有权读取且与请求相关的片段发送给 OpenAI")
            for width in (1440, 390):
                page.set_viewport_size({"width": width, "height": 900})
                checkbox = consent.bounding_box()
                text = consent.locator("xpath=following-sibling::span").bounding_box()
                assert (checkbox["width"], checkbox["height"]) == (16, 16)
                assert text["x"] > checkbox["x"] + checkbox["width"]
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                expect(sources).to_be_visible()
            consent.check()
            save_codex.click()
            expect(save_codex).to_be_enabled()
            expect(api_key).to_have_attribute("aria-pressed", "true")
            expect(codex_tab).to_have_attribute("aria-selected", "true")
            assert actions.count("save") == 1 and actions.count("resume") == 0

            api_tab.click()
            expect(answer_length).to_have_value("8000")
            codex.click()
            expect(page.get_by_text("当前使用 Codex 授权", exact=True)).to_be_visible()
            expect(codex).to_have_attribute("aria-pressed", "true")
            expect(api_tab).to_have_attribute("aria-selected", "true")
            expect(answer_length).to_have_value("8000")
            assert not api_saves

            page.get_by_role("button", name="保存配置", exact=True).click()
            expect(page.get_by_role("button", name="保存配置", exact=True)).to_be_enabled()
            expect(codex).to_have_attribute("aria-pressed", "true")
            assert len(api_saves) == 1 and api_saves[0]["max_output_tokens"] == 8000

            codex_tab.click()
            codex_model.select_option("synthetic-codex-next")
            api_key.click()
            expect(page.get_by_text("当前使用 API Key", exact=True)).to_be_visible()
            expect(codex_tab).to_have_attribute("aria-selected", "true")
            expect(codex_model).to_have_value("synthetic-codex-next")
            assert actions.count("save") == 1 and actions.count("disable") == 1

            rag_tab.click()
            codex.click()
            expect(codex).to_have_attribute("aria-pressed", "true")
            expect(rag_tab).to_have_attribute("aria-selected", "true")
            codex_tab.click()
            expect(codex_model).to_have_value("synthetic-codex-next")

            profile.update(connected=False, enabled=False)
            page.reload()
            expect(page.get_by_text("当前选择 Codex 授权 · 连接未就绪", exact=True)).to_be_visible()
            expect(codex).to_have_attribute("aria-pressed", "true")
            codex_tab.click()
            expect(page.get_by_text("请在运行 Studio 的 Mac 上", exact=False)).to_be_visible()
            expect(page.get_by_role("button", name="使用 ChatGPT 登录", exact=True)).to_have_count(0)
            profile.update(connected=True, enabled=True)
            page.reload()
            expect(codex).to_have_attribute("aria-pressed", "true")
            codex_tab.click()
            expect(codex_model).to_have_value("synthetic-codex")
            assert actions.count("save") == 1 and actions.count("resume") == 2
        finally:
            browser.close()
