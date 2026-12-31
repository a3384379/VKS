"""Retirement requires independent evidence of both removals."""

from io import BytesIO
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
from vks_api.interactive import InteractiveBinding, InteractiveKnowledgeService
from vks_api.knowledge_autopilot import control
from vks_api.knowledge_maintenance_contracts import AutopilotCommand
from vks_api.models import Relation, uid
from vks_api.prototype_retirement import target_decision

from tests.interactive import test_materials
from tests.interactive.test_materials import activate, selected, stage
from tests.interactive.test_native_documents_browser import native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


def package(text):
    f = BytesIO()
    with ZipFile(f, "w") as z:
        z.writestr("index.html", "<title>Inventory</title>" + text)
    return f.getvalue()


target = {"route": "/", "frame_path": [], "selector": "#ship", "label": "Ship", "state": "", "open_steps": []}


def test_unverified_rename_and_ambiguous_moves_are_preserved():
    other = dict(target, route="/new.html")
    bound = {("/new.html", "#ship", ())}
    assert target_decision(target, [target], [other], set())[0] == "uncertain"
    assert target_decision(target, [target], [other], bound)[0] == "covered"
    assert target_decision(target, [target], [other, dict(other, selector="#send")], bound)[0] == "uncertain"
    assert target_decision(target, [target], [dict(target, label="Ship parcel")], bound)[0] == "uncertain"
    assert target_decision(target, [target], [], bound)[0] == "uncertain"


def migrate(fixture, keep_document, *, successor=False):
    _, service, owner, manager, projects = fixture
    pid, aid = projects[0]
    args = service, owner, manager, pid, aid
    proto = stage(*args, "prototype", package('<button id="ship">Ship</button>'), filename="site.zip")
    doc = stage(*args, "documents", "# Dispatch\n\nShip the parcel.")
    activate(*args, [proto, doc])
    links = InteractiveKnowledgeService(service)
    catalog = selected(service, owner, pid, aid)
    section = links.document(owner, pid, catalog["documents"][0]["revision_id"], aid)["sections"][0]
    links.save(
        owner,
        pid,
        InteractiveBinding(
            analysis_set_id=aid,
            package_id=proto["artifact_id"],
            target=target,
            point={"title": "Dispatch", "summary": "Ship the parcel."},
            section_revision_ids=[section["revision_id"]],
        ),
        str(catalog["selection_version"]),
        uid(),
    )
    updates = [
        stage(
            *args,
            "prototype",
            package('<button id="buy">{}</button>'.format("Send parcel" if successor else "Buy")),
            proto["package_id"],
            filename="site.zip",
        )
    ]
    if not keep_document:
        updates.append(
            stage(
                *args,
                "documents",
                "# Send\n\nSend the parcel now." if successor else "# Purchase\n\nBuy supplies.",
                doc["package_id"],
                filename="new.md",
            )
        )
    changed = activate(*args, updates)
    if changed.get("job_id"):
        service.process_job(changed["job_id"])
    return pid, aid


def check(service, owner, pid, aid):
    version = control(service, owner, pid, aid)["version"]
    status = control(
        service,
        owner,
        pid,
        aid,
        AutopilotCommand(operation="check", analysis_set_id=aid, expected_version=version),
        uid(),
    )
    service.process_job(status["recent"][0]["job_id"])
    return control(service, owner, pid, aid)["recent"][0]


def test_keep_live_manual_citation(materials):
    _, service, owner, _, _ = materials
    pid, aid = migrate(materials, True)
    run = check(service, owner, pid, aid)
    assert run["cleanup"][0]["reason"] == "retained"
    assert not run["cleanup_release_id"]


def test_retirement_and_restore_from_studio(materials, tmp_path, monkeypatch):
    web, service, owner, _, _ = materials
    pid, aid = migrate(materials, False)
    run = check(service, owner, pid, aid)
    assert run["cleanup"][0]["citations"] == 1
    assert run["cleanup_release_id"] and run["state"] != "conflict"
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as pw,
        pw.chromium.launch(executable_path=chromium_path(pw), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(12000)
        page.goto(f"{url}/#project={pid}&analysis={aid}&view=knowledge-workbench&knowledge_tab=maintenance")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        page.locator(".watch-task > button.watch-row").first.click()
        page.get_by_text("已归档 1 个失效入口", exact=True).click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_text("/ · #ship")).to_be_visible()
        assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
        dialog.get_by_text("撤回本批归档").click()
        dialog.get_by_text("确认撤回").click()
        expect(dialog.get_by_text("已撤回", exact=True)).to_be_visible()
    again = check(service, owner, pid, aid)
    assert not again.get("cleanup")
    with service.db() as s:
        edge = s.scalar(
            select(Relation).where(Relation.analysis_set_id == aid, Relation.relation_type == "has_business_point")
        )
        assert edge.manual_lock and not edge.excluded and edge.validity_status == "broken"


def test_semantic_successors_require_two_exact_quotes_and_consistent_groups():
    import json

    from vks_api.prototype_semantics import compare

    config = {"protocol": "responses", "model_id": "test", "max_input_tokens": 12000, "max_output_tokens": 1000}
    common = {
        "package": "package",
        "route": "/dispatch",
        "page": False,
        "label": "Dispatch",
        "text": "Ship the parcel today.",
    }
    data = {"old": {**common, "old": True}, "new": {**common, "old": False, "label": "Send parcel"}}
    data["unrelated"] = {**data["new"], "package": "elsewhere"}
    data["page"] = {**data["new"], "page": True}
    decisions = [
        {
            "old": "O0",
            "new": "N0",
            "confidence": 0.97,
            "kind": "renamed",
            "old_quote": common["text"],
            "new_quote": common["text"],
        }
    ]

    def send(body):
        rows = json.loads(body["input"][1]["content"])
        fields = body["text"]["format"]["schema"]["$defs"]["Match"]["properties"]
        assert fields["old"]["enum"] == [f"O{i}" for i in range(len(decisions))]
        assert fields["new"]["enum"] == ["", "N0"]
        assert set(rows) == {*fields["old"]["enum"], "N0"}
        return {
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": json.dumps({"matches": decisions})}]}
            ]
        }

    assert compare(config, data, send)["old"] == ("renamed", "new")
    data["new"]["route"] = "/orders"
    assert compare(config, data, send)["old"][0] == "uncertain"
    decisions[0]["kind"] = "moved"
    assert compare(config, data, send)["old"] == ("moved", "new")
    data["second"] = {**data["old"], "label": "Ship"}
    decisions[0]["kind"] = "merged"
    decisions.append({**decisions[0], "old": "O1"})
    assert list(compare(config, data, send).values()) == [("merged", "new")] * 2
    decisions[1]["new_quote"] = "unrelated text"
    assert list(compare(config, data, send).values()) == [("uncertain", None)] * 2


def test_project_model_rename_preserves_destination(materials, monkeypatch):
    import json

    from vks_api import ai_gateway

    from tests.interactive.test_business_graph_gap_ai import configure

    _, service, owner, _, _ = materials
    pid, aid = migrate(materials, False, successor=True)
    links = InteractiveKnowledgeService(service)
    cat = selected(service, owner, pid, aid)
    doc = links.document(owner, pid, cat["documents"][0]["revision_id"], aid)
    section = doc["sections"][0]
    links.save(
        owner,
        pid,
        InteractiveBinding(
            analysis_set_id=aid,
            package_id=next(x["id"] for x in cat["packages"] if x["kind"] == "prototype"),
            target={**target, "selector": "#buy", "label": "Send parcel"},
            point={"title": "Send parcel", "summary": "Send the parcel now."},
            section_revision_ids=[section["revision_id"]],
        ),
        str(cat["selection_version"]),
        uid(),
    )
    configure(service, pid)

    def respond(config, body):
        assert body["text"]["format"]["name"] == "prototype_successors"
        rows = json.loads(body["input"][1]["content"])
        assert "Ship the parcel" in rows["O0"]["text"] and "Send the parcel" in rows["N0"]["text"]
        result = {
            "matches": [
                {
                    "old": "O0",
                    "new": "N0",
                    "kind": "renamed",
                    "confidence": 0.97,
                    "old_quote": "Ship the parcel",
                    "new_quote": "Send the parcel",
                }
            ]
        }
        return {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(result)}]}],
            "usage": {"input_tokens": 100, "output_tokens": 50},
        }

    monkeypatch.setattr(ai_gateway, "request_model", respond)
    run = check(service, owner, pid, aid)
    assert run["cleanup"][0]["reason"] == "renamed"
    assert run["cleanup_release_id"]
    rows = [x for x in links.bindings(owner, pid, aid) if not x["excluded"]]
    assert len(rows) == 1 and rows[0]["sections"][0]["revision_id"] == section["revision_id"]


def offline_pages(pages):
    import json
    from base64 import b64encode
    from gzip import compress

    payload = {
        "routeMap": {"/" + path: path for path in pages},
        "pages": {path: {"title": path, "html": html} for path, html in pages.items()},
        "resources": [],
        "repoAssets": {},
    }
    return (
        b'<script id="prototypePackPayload" type="application/octet-stream">'
        + b64encode(compress(json.dumps(payload).encode()))
        + b"</script>"
    )


@pytest.mark.parametrize("scenario", ["verified", "denied", "ambiguous", "no-proof"])
def test_offline_successor_finds_chapter_and_creates_one_model_binding(materials, monkeypatch, scenario):
    import json

    from vks_api import ai_gateway
    from vks_api.prototype_semantics import gap_model_config, inputs

    from tests.interactive.test_business_graph_gap_ai import configure

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    args = service, owner, manager, pid, aid
    proto = stage(*args, "prototype", offline_pages({"desk.html": '<button id="ship">Ship</button>'}))
    doc = stage(*args, "documents", "# Dispatch\n\nShip the parcel.")
    activate(*args, [proto, doc])
    links = InteractiveKnowledgeService(service)
    cat = selected(service, owner, pid, aid)
    section = links.document(owner, pid, cat["documents"][0]["revision_id"], aid)["sections"][0]
    links.save(
        owner,
        pid,
        InteractiveBinding(
            analysis_set_id=aid,
            package_id=proto["artifact_id"],
            target={**target, "route": "/desk.html", "frame_path": ["actualPage"]},
            point={"title": "Dispatch", "summary": "Ship the parcel."},
            section_revision_ids=[section["revision_id"]],
        ),
        str(cat["selection_version"]),
        uid(),
    )
    updated = stage(
        *args,
        "prototype",
        offline_pages({"order.html": '<button id="send">Send parcel</button><button id="ignore">Help</button>'}),
        proto["package_id"],
    )
    manual = stage(
        *args,
        "documents",
        "# Send parcel\n\nSend the parcel now.\n\n# Stock\n\nCheck inventory.",
        doc["package_id"],
        filename="current.md",
    )
    updates = [updated, manual]
    if scenario == "ambiguous":
        updates.append(
            stage(*args, "documents", "# Send parcel\n\nSend a competing parcel.", filename="other.md", name="Other")
        )
    change = activate(*args, updates)
    if change.get("job_id"):
        service.process_job(change["job_id"])
    configure(service, pid)
    config = gap_model_config(service, owner, pid)
    if scenario == "denied":
        from vks_api import prototype_successors

        monkeypatch.setattr(prototype_successors, "permits_project_model", lambda *a, **kw: False)
    with service.db() as s:
        data = inputs(service, s, owner, pid, aid, config)

    def snapshot():
        from vks_api.models import Selection

        with service.db() as s:
            return (
                set(s.scalars(select(Selection.entity_revision_id).where(Selection.analysis_set_id == aid))),
                {
                    (edge.id, edge.row_version, edge.excluded, edge.validity_status)
                    for edge in s.scalars(select(Relation).where(Relation.analysis_set_id == aid))
                },
            )

    baseline = snapshot()
    if scenario in {"denied", "ambiguous"}:
        assert all(v["old"] for v in data.values())
    else:
        assert sorted(v["label"] for v in data.values()) == ["Send parcel", "Ship"]

    def respond(config, body):
        if body["text"]["format"]["name"] != "prototype_successors":
            raise ValueError("No explanation in this test")
        match = {
            "old": "O0",
            "new": "N0",
            "kind": "moved",
            "confidence": 0.97,
            "old_quote": "Ship the parcel",
            "new_quote": "Missing source!" if scenario == "no-proof" else "Send the parcel now",
        }
        return {
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": json.dumps({"matches": [match]})}]}
            ],
            "usage": {"input_tokens": 100, "output_tokens": 50},
        }

    monkeypatch.setattr(ai_gateway, "request_model", respond)
    run = check(service, owner, pid, aid)
    if scenario != "verified":
        assert not run["cleanup_release_id"]
        assert run["cleanup"][0]["reason"] == "uncertain"
        assert baseline == snapshot()
        return
    assert run["cleanup"][0]["reason"] == "moved"
    assert run["cleanup_release_id"]
    rows = [x for x in links.bindings(owner, pid, aid) if not x["excluded"]]
    assert len(rows) == 1 and rows[0]["origin"] == "model" and rows[0]["validity_status"] == "valid"
    assert rows[0]["sections"][0]["revision_id"] == next(v["revision"] for v in data.values() if not v["old"])


@pytest.mark.parametrize("invalid", ["missing", "reversed"])
def test_packed_control_retries_invalid_lecture_with_business_proof(materials, monkeypatch, invalid):
    import json

    from vks_api import ai_gateway
    from vks_api.explanation_batches import read_explanation
    from vks_api.interactive_ai import ExplanationInput, InteractiveAssistant
    from vks_api.knowledge_maintenance import dispatch_events
    from vks_api.models import Job

    from tests.interactive.test_business_graph_gap_ai import configure

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    args = service, owner, manager, pid, aid
    proto = stage(*args, "prototype", offline_pages({"desk.html": '<button id="ship">发货</button>'}))
    doc = stage(*args, "documents", "# 出库条件\n\n核对收件人后才能发货。")
    activate(*args, [proto, doc])
    links = InteractiveKnowledgeService(service)
    cat = selected(service, owner, pid, aid)
    section = links.document(owner, pid, cat["documents"][0]["revision_id"], aid)["sections"][0]
    locator = {**target, "label": "发货", "route": "/desk.html", "frame_path": ["actualPage"]}
    links.save(
        owner,
        pid,
        InteractiveBinding(
            analysis_set_id=aid,
            package_id=proto["artifact_id"],
            target=locator,
            point={"title": "发货", "summary": "核对收件人后才能发货。"},
            section_revision_ids=[section["revision_id"]],
        ),
        str(cat["selection_version"]),
        uid(),
    )
    configure(service, pid)
    attempts = []

    def respond(config, body):
        payload = json.loads(body["input"][1]["content"])
        assert not payload["context"]["page_title"]
        chapters = payload["chapters"]
        inspected = next(c["revision_id"] for c in chapters if "原型核对" in c["name"])
        assert section["revision_id"] in {c["revision_id"] for c in chapters}
        assert payload["citation_plan"] == {"control": inspected, "business": [section["revision_id"]]}
        attempts.append(payload["context"]["section_title"])
        answer = {
            "title": "发货说明",
            "confidence": 0.95,
            "unknowns": [],
            "explanation": "页面显示发货按钮。[1]",
            "section_revision_ids": [inspected],
        }
        if len(attempts) == 1 and invalid == "reversed":
            answer["explanation"] = "页面显示发货按钮。[2]\n\n核对收件人后才能发货。[1]"
            answer["section_revision_ids"].append(section["revision_id"])
        if len(attempts) == 2:
            answer["explanation"] += "\n\n核对收件人后才能发货。[2]"
            answer["section_revision_ids"].append(section["revision_id"])
        return {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}]}],
            "usage": {"input_tokens": 100, "output_tokens": 50},
        }

    monkeypatch.setattr(ai_gateway, "request_model", respond)
    before = manager.library(owner, pid, aid)["packages"]
    run = check(service, owner, pid, aid)
    assert selected(service, owner, pid, aid)["documents"] == cat["documents"]
    assert manager.library(owner, pid, aid)["packages"] == before
    assert any(step["action"] == "supplement_binding" for step in run["steps"])
    import time

    time.sleep(1.1)
    dispatch_events(service)
    with service.db() as s:
        jid = s.scalar(select(Job.id).where(Job.project_id == pid, Job.state == "queued"))
    assert jid
    service.process_job(jid)
    assert len(set(attempts)) == 2
    form = ExplanationInput(analysis_set_id=aid, package_id=proto["artifact_id"], target=locator)
    with service.db() as s:
        saved = read_explanation(InteractiveAssistant(service), s, owner, pid, form)
    assert saved and len(saved["sections"]) == 2 and "收件人" in saved["explanation"]
    assert saved["explanation"] == "页面显示发货按钮。[1]\n\n核对收件人后才能发货。[2]"
    assert saved["sections"][1]["revision_id"] == section["revision_id"]
    proof = saved["sections"][0]
    source = links.document(owner, pid, proof["document_revision_id"], aid)
    assert source["row_version"] is None
    assert source["sections"][0]["revision_id"] == proof["revision_id"]
    assert selected(service, owner, pid, aid)["documents"] == cat["documents"]
    assert manager.library(owner, pid, aid)["packages"] == before
