"""Exercise request-bound credentials, durable graph checkpoints and billing fences."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select
from vks_api import ai_gateway, chatgpt_plan
from vks_api.association_inference import response_for
from vks_api.graph_evolution_extraction import FACT_FIELDS
from vks_api.graph_evolution_models import GraphEvolutionRun
from vks_api.jobs import reconcile
from vks_api.models import Job, Outbox
from vks_connect.chatgpt_plan import PlanError

from tests.versioning import test_graph_business_issues as fixtures
from tests.versioning.test_fixed_library_export import data

materials = fixtures.materials
pilot = fixtures.pilot
evolution = fixtures.evolution
notification = fixtures.notification


class PlanFixture:
    def __init__(self, service, owner, pid, monkeypatch):
        self.service = service
        self.profile_id = "fake-studio-account"
        self.key = chatgpt_plan.selection_key(service, owner, pid)
        self.selection = {"provider": chatgpt_plan.PLAN_PROVIDER, "model": "fake-window-model", "profile_id": self.profile_id}
        self.owner = chatgpt_plan.selection_key(service, owner, "")
        self.calls = []
        self.run_provider = None
        monkeypatch.setenv("VKS_CHATGPT_LOCAL", "1")
        monkeypatch.setattr(chatgpt_plan, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(chatgpt_plan, "runtime", lambda _: self)
        service.personal_mode = True

    def setting(self, key):
        return {"owner": self.owner} if key == "studio-owner" else self.selection.copy() if key == self.key else {}

    def status(self):
        return {"profile_id": self.profile_id, "connected": True}

    def generate(self, profile, body, *, check, before_send, **_):
        assert profile == self.profile_id and body["model"] == "fake-window-model" and body["store"] is False
        check()
        if self.run_provider:
            self.run_provider("before")
        before_send()
        text = json.loads(body["input"][1]["content"])["source_1"]
        self.calls.append(text)
        if self.run_provider:
            self.run_provider("after")
        quote = next((line for line in reversed(text.splitlines()) if line.strip()), "")
        claims = [] if not quote else [{**dict.fromkeys(FACT_FIELDS), "level": "requirement", "quote": quote}]
        return response_for({"claims": claims}, "responses", (71, 23), [])


def plan_client(case, origin="http://127.0.0.1:5193"):
    service = case["service"]
    service.studio_base_url = origin + "/"
    token, owner = service.login(service.bootstrap_token)
    client = TestClient(case["web"].app, base_url=origin, client=("127.0.0.1", 43111))
    client.cookies.set("vks_session", token)
    return client, {"Origin": origin, "X-CSRF-Token": owner.csrf_token, "X-VKS-Graph-Window": str(uuid4())}


def request(client, path, headers, key, payload=None):
    return client.post(path, json=payload or {}, headers={**headers, "Idempotency-Key": key})


def accepted(resp):
    assert resp.status_code == 202, resp.text
    return resp.json()["data"]


def window_case(notification, monkeypatch):
    case, proofs = notification
    plan = PlanFixture(case["service"], case["owner"], case["pid"], monkeypatch)
    client, headers = plan_client(case)
    path = case["base"] + "/runs"
    form = {
        "analysis_set_id": case["aid"], "engine": "model",
        "document_revision_ids": [proofs[key]["passage"]["document_revision_id"] for key in ("requirement", "verification")],
    }
    return case, plan, client, headers, path, form


def test_window_requires_the_original_tab_and_login_and_keeps_the_initial_scope(notification, monkeypatch):
    case, plan, client, headers, path, form = window_case(notification, monkeypatch)
    missing_tab = {key: value for key, value in headers.items() if key != "X-VKS-Graph-Window"}
    assert request(client, path, missing_tab, "without-window", form).status_code == 409
    started = accepted(request(client, path, headers, "create-window", form))
    assert accepted(request(client, path, headers, "create-window", form)) == started
    assert started["execution_mode"] == "window" and started["state"] == "partial" and started["cursor"]
    assert started["stop_reason"] == "window_required" and "completed_at" not in started
    endpoint = path + f"/{started['id']}/resume"
    with case["service"].Session() as s:
        job = s.get(Job, started["job_id"])
        assert job.state == "paused" and job.stage == "WAITING_WINDOW"
        assert s.scalar(select(Outbox).where(Outbox.job_id == job.id)) is None
        run = s.get(GraphEvolutionRun, started["id"])
        assert run.scope["window"]["commit_id"]
        assert headers["X-VKS-Graph-Window"] not in json.dumps(run.scope)
    case["service"].process_job(started["job_id"])
    assert not plan.calls

    wrong_tab = {**headers, "X-VKS-Graph-Window": str(uuid4())}
    assert request(client, endpoint, wrong_tab, "another-window").status_code == 403
    another_client, another_login = plan_client(case)
    another_login["X-VKS-Graph-Window"] = headers["X-VKS-Graph-Window"]
    assert request(another_client, endpoint, another_login, "another-login").status_code == 403
    assert not plan.calls

    first = accepted(request(client, endpoint, headers, "first-window-step"))
    assert first["coverage"]["analyzed"] == 1 and first["coverage"]["queued"] == 1
    assert accepted(request(client, endpoint, headers, "first-window-step")) == first
    assert len(plan.calls) == 1
    fixtures.test_graph_evolution.save_sources(case, "work-edit-during-scan", extra="# 新增规则\n\n新资料已变更。")
    plan.selection["model"] = "different-window-model"
    assert request(client, endpoint, headers, "different-model").status_code == 412
    plan.selection["model"] = "fake-window-model"
    last = accepted(request(client, endpoint, headers, "same-window-continues"))
    assert last["state"] == "ready" and last["coverage"]["analyzed"] == 2
    assert last["scope_fingerprint"] == started["scope_fingerprint"] and len(plan.calls) == 2
    assert all("新资料已变更" not in text for text in plan.calls)
    with case["service"].Session() as s:
        used = list(s.scalars(select(ai_gateway.ModelUsage)))
        assert len(used) == 2 and all((row.state, row.input_tokens, row.output_tokens) == ("succeeded", 71, 23) for row in used)


def test_unsent_window_failure_can_resume_but_an_unknown_send_is_not_repeated(notification, monkeypatch):
    case, plan, client, headers, path, form = window_case(notification, monkeypatch)
    started = accepted(request(client, path, headers, "create-window", form))
    endpoint = path + f"/{started['id']}/resume"

    def reconnect(phase):
        if phase == "before":
            raise PlanError("VKS_CHATGPT_RECONNECT", "本机需要恢复授权。", 409)

    plan.run_provider = reconnect
    assert request(client, endpoint, headers, "no-provider-send").status_code == 409
    assert not plan.calls
    with case["service"].Session() as s:
        [usage] = s.scalars(select(ai_gateway.ModelUsage))
        assert usage.state == "not_sent" and usage.input_tokens == usage.output_tokens == 0
    assert data(client.get(path + f"/{started['id']}"))["coverage"]["queued"] == 2

    def unknown(phase):
        if phase == "after":
            raise PlanError("VKS_CHATGPT_NETWORK", "连接中断，结果未知。", 503)

    plan.run_provider = unknown
    sent = accepted(request(client, endpoint, headers, "send-with-lost-reply"))
    assert sent["coverage"]["outcome_unknown"] == 1 and sent["coverage"]["queued"] == 1
    assert sent["stop_reason"] == "model_outcome_unknown"
    assert len(plan.calls) == 1
    plan.run_provider = None
    done = accepted(request(client, endpoint, headers, "finish-other-source"))
    assert done["coverage"]["analyzed"] == done["coverage"]["outcome_unknown"] == 1
    assert len(plan.calls) == 2
    assert accepted(request(client, endpoint, headers, "nothing-left")) == done

    repeated = accepted(request(client, path, headers, "new-analysis-same-input", form))
    again = path + f"/{repeated['id']}/resume"
    accepted(request(client, again, headers, "reuse-one"))
    final = accepted(request(client, again, headers, "reuse-two"))
    assert final["coverage"]["reused"] == final["coverage"]["outcome_unknown"] == 1
    assert len(plan.calls) == 2


def test_expired_window_lease_never_requeues_a_dispatched_model(notification, monkeypatch):
    case, plan, client, headers, path, form = window_case(notification, monkeypatch)
    started = accepted(request(client, path, headers, "create-window", form))
    endpoint = path + f"/{started['id']}/resume"
    submitted, finish = Event(), Event()

    def block(phase):
        if phase == "after":
            submitted.set()
            assert finish.wait(8)

    plan.run_provider = block
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(request, client, endpoint, headers, "interrupted-window")
        try:
            assert submitted.wait(5)
            concurrent = accepted(request(client, endpoint, headers, "second-click-while-running"))
            assert concurrent["state"] == "extracting" and len(plan.calls) == 1
            with case["service"].db() as s:
                s.get(Job, started["job_id"]).lease_until = "2000-01-01T00:00:00Z"
            reconcile(case["service"])
            case["service"].process_job(started["job_id"])
            with case["service"].Session() as s:
                assert s.get(Job, started["job_id"]).state == "paused"
                assert s.scalar(select(Outbox).where(Outbox.job_id == started["job_id"])) is None
        finally:
            finish.set()
        assert active.result(timeout=8).status_code == 409
    assert len(plan.calls) == 1
    plan.run_provider = None
    result = accepted(request(client, endpoint, headers, "continue-after-expiry"))
    assert result["coverage"]["outcome_unknown"] == result["coverage"]["analyzed"] == 1
    assert len(plan.calls) == 2


def test_studio_closes_and_reopens_the_same_window_without_background_model_calls(notification, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    case, _ = notification
    plan = PlanFixture(case["service"], case["owner"], case["pid"], monkeypatch)
    first_call, let_finish = Event(), Event()

    def block_first(phase):
        if phase == "after" and len(plan.calls) == 1:
            first_call.set()
            assert let_finish.wait(20)

    plan.run_provider = block_first
    with (
        native_studio(case["web"].app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        case["service"].studio_base_url = url + "/"
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        page.goto(url + f"/#project={case['pid']}&analysis={case['aid']}&view=business-graphs&graph_diagnostic=1")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        page.get_by_role("button", name="项目发现", exact=True).click()
        dialog = page.get_by_role("dialog", name="项目发现", exact=True)
        dialog.get_by_label("分析方式").select_option("model")
        dialog.get_by_role("button", name="核对分析范围", exact=True).click()
        dialog.get_by_role("button", name="开始分析", exact=True).click()
        try:
            assert first_call.wait(12)
            expect(dialog.get_by_text("模型分析需要保持当前 Studio 窗口打开", exact=False)).to_be_visible()
            dialog.get_by_role("button", name="关闭", exact=True).click()
        finally:
            let_finish.set()

        with case["service"].Session() as session:
            [run_id] = session.scalars(select(GraphEvolutionRun.id)).all()
        key = f"vks.graph-window.{case['pid']}"
        stored_token = page.evaluate("(key) => sessionStorage.getItem(key)", key)
        duplicate = context.new_page()
        duplicate.add_init_script(script=f"sessionStorage.setItem({json.dumps(key)}, {json.dumps(stored_token)})")
        duplicate.goto(page.url)
        duplicate.get_by_role("button", name="项目发现", exact=True).click()
        other_dialog = duplicate.get_by_role("dialog", name="项目发现", exact=True)
        other_dialog.get_by_label("分析记录").select_option(run_id)
        other_resume = other_dialog.get_by_role("button", name="继续分析", exact=True)
        expect(other_resume).to_be_visible(timeout=12000)
        other_resume.click()
        expect(other_dialog.get_by_role("alert").get_by_text("请在最初开始分析的 Studio 窗口继续")).to_be_visible()
        assert len(plan.calls) == 1
        duplicate.close()
        page.bring_to_front()
        page.reload()
        page.get_by_role("button", name="项目发现", exact=True).click()
        dialog.get_by_label("分析记录").select_option(run_id)
        resume = dialog.get_by_role("button", name="继续分析", exact=True)
        expect(resume).to_be_visible(timeout=12000)
        assert len(plan.calls) == 1
        resume.click()
        expect(dialog.get_by_text("分析完成", exact=False).or_(
            dialog.get_by_role("status").filter(has_text="部分完成"),
        ).first).to_be_visible(timeout=14000)
        expect(dialog.get_by_role("button", name="继续分析", exact=True)).to_have_count(0, timeout=14000)
        assert len(plan.calls) > 1 and plan.calls.count(plan.calls[0]) == 1
