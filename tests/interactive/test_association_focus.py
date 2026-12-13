"""Scope, evidence isolation and retention checks for page/component/action previews."""

import pytest
from vks_api.association_focus import focus_for, focus_query, focused_rows, retention_baseline, similar_text
from vks_api.interactive_ai import ChapterIndex, ReassociationInput

from tests.interactive import test_assistant
from tests.interactive.test_reassociation_preview import preview

workspace = test_assistant.workspace
interactive = test_assistant.interactive
assistant = test_assistant.assistant

PAGE = "/actual/缴费/billChargeout.html"
CARD = "/actual/缴费/components/pages__billChargeout__components__billCard.html"


def request(label, selector="button", route=PAGE):
    return ReassociationInput(
        package_id="00000000-0000-0000-0000-000000000001",
        target={"label": label, "selector": selector, "route": route, "frame_path": []},
        context={
            "scope": "module" if selector == "body" else "control",
            "page_title": "计费出账",
            "nearby_labels": ["提交审核", "创建账单"],
        },
    )


def chapter(label, content="", document="计费出账"):
    return {
        "revision_id": label,
        "document_revision_id": document,
        "document_name": document,
        "name": label,
        "content": content,
    }


ACTIONS = ["开始计算", "核对账单", "提交审核", "创建账单"]


@pytest.mark.parametrize("action", ACTIONS)
def test_action_is_not_its_sibling_or_same_named_drawer(action):
    form = request(action, route=CARD)
    assert focus_for(form) == {"level": "control", "component": "billCard", "page_key": "billChargeout"}
    assert not focus_query(form).context.nearby_labels
    assert form.context.nearby_labels
    wrong = chapter("人工操作", action, "账单中心")
    rows = [wrong, *map(chapter, ACTIONS)]
    assert focused_rows(form, rows) == [chapter(action)]
    assert focused_rows(form, rows, {"人工操作"}) == [wrong, chapter(action)]


def test_scope_and_component_word_boundary():
    page = request("计费出账", "body")
    card = request("billCard", "body", CARD + "?id=1")
    assert focus_for(page)["level"] == "module"
    assert focus_for(card)["level"] == "component"
    rows = [chapter("其他接口", "queryPayingBillCard"), chapter("任务卡片", "billCard 当前任务")]
    assert focused_rows(page, rows) == rows
    assert focused_rows(card, rows) == rows[1:]


def test_excerpt_finds_action_below_page_intro():
    form = request("创建账单")
    row = chapter("操作手册", "计费出账" * 500 + "创建账单通过 createTaskBill 提交。")
    assert "createTaskBill" in ChapterIndex([row]).search(form.target, form.context, set())[0]["content"]


def test_narrow_multi_action_draft_keeps_dependent_conditions():
    text = "".join("## " + action + "\n" + "业务流程。" * 60 + "\n" for action in ACTIONS)
    text += "公式及参数保留\n## 提交审核\n创建账单的前提。"
    assert retention_baseline(request("计费出账", "body"), text) == text
    narrowed = retention_baseline(request("创建账单"), text)
    assert "开始计算" not in narrowed and "公式及参数保留" in narrowed and "创建账单的前提" in narrowed
    assert retention_baseline(request("查询"), text) == text


def test_similarity_is_advisory_and_ignores_shared_headings():
    body = "按原任务查询账单并核对已生成的主单和明细。" * 8
    assert similar_text("## 创建\n" + body + "[1]", ["## 删除\n" + body + "[2]"])
    assert not similar_text("## 创建\n" + body, ["## 创建\n" + "确认删除申请。" * 20])
    assert not similar_text("共用短语", ["共用短语"])


def test_focus_in_actual_preview_request(assistant):
    (web, _svc, _owner, pid, _aid, grant, *_), body, calls = assistant
    preview(web, pid, grant, body)
    assert calls[0]["association_focus"]["level"] == "control"
    assert calls[0]["control"] == body["target"]


def test_batch_similar_control_warning_without_saving(assistant, monkeypatch):
    import json

    from vks_api.jobs import execute_job

    from tests.interactive.test_reassociation_batches import get, post
    from tests.interactive.test_reassociation_preview import bindings

    (web, service, _owner, pid, aid, grant, *_), body, calls = assistant
    original = test_assistant.response

    def duplicate(rid):
        result = original(rid)
        part = result["output"][0]["content"][0]
        answer = json.loads(part["text"])
        answer["explanation"] = "两个控件意外得到同一段完整的模块流程说明。" * 6
        part["text"] = json.dumps(answer)
        return result

    monkeypatch.setattr(test_assistant, "response", duplicate)
    other = {**body, "target": {**body["target"], "selector": "#other", "label": "Other"}}
    job = post(
        web,
        pid,
        grant,
        "/reassociate/batch-preview",
        {
            "analysis_set_id": aid,
            "items": [body, other],
            "concurrency": 1,
        },
    )
    execute_job(service, job["job_id"])
    data = get(web, pid, grant, "/reassociate/batch-preview/" + job["job_id"])
    assert len(data["items"]) == 2
    for row in data["items"]:
        detail = get(web, pid, grant, "/reassociate/previews/" + row["preview_id"])
        assert detail["can_confirm"] and "高度相似" in detail["unknowns"][0]
    assert not bindings(web, pid, aid, grant) and len(calls) == 2
