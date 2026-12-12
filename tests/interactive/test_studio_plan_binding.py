"""The same personal Studio can be moved without taking over a different binding."""

import hashlib
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from vks_api import chatgpt_plan
from vks_connect.chatgpt_plan import PlanSession

from tests.interactive import test_materials

materials = test_materials.materials


@pytest.mark.parametrize("moved", [True, False])
def test_legacy_binding_survives_move_and_preserves_distinct_project_choices(materials, tmp_path, monkeypatch, moved):
    web, service, _, _, projects = materials
    session, actor = service.login(service.bootstrap_token)
    origin = "http://127.0.0.1:5193"
    service.personal_mode = True
    service.studio_base_url = origin
    old = service.data_dir
    if moved:
        old = tmp_path / "previous"
        old.mkdir()
        monkeypatch.setenv("VKS_CHATGPT_PREVIOUS_DATA_DIR", str(old))
    monkeypatch.setenv("VKS_CHATGPT_LOCAL", "1")
    monkeypatch.setattr(chatgpt_plan, "sys", SimpleNamespace(platform="darwin"))
    plan = PlanSession(tmp_path / "connector")
    monkeypatch.setattr(chatgpt_plan, "runtime", lambda _: plan)
    monkeypatch.setattr(plan, "begin", lambda: pytest.fail("a different Studio must never start login"))
    profile = {"id": "active", "connected": True, "account": "fixture@example.test"}
    plan.setting(plan.profile_key, profile)

    def legacy(project=""):
        return "studio:" + hashlib.sha256(f"{old}\n{actor.id}\n{project}".encode()).hexdigest()

    plan.claim_studio(legacy())
    first, second = (p[0] for p in projects)
    for pid, source in [(first, "api-key"), (second, "chatgpt-plan")]:
        plan.setting(legacy(pid), {"provider": source, "profile_id": "active", "model": "fixture"})

    client = TestClient(web.app, base_url=origin, client=("127.0.0.1", 43430))
    client.cookies.set("vks_session", session)

    def manage(pid, action="status"):
        return client.post(f"/api/v3/projects/{pid}/chatgpt-plan", json={"action": action},
                           headers={"Origin": origin, "X-CSRF-Token": actor.csrf_token})

    other = replace(actor, id="another-user")
    assert not chatgpt_plan._binding_keys(plan, service, other, first)[0]
    if moved:
        marker = old / "connector-instance-id"
        for identity in (None, "other-instance"):
            if identity:
                marker.write_text(identity)
            response = manage(first).json()["data"]
            assert not response["can_connect"] and not response["connected"] and not response["account"]
            assert not response["model"] and "核对" in response["message"]
            assert manage(first, "connect").status_code == 403
            assert plan.setting("studio-owner") == {"owner": legacy()}
        marker.write_bytes((service.data_dir / "connector-instance-id").read_bytes())

    assert chatgpt_plan._binding_keys(plan, service, actor, first)[0]
    assert not chatgpt_plan._binding_keys(plan, service, other, first)[0]
    from fastapi import Request
    from vks_api.service import DomainError

    request = Request({
        "type": "http", "method": "GET", "scheme": "http", "path": "/", "client": ("127.0.0.1", 43210),
        "headers": [(b"host", b"127.0.0.1:5193"), (b"cookie", b"vks_session=test")],
    })
    with chatgpt_plan.studio_plan(service, request, actor, second, allow_read=True):
        assert chatgpt_plan.current_selection(actor, second)["model"] == "fixture"
        assert plan.setting("studio-owner") == {"owner": legacy()}
        first_status = manage(first).json()["data"]
        with pytest.raises(DomainError, match="已变化"):
            chatgpt_plan.current_selection(actor, second)
    assert first_status["connected"] and first_status["can_resume"] and not first_status["selected"]
    assert plan.setting("studio-owner") == {"owner": chatgpt_plan.selection_key(service, actor, "")}
    assert not chatgpt_plan._binding_keys(plan, service, other, first)[0]
    if moved:
        marker.unlink()
    assert manage(second).json()["data"]["enabled"]
    assert plan.profile() == profile
    for project in (first, second):
        stable = chatgpt_plan.selection_key(service, actor, project)
        assert plan.setting(stable) == plan.setting(legacy(project))
        moved_again = SimpleNamespace(data_dir=tmp_path / "new", connector_instance_id=service.connector_instance_id)
        assert chatgpt_plan.selection_key(moved_again, actor, project) == stable
    different = SimpleNamespace(data_dir=service.data_dir, connector_instance_id="different")
    assert not chatgpt_plan._binding_keys(plan, different, actor, first)[0]
    client.close()
    plan.http.close()
