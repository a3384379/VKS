"""Release and provenance checks using isolated, synthetic pilot knowledge."""

import json
from collections import Counter
from copy import deepcopy
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from vks_api import ai_gateway, business_graph_overview, business_graphs
from vks_api.ai_gateway import ModelPolicy, ModelUsage, PolicyInput
from vks_api.business_graph_contracts import BusinessGraphInput
from vks_api.business_graphs import BusinessGraphService, graph_source_sha256
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.materials import MaterialTrash
from vks_api.models import Artifact, Revision
from vks_api.prototype_previews import PrototypePreviews
from vks_api.reading import ReadingService

from packages.private_files import write_private_file
from tests.interactive import test_materials

materials = test_materials.materials


@pytest.fixture(autouse=True)
def use_test_data_directory(monkeypatch):
    monkeypatch.delenv("VKS_BUSINESS_GRAPH_DIR", raising=False)


def private_json(path, value):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    write_private_file(path, json.dumps(value, ensure_ascii=False).encode("utf-8"))


def example_graph(pid, release, menu, other_page, evidence):
    def step(key, module, sources=("public",)):
        return {
            "key": key,
            "module_key": module,
            "label": f"step {key}",
            "action": f"action {key}",
            "evidence_keys": list(sources),
        }

    def transition(key, start, end, sources=("public",), kind="next"):
        return {
            "key": key,
            "from_step": start,
            "to_step": end,
            "kind": kind,
            "condition": f"condition {key}",
            "outcome": f"outcome {key}",
            "evidence_keys": list(sources),
        }

    def scene(key, order, links, sources=("public",)):
        return {
            "key": key,
            "label": f"scene {key}",
            "applicability": f"case {key}",
            "start_step": order[0],
            "terminal_steps": [order[-1]],
            "main_path": order,
            "step_keys": order,
            "transition_keys": links,
            "evidence_keys": list(sources),
        }

    return {
        "schema_version": 1,
        "project_id": pid,
        "release_id": release["id"],
        "manifest_sha256": release["manifest_sha256"],
        "graph_key": "example",
        "title": "Example graph",
        "default_scenario_key": "normal",
        "evidence_keys": ["public"],
        "menu": {**menu, "kind": "menu"},
        "modules": [
            {"key": "entry_module", "label": "Visible menu", "kind": "menu", "prototype_refs": [menu, other_page]},
            {"key": "hidden_module", "label": "Hidden service", "kind": "service"},
            {"key": "after_module", "label": "After the private boundary", "kind": "service"},
        ],
        "scenarios": [
            scene("normal", ["start", "secret_step", "after"], ["secret_boundary", "finish"]),
            scene("private_scenario", ["start", "wait"], ["pending", "loop_back"], ("private",)),
        ],
        "steps": [
            step("start", "entry_module"),
            step("secret_step", "hidden_module", ("public", "private")),
            step("after", "after_module"),
            step("wait", "entry_module"),
        ],
        "transitions": [
            transition("secret_boundary", "start", "secret_step", ("public", "private")),
            transition("finish", "secret_step", "after"),
            transition("pending", "start", "wait"),
            transition("loop_back", "wait", "start", kind="check"),
        ],
        "data_objects": [
            {
                "key": "amount",
                "label": "Example amount",
                "correlation_keys": ["secret identifier"],
                "evidence_keys": ["private"],
            },
        ],
        "effects": [
            {
                "key": "effect",
                "step_key": "start",
                "object_key": "amount",
                "operation": "read",
                "timing": "before",
                "condition": "known test source",
                "before": "unknown",
                "after": "known",
                "evidence_keys": ["public"],
            },
            {
                "key": "secret_effect",
                "step_key": "start",
                "object_key": "amount",
                "operation": "update",
                "timing": "during",
                "condition": "secret condition",
                "before": "old",
                "after": "new",
                "evidence_keys": ["private"],
            },
        ],
        "evidence": evidence,
        "gaps": [
            {
                "target_key": "after",
                "question": "After-hidden question",
                "missing_evidence": "after-hidden proof",
                "evidence_keys": ["public"],
            },
            {
                "target_key": "normal",
                "question": "Visible question",
                "missing_evidence": "need another source",
                "evidence_keys": ["public"],
            },
            {
                "target_key": "normal",
                "question": "Hidden question",
                "missing_evidence": "restricted context",
                "evidence_keys": ["private"],
            },
        ],
    }


@pytest.fixture
def pilot(materials, request):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    menu = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<title>Menu sample</title><p>Menu screen preview</p>"
    )
    page = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<title>Detail sample</title><p>Detail screen preview</p>"
    )
    public_content, public_filename = getattr(request, "param", ("# Public sample\n\nThe example.", "public.md"))
    public = test_materials.stage(
        service, owner, manager, pid, aid, "documents", public_content, filename=public_filename,
    )
    private = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        "# Private sample\n\nA restricted detail.",
        filename="private.md",
    )
    test_materials.activate(service, owner, manager, pid, aid, [menu, page, public, private])
    release = manager.checkpoint(owner, pid, aid, "Pilot sample", str(uuid4()))
    other_release = manager.checkpoint(owner, pid, aid, "Newer sample", str(uuid4()))
    links = InteractiveKnowledgeService(service)
    previews = PrototypePreviews(service)

    def locator(material):
        rows = previews.studio_pages(owner, pid, None, release["id"], material["package_id"], None, "/", [], 0, 1)
        return {
            "label": rows["items"][0]["label"],
            "package_key": material["package_id"],
            "page_ref": rows["items"][0]["page_ref"],
        }

    inputs = []
    for visibility in ("public", "private"):
        docs = links.catalog(owner, pid, release_id=release["id"])["documents"]
        doc = next(row for row in docs if visibility in row["name"].casefold())
        section = links.document(owner, pid, doc["revision_id"], release_id=release["id"])["sections"][0]
        with service.db() as s:
            revision = s.get(Revision, section["revision_id"])
            if visibility == "private":
                s.get(Artifact, revision.artifact_id).sensitivity = "confidential"
            inputs.append(
                {
                    "key": visibility,
                    "document_revision_id": doc["revision_id"],
                    "section_revision_id": revision.id,
                    "content_sha256": revision.content_sha256,
                    "claim": f"{visibility} sample claim",
                }
            )
    menu, page = locator(menu), locator(page)
    with service.db() as s:
        packages = links.catalog(owner, pid, release_id=release["id"])["packages"]
        private_page_artifact = next(row["id"] for row in packages if row["package_key"] == page["package_key"])
        s.get(Artifact, private_page_artifact).sensitivity = "confidential"
    path = service.data_dir / "business-graphs" / f"{release['id']}.json"
    raw = example_graph(pid, release, menu, page, inputs)
    BusinessGraphInput.model_validate(raw)
    private_json(path, raw)
    full = service.create_token(owner, pid, {"name": "full", "scopes": ["knowledge:read", "source:read", "trace:read"]})
    limited = service.create_token(owner, pid, {"name": "limited", "scopes": ["knowledge:read"]})
    return {
        "web": web,
        "service": service,
        "owner": owner,
        "scope": {"release_id": release["id"]},
        "aid": aid,
        "full": {"Authorization": f"Bearer {full['token']}"},
        "limited": {"Authorization": f"Bearer {limited['token']}"},
        "prefix": f"/api/v3/projects/{pid}/business-graphs",
        "other": projects[1][0],
        "menu": menu,
        "page": page,
        "raw": raw,
        "path": path,
        "other_release": other_release,
    }


def project_get(pilot, route, *, actor="full", params=None):
    return pilot["web"].get(
        f"{pilot['prefix']}/{route}", params=pilot["scope"] if params is None else params, headers=pilot[actor]
    )


def test_graph_versions_keep_legacy_and_filter_saved_content_permissions(pilot, monkeypatch):
    pid = pilot["raw"]["project_id"]
    original_id = pilot["scope"]["release_id"]
    latest = pilot["other_release"]
    old = {"release_id": original_id, "release_no": "v1"}
    new = {"release_id": latest["id"], "release_no": latest["release_no"]}
    root = pilot["path"].parent
    with pilot["service"].db() as s:
        s.add(MaterialTrash(project_id=pid, kind="purged_version", target_id=original_id, deleted_by=pilot["owner"].id))
    projections = []
    original_projection = BusinessGraphService._project_in_release

    def project_in_release(self, s, actor, pid, release, choices, key, **kwargs):
        projections.append((release.id, key))
        return original_projection(self, s, actor, pid, release, choices, key, **kwargs)

    monkeypatch.setattr(BusinessGraphService, "_project_in_release", project_in_release)

    def versions(actor="full"):
        response = project_get(pilot, "versions", actor=actor, params={})
        assert response.status_code == 200, response.text
        return response.json()["data"]["versions"]

    assert versions() == [old]
    assert projections == [(original_id, "example")]
    assert versions("limited") == [old]
    private_json(root / "projects" / f"{pid}.json", {
        "schema_version": 1,
        "project_id": pid,
        "menus": [
            {"graph_key": "example", "menu": pilot["raw"]["menu"], "source_release_id": original_id},
            {"graph_key": "later", "menu": {**pilot["page"], "kind": "menu"}},
        ],
    })
    folder = root / "releases" / latest["id"]
    folder.mkdir(mode=0o700, parents=True)
    private_json(folder / "example.json", {
        **pilot["raw"],
        "release_id": latest["id"],
        "manifest_sha256": latest["manifest_sha256"],
        "evidence_keys": ["private"],
    })
    private_json(folder / "later.json", {"sample": "ignore this file after confirming the first graph"})
    projections.clear()
    assert versions() == [new, old]
    assert projections == [(latest["id"], "example"), (original_id, "example")]
    assert versions("limited") == [old]
    assert pilot["web"].get(
        f"/api/v3/projects/{pilot['other']}/business-graphs/versions", headers=pilot["full"],
    ).status_code in (403, 404)
    assert pilot["web"].get(f"{pilot['prefix']}/versions").status_code == 401


def test_entry_uses_saved_registered_menu_identity(pilot):
    menu = pilot["menu"]
    scope = {**pilot["scope"], "package_key": menu["package_key"]}
    position = {**scope, "route": "/", "frame_path": "[]"}
    reply = project_get(pilot, "entry", params=position)
    assert reply.json()["data"] == {"eligible": True, "graph_key": "example", **pilot["scope"]}
    assert reply.headers["cache-control"] == "no-store"
    assert project_get(pilot, "entry", params={**scope, "page_ref": menu["page_ref"]}).json()["data"]["eligible"]
    for other in (
        {**position, "route": "/detail"},
        {**position, "frame_path": '["actualPage"]'},
        {**position, "state": "#dialog"},
        {**position, "package_key": pilot["page"]["package_key"]},
        {**scope, "page_ref": pilot["page"]["page_ref"]},
    ):
        assert project_get(pilot, "entry", params=other).json()["data"] == {"eligible": False}
    for invalid in (
        {**scope, "route": "/"},
        {**position, "page_ref": menu["page_ref"]},
        {**position, "frame_path": "{}"},
        {**position, "frame_path": "[42]"},
        {key: value for key, value in position.items() if key != "release_id"},
    ):
        assert project_get(pilot, "entry", params=invalid).status_code == 422


def test_current_menu_requires_current_workspace_and_own_registration(pilot):
    pid = pilot["raw"]["project_id"]
    key = pilot["raw"]["graph_key"]
    web = pilot["web"]
    login = web.post("/api/v1/auth/session", json={"bootstrap_token": pilot["service"].bootstrap_token})
    assert login.is_success
    current = {"analysis_set_id": pilot["aid"]}
    menu = pilot["menu"]
    params = {**current, "package_key": menu["package_key"], "page_ref": menu["page_ref"]}
    entry = f"{pilot['prefix']}/entry"
    registry = pilot["path"].parent / "projects" / f"{pid}.json"
    assert web.get(entry, params=params).json()["data"] == {"eligible": False}
    row = {"graph_key": key, "menu": {**menu, "kind": "menu"}, "source_release_id": pilot["other_release"]["id"]}
    value = {"schema_version": 1, "project_id": pid, "menus": [row]}
    private_json(registry, value)
    empty = web.get(entry, params=params).json()["data"]
    assert empty == {"eligible": True, "graph_key": key, **current, "menu": menu}
    assert web.get(f"{pilot['prefix']}/{key}", params=current).json()["data"]["scenarios"] == []
    assert web.get(entry, params={**params, **pilot["scope"]}).status_code == 422
    assert web.get(entry, params={**params, "state": "#dialog"}).json()["data"] == {"eligible": False}
    row["source_release_id"] = pilot["scope"]["release_id"]
    private_json(registry, value)
    assert web.get(entry, params=params).json()["data"] == {**empty, **pilot["scope"]}
    assert web.get(entry, params=params, headers=pilot["limited"]).status_code == 403


def test_scenarios_filter_permissions_before_topology_and_shapes(pilot):
    detail_url = "example/scenarios/normal"
    full = project_get(pilot, detail_url).json()["data"]
    assert full["main_path"] == ["start", "secret_step", "after"]
    assert full["terminal_steps"] == ["after"]
    assert len(full["modules"][0]["prototype_refs"]) == 2
    pending = project_get(pilot, "example/scenarios/private_scenario").json()["data"]
    assert [edge["kind"] for edge in pending["transitions"]] == ["next", "check"]

    limited = project_get(pilot, detail_url, actor="limited").json()["data"]
    assert [step["key"] for step in limited["steps"]] == limited["main_path"] == ["start"]
    assert limited["transitions"] == limited["terminal_steps"] == []
    assert limited["modules"][0]["prototype_refs"] == [pilot["menu"]]
    assert limited["data_objects"] == [{"key": "amount", "label": "Example amount", "correlation_keys": []}]
    assert [row["key"] for row in limited["effects"]] == ["effect"]
    assert [gap["question"] for gap in limited["gaps"]] == ["Visible question"]
    assert [ref["key"] for ref in limited["evidence"]] == ["public"]
    assert "secret" not in json.dumps(limited)
    summary = project_get(pilot, "example", actor="limited").json()["data"]
    assert [row["key"] for row in summary["scenarios"]] == ["normal"]
    assert project_get(pilot, "example/scenarios/private_scenario", actor="limited").status_code == 404


def test_current_visibility_and_exact_evidence_membership(pilot):
    path, raw = pilot["path"], deepcopy(pilot["raw"])
    assert project_get(pilot, "example", actor="limited").is_success
    service = pilot["service"]
    public = raw["evidence"][0]
    with service.db() as s:
        target = s.get(Revision, public["section_revision_id"]).artifact_id
        s.get(Artifact, target).sensitivity = "confidential"
    assert project_get(pilot, "example", actor="limited").status_code == 404
    assert project_get(pilot, "example").is_success

    for wrong in (
        {"document_revision_id": raw["evidence"][1]["document_revision_id"]},
        {"content_sha256": "0" * 64},
    ):
        changed = deepcopy(raw)
        changed["evidence"][0].update(wrong)
        private_json(path, changed)
        assert project_get(pilot, "example").status_code == 404
    private_json(path, raw)
    assert project_get(pilot, "example").is_success


@pytest.fixture
def impact_sidecar(pilot):
    source = deepcopy(pilot["raw"])
    source["effects"][0]["operation"] = "update"
    private_json(pilot["path"], source)
    target = {**deepcopy(source), "graph_key": "affected-report", "menu": {**pilot["page"], "kind": "menu"}}
    target_path = pilot["path"].parent / "releases" / source["release_id"] / "affected-report.json"
    target_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_json(target_path, target)

    impact = {
        "key": "report-input",
        "scenario_key": "normal",
        "source_step_key": "start",
        "source_effect_keys": ["effect"],
        "target_graph_key": target["graph_key"],
        "target_scenario_key": "normal",
        "target_label": target["menu"]["label"],
        "kind": "report_metric",
        "label": "Projected metric",
        "condition": "Eligible record",
        "basis": "Per account period",
        "timing": "Read freshness remains uncertain",
        "status": "needs_confirmation",
        "evidence_keys": ["report-rule"],
    }
    sidecar = {
        **{key: source[key] for key in ("schema_version", "project_id", "release_id", "manifest_sha256", "graph_key")},
        "source_graph_sha256": graph_source_sha256(BusinessGraphInput.model_validate(source)),
        "impacts": [impact],
        "evidence": [{**source["evidence"][0], "key": "report-rule", "claim": "Impact claim for a report metric"}],
        "gaps": [{"target_key": impact["key"], "question": "When is this report updated?",
                  "missing_evidence": "A matching source trigger and observable delay", "evidence_keys": ["report-rule"]}],
    }
    path = pilot["path"].parent / "impacts" / source["release_id"] / "example.json"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_json(path, sidecar)
    return source, target, target_path, sidecar, path


def test_impact_projection_and_precise_gap_respect_target_permission(pilot, impact_sidecar, monkeypatch):
    source, target, _, sidecar, path = impact_sidecar
    detail_route = "example/scenarios/normal"

    def scene(actor):
        response = project_get(pilot, detail_route, actor=actor)
        assert response.is_success
        return response.json()["data"]

    def impact_gaps(actor):
        response = project_get(pilot, "gaps/overview", actor=actor)
        assert response.is_success
        return [gap for module in response.json()["data"]["modules"] for gap in module["gaps"]
                if gap["target_kind"] == "impact"]

    full = scene("full")
    assert full["impacts"] == sidecar["impacts"]
    assert "report-rule" in {ref["key"] for ref in full["evidence"]}
    assert any(gap["target_key"] == "report-input" for gap in full["gaps"])
    gaps = impact_gaps("full")
    assert len(gaps) == 1
    assert gaps[0]["locations"] == [{"scenario_key": "normal", "scenario_label": "scene normal",
                                      "impact_key": "report-input"}]
    assert gaps[0]["evidence"][0]["key"] == "report-rule"
    assert scene("limited")["impacts"] == impact_gaps("limited") == []
    assert "Projected metric" not in json.dumps(scene("limited"))

    service = pilot["service"]
    packages = InteractiveKnowledgeService(service).catalog(
        pilot["owner"], source["project_id"], release_id=source["release_id"],
    )["packages"]
    artifact_id = next(row["id"] for row in packages if row["package_key"] == target["menu"]["package_key"])
    with service.db() as session:
        session.get(Artifact, artifact_id).sensitivity = "internal"
    assert scene("limited")["impacts"] == sidecar["impacts"]
    changed = deepcopy(sidecar)
    changed["impacts"][0]["target_scenario_key"] = "private_scenario"
    private_json(path, changed)
    assert scene("full")["impacts"] == changed["impacts"]
    assert scene("limited")["impacts"] == impact_gaps("limited") == []
    assert "report-rule" not in {ref["key"] for ref in scene("limited")["evidence"]}

    def no_target_if_source_hidden(directory, project, release, graph_key=None):
        assert graph_key != "affected-report"
        return original_load(directory, project, release, graph_key)

    original_load = business_graphs.load_saved_graph
    for restricted_anchor in (
        {"source_effect_keys": ["secret_effect"]},
        {"kind": "handoff", "source_step_key": "after", "source_effect_keys": []},
    ):
        changed = {**sidecar, "impacts": [{**sidecar["impacts"][0], **restricted_anchor}]}
        private_json(path, changed)
        assert scene("full")["impacts"] == changed["impacts"]
        with monkeypatch.context() as restricted:
            restricted.setattr(business_graphs, "load_saved_graph", no_target_if_source_hidden)
            restricted.setattr(business_graph_overview, "load_saved_graph", no_target_if_source_hidden)
            assert scene("limited")["impacts"] == impact_gaps("limited") == []


def test_impact_sidecar_does_not_fall_back_when_target_or_source_evidence_changes(pilot, impact_sidecar):
    source, target, target_path, sidecar, path = impact_sidecar
    detail_route = "example/scenarios/normal"
    target_route = "affected-report/scenarios/normal"
    assert project_get(pilot, detail_route).json()["data"]["impacts"]
    target_path.unlink()
    newer = pilot["other_release"]
    other_scope = target_path.parents[1] / newer["id"] / target_path.name
    other_scope.parent.mkdir(mode=0o700, exist_ok=True)
    private_json(other_scope, {**target, "release_id": newer["id"], "manifest_sha256": newer["manifest_sha256"]})
    assert project_get(pilot, target_route, params={"release_id": newer["id"]}).is_success
    assert project_get(pilot, detail_route).json()["data"]["impacts"] == []
    private_json(target_path, target)

    for changed in (
        {**sidecar, "source_graph_sha256": "0" * 64},
        {**sidecar, "release_id": newer["id"]},
        {**sidecar, "manifest_sha256": "0" * 64},
        {**sidecar, "evidence": [{**sidecar["evidence"][0], "content_sha256": "0" * 64}]},
        {**sidecar, "impacts": [{**sidecar["impacts"][0], "target_label": "Different report"}]},
        {**sidecar, "gaps": []},
        {**sidecar, "impacts": [{**sidecar["impacts"][0], "source_effect_keys": []}]},
        {**sidecar, "impacts": [{**sidecar["impacts"][0], "source_step_key": "wait"}]},
    ):
        private_json(path, changed)
        content = project_get(pilot, detail_route).json()["data"]
        assert content["impacts"] == []
        assert content["main_path"] == source["scenarios"][0]["main_path"]
        assert all(gap["target_key"] != "report-input" for gap in content["gaps"])


def test_registered_menu_fallback_never_uses_an_unreadable_graph_label(pilot):
    raw = deepcopy(pilot["raw"])
    raw["evidence_keys"] = ["private"]
    raw["menu"]["label"] = "Restricted graph title"
    private_json(pilot["path"], raw)
    private_json(pilot["path"].parent / "projects" / f'{raw["project_id"]}.json', {
        "schema_version": 1, "project_id": raw["project_id"],
        "menus": [{"graph_key": "example", "menu": {**raw["menu"], "label": "Registered menu", "page_ref": "0" * 64}}],
    })

    summary = project_get(pilot, "example", actor="limited").json()["data"]
    assert summary["title"] == summary["menu"]["label"] == "Registered menu"
    assert summary["menu"]["page_ref"] == raw["menu"]["page_ref"] and summary["scenarios"] == []
    overview = project_get(pilot, "gaps/overview", actor="limited")
    assert "Restricted graph title" not in overview.text
    row = overview.json()["data"]["modules"][0]
    assert row["module_label"] == "Registered menu" and not row["has_graph"]
    assert project_get(pilot, "example/scenarios/normal", actor="limited").status_code == 404


def test_gap_overview_projects_menu_graph_and_evidence_before_counts(pilot):
    raw = deepcopy(pilot["raw"])
    shared_gap = {"target_key": "example", "question": "Common question", "missing_evidence": "Missing details",
                  "evidence_keys": ["public"]}
    raw["gaps"].extend([
        shared_gap, shared_gap,
        {**shared_gap, "target_key": "secret_boundary", "question": "Boundary question"},
        {**shared_gap, "target_key": "effect", "question": "Effect question"},
        {**shared_gap, "target_key": "amount", "question": "Data object question"},
    ])
    private_json(pilot["path"], raw)
    pid, rid = raw["project_id"], raw["release_id"]
    private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [
            {"graph_key": "example", "menu": raw["menu"], "source_release_id": rid},
            {"graph_key": "missing-chart", "menu": {**pilot["page"], "kind": "menu"}},
        ],
    })
    full_response = project_get(pilot, "gaps/overview")
    assert full_response.headers["cache-control"] == "no-store"
    full = full_response.json()["data"]
    assert (full["module_count"], full["available_count"], full["gap_count"]) == (2, 1, 7)
    module, empty = full["modules"]
    assert module["release_id"] == rid and module["release_no"] == full["release_no"]
    assert not empty["has_graph"] and empty["scenarios"] == empty["gaps"] == [] and "release_id" not in empty
    gaps = {record["question"]: record for record in module["gaps"]}
    assert [row["scenario_key"] for row in gaps["Common question"]["locations"]] == ["normal", "private_scenario"]
    assert len(gaps["Common question"]["evidence"]) == 1
    assert gaps["Boundary question"]["locations"][0]["edge_key"] == "secret_boundary"
    assert gaps["Effect question"]["locations"][0]["step_key"] == "start"
    assert gaps["Effect question"]["locations"][0]["effect_key"] == "effect"
    assert gaps["Data object question"]["target_kind"] == "data_object"

    limited = project_get(pilot, "gaps/overview", actor="limited").json()["data"]
    assert (limited["module_count"], limited["available_count"], limited["gap_count"]) == (1, 1, 4)
    projected = {gap["question"]: gap for gap in limited["modules"][0]["gaps"]}
    assert set(projected) == {"Visible question", "Common question", "Effect question", "Data object question"}
    assert projected["Common question"]["locations"] == [{"scenario_key": "normal", "scenario_label": "scene normal"}]
    assert projected["Common question"]["key"] == gaps["Common question"]["key"]
    source = projected["Common question"]["evidence"][0]
    assert (source["document_revision_id"], source["section_revision_id"]) == (
        raw["evidence"][0]["document_revision_id"], raw["evidence"][0]["section_revision_id"],
    )
    assert "secret" not in json.dumps(limited)
    for actor, overview in [("full", full), ("limited", limited)]:
        compact = project_get(pilot, "gaps/overview", actor=actor,
                              params={**pilot["scope"], "summary": True}).json()["data"]
        assert compact["gap_count"] == overview["gap_count"]
        assert compact["closed_gap_count"] == overview["closed_gap_count"]
        assert compact["module_count"] == overview["module_count"]
        assert [row["open_gap_count"] for row in compact["modules"]] == [
            sum(gap["status"] != "已核实" for gap in row["gaps"]) for row in overview["modules"]
        ]
        assert all(not row["gaps"] for row in compact["modules"])

    web = pilot["web"]
    assert web.post("/api/v1/auth/session", json={"bootstrap_token": pilot["service"].bootstrap_token}).is_success
    endpoint = f"{pilot['prefix']}/gaps/overview"
    current = web.get(endpoint, params={"analysis_set_id": pilot["aid"]}).json()["data"]
    assert current["analysis_set_id"] == pilot["aid"] and "release_id" not in current
    assert current["modules"] == full["modules"]
    valid = {"analysis_set_id": pilot["aid"], "release_id": rid}
    assert web.get(endpoint, params=valid).status_code == 422
    assert web.get(endpoint, params={"release_id": str(uuid4())}).status_code == 404
    other = endpoint.replace(pid, pilot["other"])
    assert web.get(other, params=pilot["scope"], headers=pilot["full"]).status_code in {403, 404}


def test_gap_overview_loads_release_and_package_and_evidence_once(pilot, monkeypatch):
    pid, aid, owner, service = pilot["raw"]["project_id"], pilot["aid"], pilot["owner"], pilot["service"]
    from vks_api.materials import MaterialService

    manager = MaterialService(service)
    archive = BytesIO()
    with ZipFile(archive, "w") as package:
        for index in range(87):
            package.writestr(f"menu-{index}.html", f"<title>Menu {index}</title>")
    material = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", archive.getvalue(), filename="bulk.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [material])
    release = manager.checkpoint(owner, pid, aid, "Gap overview batch", str(uuid4()))
    previews = PrototypePreviews(service)
    with ReadingService(service).db() as session:
        analysis, saved = previews.reader.reading.baseline(session, owner, pid, release_id=release["id"])
        choices, _ = previews.reader.reading.selections(session, analysis, saved)
        pages = list(previews._html_pages(session, owner, pid, choices, package_key=material["package_id"]))

    registry = []
    for index, page in enumerate(pages):
        menu = {"kind": "menu", "label": page.page["label"], "page_ref": page.page["page_ref"],
                "package_key": material["package_id"]}
        key = f"batch-{index}"
        registry.append({"graph_key": key, "menu": menu, "source_release_id": release["id"]})
        path = pilot["path"].parent / "releases" / release["id"] / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {**pilot["raw"], "graph_key": key, "menu": menu, "release_id": release["id"],
               "manifest_sha256": release["manifest_sha256"]}
        private_json(path, row)
    assert len(registry) == 87
    private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid, "menus": registry,
    })

    visits = Counter()
    for cls, method in ((ReadingService, "baseline"), (ReadingService, "selections"),
                        (BusinessGraphService, "_project_evidence"), (PrototypePreviews, "_html_pages")):
        original = getattr(cls, method)

        def seen(self, *args, original=original, method=method, **kwargs):
            visits[method] += 1
            return original(self, *args, **kwargs)

        monkeypatch.setattr(cls, method, seen)
    reply = project_get(pilot, "gaps/overview", params={"release_id": release["id"]})
    assert reply.is_success, reply.text
    overview = reply.json()["data"]
    assert overview["module_count"] == overview["available_count"] == len(registry)
    assert visits == {"baseline": 1, "selections": 1, "_project_evidence": 1, "_html_pages": 1}


def test_no_cross_project_or_release_fallback_and_secure_file(pilot, monkeypatch):
    release = pilot["other_release"]["id"]
    scope = {"release_id": release}
    assert project_get(pilot, "example", params=scope).status_code == 404
    path = pilot["path"].with_name(f"{release}.json")
    private_json(path, pilot["raw"])
    assert project_get(pilot, "example", params=scope).status_code == 404
    assert project_get(pilot, "example", params={"release_id": str(uuid4())}).status_code == 404
    url = pilot["prefix"].replace(pilot["raw"]["project_id"], pilot["other"])
    denied = pilot["web"].get(url + "/example", params=pilot["scope"], headers=pilot["full"])
    assert denied.status_code in (403, 404)

    moved = pilot["path"].with_name("pilot-store.json")
    pilot["path"].rename(moved)
    pilot["path"].symlink_to(moved)
    assert project_get(pilot, "example").status_code == 404
    pilot["path"].unlink()
    write_private_file(pilot["path"], b'{"schema_version":1,"schema_version":1}')
    assert project_get(pilot, "example").status_code == 404
    assert project_get(pilot, "example", params={}).status_code == 422

    isolated = pilot["service"].data_dir / "explicit-graph-root"
    monkeypatch.setenv("VKS_BUSINESS_GRAPH_DIR", str(isolated))
    explicit = BusinessGraphService(pilot["service"])
    private_json(isolated / pilot["path"].name, pilot["raw"])
    result = explicit.summary(pilot["owner"], pilot["raw"]["project_id"], pilot["scope"]["release_id"], "example")
    assert result.graph_key == "example"


def graph_model_response(body, *, invalid_passage=False, insufficient=False):
    sources = json.loads(body["input"][1]["content"])["sources"]
    source = next((row for row in sources if "Public sample" in row["section_title"]), sources[0])
    passage_key = "source-unknown" if invalid_passage else source["passages"][0]["key"]
    value = {
        "status": "ready",
        "modules": [{"key": "module-menu", "label": "Do not trust a model menu title", "kind": "menu"}],
        "scenarios": [{
            "key": "generated-main", "label": "Generated preview", "applicability": "Visible chapter",
            "start_step": "start", "path": [], "branches": [],
        }],
        "steps": [{
            "key": "start", "module_key": "module-menu", "label": "Read the public sample",
            "action": "Consult the sample chapter", "evidence_keys": [passage_key],
        }],
        "data_objects": [], "effects": [], "gaps": [],
    }
    if insufficient:
        value.update(status="insufficient")
        for key in ("modules", "scenarios", "steps"):
            value[key] = []
    return {
        "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 200},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]}],
    }


def configure_graph_model(pilot):
    service, web = pilot["service"], pilot["web"]
    pid = pilot["raw"]["project_id"]
    login = web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token})
    assert login.is_success
    with service.db() as s:
        s.add(ModelPolicy(project_id=pid, settings=PolicyInput(
            enabled=True, allow_external=True, allow_source=True, model_id="gpt-4.1-mini",
        ).model_dump()))
    return {"X-CSRF-Token": login.json()["data"]["csrf_token"]}


def test_generation_preview_then_replaces_compare_and_swap(pilot, monkeypatch):
    headers = configure_graph_model(pilot)
    web, scope = pilot["web"], pilot["scope"]
    endpoint = f"{pilot['prefix']}/example/generation"
    generation_state = web.get(endpoint, params=scope).json()["data"]
    assert generation_state["can_generate"] and generation_state["has_existing_graph"]
    assert generation_state["release_id"] == scope["release_id"]
    denied = web.get(endpoint, params=scope, headers=pilot["limited"])
    assert not denied.json()["data"]["can_generate"]
    assert web.post(endpoint, json=scope, headers=pilot["limited"]).status_code == 403
    original = pilot["path"].read_bytes()
    pid = pilot["raw"]["project_id"]
    private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": {**pilot["menu"], "kind": "menu"},
                   "source_release_id": scope["release_id"]}],
    })

    def model(_config, body):
        assert body["text"]["format"]["name"] == "business_graph_proposal"
        content = json.loads(body["input"][1]["content"])
        assert content["menu_label"] == pilot["menu"]["label"]
        assert all("Private sample" not in row["section_title"] for row in content["sources"])
        schema = body["text"]["format"]["schema"]
        keys = [passage["key"] for row in content["sources"] for passage in row["passages"]]
        assert schema["$defs"]["EvidencePassageKey"]["enum"] == keys
        assert "evidence" not in schema["properties"]
        assert set(schema["$defs"]["ModelGraphScenario"]["properties"]) == {
            "key", "label", "applicability", "start_step", "path", "branches",
        }
        assert schema["$defs"]["GraphStep"]["properties"]["evidence_keys"]["items"] == {
            "$ref": "#/$defs/EvidencePassageKey",
        }
        return graph_model_response(body)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    current = {"analysis_set_id": pilot["aid"]}
    first = web.post(endpoint, json=scope, headers=headers)
    second = web.post(endpoint, json=scope, headers=headers)
    assert first.status_code == second.status_code == 200
    preview = first.json()["data"]
    assert preview["release_id"] == scope["release_id"]
    assert preview["has_existing_graph"]
    assert preview["scenarios"][0]["main_path"] == ["Read the public sample"]
    assert preview["detail"][0]["modules"][0]["prototype_refs"] == [pilot["menu"]]
    evidence = preview["detail"][0]["evidence"][0]
    assert evidence["document_revision_id"] == pilot["raw"]["evidence"][0]["document_revision_id"]
    assert evidence["section_revision_id"] == pilot["raw"]["evidence"][0]["section_revision_id"]
    graph_endpoint = f"{pilot['prefix']}/example"
    assert web.get(graph_endpoint, params=scope).json()["data"]["title"] == pilot["raw"]["title"]
    draft_confirm = {**scope, "preview_id": preview["preview_id"]}
    confirm = f"{endpoint}/confirm"
    assert web.post(confirm, json={**current, "preview_id": preview["preview_id"]}, headers=headers).status_code == 404
    assert web.post(confirm, json=draft_confirm, headers=headers).status_code == 409
    saved = web.post(confirm, json={**draft_confirm, "replace_existing": True}, headers=headers)
    assert saved.status_code == 200
    assert saved.json()["data"]["release_id"] == scope["release_id"]
    assert web.post(confirm, json=draft_confirm, headers=headers).json()["data"] == saved.json()["data"]
    assert web.post(confirm, json={**scope, "preview_id": second.json()["data"]["preview_id"],
                                   "replace_existing": True}, headers=headers).status_code == 412
    assert pilot["path"].read_bytes() == original
    assert web.get(graph_endpoint, params=scope).json()["data"]["scenarios"][0]["label"] == "Generated preview"
    pilot["path"].unlink()
    assert project_get(pilot, "versions", params={}).json()["data"]["versions"] == [
        {"release_id": scope["release_id"], "release_no": generation_state["release_no"]},
    ]



def test_generation_appends_to_the_exact_saved_graph_without_replacing_its_scenes(pilot, monkeypatch):
    headers = configure_graph_model(pilot)
    web, scope = pilot["web"], pilot["scope"]
    graph = f"{pilot['prefix']}/example"
    endpoint = f"{graph}/generation"
    original = web.get(graph, params=scope).json()["data"]
    original_scene = web.get(f"{graph}/scenarios/normal", params=scope).json()["data"]
    calls = []

    def model(_config, body):
        content = json.loads(body["input"][1]["content"])
        assert "仅输出生成方向要求新增的业务场景" in body["input"][0]["content"]
        assert set(content) == {"menu_label", "instruction", "sources"}
        response = graph_model_response(body)
        output = response["output"][0]["content"][0]
        draft = json.loads(output["text"])
        # Exercise collisions in both the scene and step namespaces.
        draft["scenarios"][0]["key"] = "normal"
        if content["instruction"] == "duplicate":
            draft["scenarios"][0]["label"] = " ＳＣＥＮＥ normal "
        output["text"] = json.dumps(draft)
        calls.append(content["instruction"])
        return response

    monkeypatch.setattr(ai_gateway, "request_model", model)
    append = {**scope, "operation": "append", "instruction": "Add a scene"}
    assert web.post(endpoint, json={**append, "instruction": " "}, headers=headers).status_code == 422
    assert web.post(endpoint, json={"analysis_set_id": pilot["aid"], "operation": "append", "instruction": "new"},
                    headers=headers).status_code == 422
    assert not calls
    preview_response = web.post(endpoint, json=append, headers=headers)
    assert preview_response.is_success, preview_response.text
    stale_response = web.post(endpoint, json=append, headers=headers)
    assert stale_response.is_success
    duplicate = web.post(endpoint, json={**append, "instruction": "duplicate"}, headers=headers)
    assert duplicate.status_code == 409
    assert "同名场景" in duplicate.json()["error"]["message"]
    assert calls == ["Add a scene", "Add a scene", "duplicate"]
    preview = preview_response.json()["data"]
    assert preview["release_id"] == scope["release_id"]
    assert preview["scenarios"][:2] == [
        {**scene, "main_path": path} for scene, path in zip(
            original["scenarios"], [["step start", "step secret_step", "step after"], ["step start", "step wait"]],
            strict=True,
        )
    ]
    new_scene_key, = preview["added_scenario_keys"]
    assert new_scene_key != "normal"
    assert preview["detail"][-1]["steps"][0]["key"] != "start"
    assert web.get(graph, params=scope).json()["data"] == original

    confirm = {"release_id": scope["release_id"], "preview_id": preview["preview_id"]}
    saved = web.post(f"{endpoint}/confirm", json=confirm, headers=headers)
    assert saved.is_success, saved.text
    assert web.post(f"{endpoint}/confirm", json=confirm, headers=headers).json()["data"] == saved.json()["data"]
    assert web.post(f"{endpoint}/confirm", json={**confirm, "preview_id": stale_response.json()["data"]["preview_id"]},
                    headers=headers).status_code == 412
    result = web.get(graph, params=scope).json()["data"]
    assert result["default_scenario_key"] == "normal"
    assert result["scenarios"] == [*original["scenarios"], {"key": new_scene_key, "label": "Generated preview"}]
    assert web.get(f"{graph}/scenarios/normal", params=scope).json()["data"] == original_scene


@pytest.mark.parametrize("insufficient", [True, False])
def test_generation_rejects_insufficient_or_unverified_evidence(pilot, monkeypatch, insufficient):
    headers = configure_graph_model(pilot)
    endpoint = f"{pilot['prefix']}/example/generation"
    original = pilot["path"].read_bytes()
    monkeypatch.setattr(
        ai_gateway, "request_model",
        lambda _config, body: graph_model_response(body, insufficient=insufficient, invalid_passage=not insufficient),
    )
    reply = pilot["web"].post(endpoint, json=pilot["scope"], headers=headers)
    assert reply.status_code == 422 and reply.json()["error"]["code"] == "VKS_INVALID_EVIDENCE"
    if not insufficient:
        assert reply.json()["error"]["details"]["reason"] == "unknown_passage"
    assert pilot["path"].read_bytes() == original
    assert not (pilot["path"].parent / "generated").exists()
    with pilot["service"].db() as s:
        usage = s.scalar(select(ModelUsage).where(ModelUsage.project_id == pilot["raw"]["project_id"]))
        assert (usage.state, usage.input_tokens, usage.output_tokens) == ("failed", 100, 200)


def test_generation_checks_policy_on_save_and_all_sent_sources_on_read(pilot, monkeypatch):
    headers = configure_graph_model(pilot)
    web, service, scope = pilot["web"], pilot["service"], pilot["scope"]
    private_section = pilot["raw"]["evidence"][1]["section_revision_id"]
    with service.db() as s:
        private_artifact = s.get(Revision, private_section).artifact_id
        s.get(Artifact, private_artifact).sensitivity = "internal"

    def model(_config, body):
        payload = json.loads(body["input"][1]["content"])
        assert any("Private sample" in row["section_title"] for row in payload["sources"])
        return graph_model_response(body)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    endpoint = f"{pilot['prefix']}/example/generation"
    preview = web.post(endpoint, json=scope, headers=headers).json()["data"]
    assert preview["detail"][0]["evidence"][0]["key"].startswith("source-")
    assert "Public sample" in preview["detail"][0]["evidence"][0]["label"]
    confirm = {**scope, "preview_id": preview["preview_id"], "replace_existing": True}
    with service.db() as s:
        policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pilot["raw"]["project_id"]))
        policy.settings = {**policy.settings, "allow_source": False}
    assert web.post(f"{endpoint}/confirm", json=confirm, headers=headers).status_code == 412
    with service.db() as s:
        policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pilot["raw"]["project_id"]))
        policy.settings = {**policy.settings, "allow_source": True}
    assert web.post(f"{endpoint}/confirm", json=confirm, headers=headers).status_code == 200
    assert project_get(pilot, "example", actor="limited").json()["data"]["scenarios"][0]["label"] == "Generated preview"
    overview = project_get(pilot, "gaps/overview", actor="limited").json()["data"]
    assert overview["modules"][0]["scenarios"][0]["label"] == "Generated preview"
    with service.db() as s:
        s.get(Artifact, private_artifact).sensitivity = "confidential"
    restricted = project_get(pilot, "example", actor="limited").json()["data"]
    assert restricted["title"] == pilot["raw"]["title"]
    overview = project_get(pilot, "gaps/overview", actor="limited").json()["data"]
    assert overview["modules"][0]["scenarios"] == [{"key": "normal", "label": "scene normal"}]


def test_generation_compiles_main_path_branch_retry_and_original_passage(pilot, monkeypatch):
    headers = configure_graph_model(pilot)
    endpoint = f"{pilot['prefix']}/example/generation"
    selected_passage = []

    def model(_config, body):
        response = graph_model_response(body)
        output = response["output"][0]["content"][0]
        graph = json.loads(output["text"])
        first = graph["steps"][0]
        evidence = first["evidence_keys"]
        sources = json.loads(body["input"][1]["content"])["sources"]
        selected_passage.append(next(
            passage["text"] for source in sources for passage in source["passages"]
            if passage["key"] == evidence[0]
        ))
        graph["steps"].extend(
            {**first, "key": key, "label": label}
            for key, label in (("verify-card", "核对月卡"), ("complete", "完成办理"), ("wait", "等待确认"))
        )
        verified = {"condition": "已核对", "outcome": "继续", "evidence_keys": evidence}
        graph["scenarios"][0].update(
            path=[
                {**verified, "key": "enter-verify", "kind": "next", "to_step": "verify-card"},
                {**verified, "key": "enter-complete", "kind": "async", "to_step": "complete"},
            ],
            branches=[
                {**verified, "key": "to-wait", "kind": "conditional", "from_step": "verify-card", "to_step": "wait"},
                {**verified, "key": "try-again", "kind": "retry", "from_step": "wait", "to_step": "verify-card"},
            ],
        )
        output["text"] = json.dumps(graph)
        return response

    monkeypatch.setattr(ai_gateway, "request_model", model)
    response = pilot["web"].post(
        endpoint, json={**pilot["scope"], "instruction": "只梳理月卡开通"}, headers=headers,
    )
    assert response.status_code == 200, response.json()
    scene = response.json()["data"]["detail"][0]
    assert scene["main_path"] == ["start", "verify-card", "complete"]
    assert scene["terminal_steps"] == ["complete", "wait"]
    assert [(edge["from_step"], edge["to_step"], edge["kind"]) for edge in scene["transitions"]] == [
        ("start", "verify-card", "next"),
        ("verify-card", "complete", "async"),
        ("verify-card", "wait", "conditional"),
        ("wait", "verify-card", "retry"),
    ]
    assert [ref["claim"] for ref in scene["evidence"]] == selected_passage


def test_registered_menu_maps_current_prototype_to_saved_reference(pilot, monkeypatch):
    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    pid, aid, menu = pilot["raw"]["project_id"], pilot["aid"], pilot["menu"]
    from vks_api.materials import MaterialService

    manager = MaterialService(service)
    updated = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<title>Menu sample</title><p>Updated</p>",
        package_id=menu["package_key"],
    )
    test_materials.activate(service, owner, manager, pid, aid, [updated])
    pages = PrototypePreviews(service).studio_pages(owner, pid, aid, None, menu["package_key"], None, "/", [], 0, 1)
    current_menu = {**menu, "page_ref": pages["items"][0]["page_ref"]}
    assert current_menu["page_ref"] != menu["page_ref"]
    registry = pilot["path"].parent / "projects" / f"{pid}.json"
    rows = {"schema_version": 1, "project_id": pid,
            "menus": [{"graph_key": "new-menu-graph", "menu": {**current_menu, "kind": "menu"}}]}
    private_json(registry, rows)
    headers = configure_graph_model(pilot)
    key = "new-menu-graph"
    scope = {"analysis_set_id": aid}
    current_params = {**scope, "package_key": menu["package_key"], "page_ref": current_menu["page_ref"]}
    entry = f"{pilot['prefix']}/entry"
    assert web.get(entry, params=current_params).json()["data"]["graph_key"] == key
    endpoint = f"{pilot['prefix']}/{key}/generation"
    target = web.get(endpoint, params=scope).json()["data"]
    assert target["can_generate"] and not target["has_existing_graph"], target
    monkeypatch.setattr(ai_gateway, "request_model", lambda _config, body: graph_model_response(body))
    proposal = web.post(endpoint, json=scope, headers=headers)
    assert proposal.status_code == 200
    preview = proposal.json()["data"]
    assert preview["detail"][0]["modules"][0]["prototype_refs"] == [menu]
    saved = web.post(f"{endpoint}/confirm", json={**scope, "preview_id": preview["preview_id"]}, headers=headers)
    assert saved.status_code == 200
    rid = saved.json()["data"]["release_id"]
    assert web.get(entry, params=current_params).json()["data"]["release_id"] == rid
    release_params = {"release_id": rid, "package_key": menu["package_key"], "page_ref": menu["page_ref"]}
    assert web.get(entry, params=release_params, headers=pilot["limited"]).json()["data"]["graph_key"] == key
    assert web.get(entry, params={**release_params, "page_ref": current_menu["page_ref"]}).json()["data"] == {
        "eligible": False
    }

    old_release = pilot["scope"]["release_id"]
    keyed = pilot["path"].parent / "releases" / old_release / f"{key}.json"
    keyed.parent.mkdir(parents=True, exist_ok=True)
    private_json(keyed, {**pilot["raw"], "graph_key": key})
    rows["menus"][0].update(source_release_id=old_release, source_page_ref=menu["page_ref"])
    private_json(registry, rows)
    assert web.get(entry, params={**release_params, "release_id": old_release}).json()["data"]["graph_key"] == key
    assert rid != old_release
    assert web.get(entry, params=current_params).json()["data"]["release_id"] == rid
    current_items = web.get(f"{pilot['prefix']}/gaps/overview", params=scope).json()["data"]["modules"]
    assert current_items[0]["release_id"] == rid
    assert current_items[0]["menu"] == current_menu

    newer = manager.checkpoint(owner, pid, aid, "New curated baseline", str(uuid4()))
    curated = {
        **pilot["raw"], "graph_key": key, "menu": {**current_menu, "kind": "menu"},
        "release_id": newer["id"], "manifest_sha256": newer["manifest_sha256"],
    }
    newer_path = pilot["path"].parent / "releases" / newer["id"] / f"{key}.json"
    newer_path.parent.mkdir(parents=True, exist_ok=True)
    private_json(newer_path, curated)
    rows["menus"][0].update(source_release_id=newer["id"], source_page_ref=current_menu["page_ref"])
    private_json(registry, rows)
    assert web.get(entry, params=current_params).json()["data"]["release_id"] == newer["id"]


@pytest.mark.parametrize("problem", ["reserved", "scope", "gap", "duplicated-main", "no-correlation-source", "menu"])
def test_malformed_graph_cannot_be_projected(pilot, problem):
    raw = deepcopy(pilot["raw"])
    if problem == "reserved":
        raw["graph_key"] = "entry"
    elif problem == "scope":
        raw["scenarios"][0]["evidence_keys"] = []
    elif problem == "gap":
        raw["data_objects"][0]["key"] = "normal"
        raw["effects"][0]["object_key"] = raw["effects"][1]["object_key"] = "normal"
    elif problem == "duplicated-main":
        raw["transitions"].append({**raw["transitions"][0], "key": "parallel"})
        raw["scenarios"][0]["transition_keys"].append("parallel")
    elif problem == "no-correlation-source":
        raw["data_objects"][0].pop("evidence_keys")
    elif problem == "menu":
        raw["menu"]["kind"] = "service"
    with pytest.raises(ValidationError):
        BusinessGraphInput.model_validate(raw)


@pytest.mark.parametrize("restart", [False, True])
def test_background_graph_checkpoint_survives_newer_adoption(pilot, monkeypatch, restart):
    from vks_api.business_graph_generation import GraphGenerator
    from vks_api.jobs import execute_job, reconcile
    from vks_api.models import Job

    headers = configure_graph_model(pilot)
    service, web, scope = pilot["service"], pilot["web"], pilot["scope"]
    endpoint = f"{pilot['prefix']}/example/generation"
    requests = []

    def model(_config, body):
        requests.append(body)
        return graph_model_response(body)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    accepted = web.post(endpoint + "/jobs", json=scope, headers={**headers, "Idempotency-Key": "stale"})
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["data"]["job_id"]
    generate = GraphGenerator.generate

    def adopt_newer(generator, actor, pid, key, form, *, execution=None):
        preview = generate(generator, actor, pid, key, form, execution=execution)
        if execution:
            newer = web.post(endpoint, json=scope, headers=headers).json()["data"]
            adopted = web.post(endpoint + "/confirm", headers=headers, json={
                **scope, "preview_id": newer["preview_id"], "replace_existing": True,
            })
            assert adopted.status_code == 200, adopted.text
            if restart:
                with service.db() as db:
                    db.get(Job, job_id).lease_until = "2000-01-01T00:00:00Z"
        return preview

    monkeypatch.setattr(GraphGenerator, "generate", adopt_newer)
    execute_job(service, job_id)
    if restart:
        reconcile(service)
        recovered = web.get(f"/api/v1/jobs/{job_id}").json()["data"]
        assert recovered["state"] == "queued", str(recovered)
        execute_job(service, job_id)
    task = web.get(f"/api/v1/jobs/{job_id}").json()["data"]
    assert task["state"] == "succeeded" and task["result"]["preview_stale"], str(task)
    stale = web.get(f"{endpoint}/previews/{job_id}")
    assert stale.status_code == 200 and stale.json()["data"]["stale"]
    blocked = web.post(endpoint + "/confirm", headers=headers, json={
        **scope, "preview_id": job_id, "replace_existing": True,
    })
    assert blocked.status_code == 412 and blocked.json()["error"]["code"] == "VKS_VERSION_CONFLICT"
    assert len(requests) == 2


def test_background_graph_replays_accepted_job_and_retries_proven_not_sent(pilot, monkeypatch):
    from sqlalchemy import select

    from vks_api.ai_gateway import ModelNotSent, ModelUsage
    from vks_api.jobs import execute_job

    headers = configure_graph_model(pilot)
    service, web, scope = pilot["service"], pilot["web"], pilot["scope"]
    pid = pilot["raw"]["project_id"]
    endpoint = f"{pilot['prefix']}/example/generation/jobs"
    keyed = {**headers, "Idempotency-Key": "not-sent"}
    accepted = web.post(endpoint, json=scope, headers=keyed)
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["data"]["job_id"]
    with service.db() as db:
        policy = db.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
        policy.settings = dict(policy.settings, enabled=False)
    same = web.post(endpoint, json=scope, headers=keyed)
    assert same.status_code == 202 and same.json()["data"]["job_id"] == job_id
    wrong = web.post(endpoint, json={**scope, "instruction": "different"}, headers=keyed)
    assert wrong.status_code == 409 and wrong.json()["error"]["code"] == "VKS_IDEMPOTENCY_CONFLICT"
    assert web.post(endpoint, json=scope, headers={**headers, "Idempotency-Key": "new"}).status_code == 503
    with service.db() as db:
        policy = db.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
        policy.settings = dict(policy.settings, enabled=True)
    requests = []

    def model(_config, body):
        requests.append(body)
        if len(requests) == 1:
            raise ModelNotSent("VKS_DEPENDENCY_UNAVAILABLE", "fixture stopped before transport", 503)
        return graph_model_response(body)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    execute_job(service, job_id)
    assert web.get(f"/api/v1/jobs/{job_id}").json()["data"]["state"] == "failed"
    with service.db() as db:
        [usage] = list(db.scalars(select(ModelUsage).where(ModelUsage.project_id == pid)))
        assert (usage.state, usage.cost_micro) == ("not_sent", 0)
    retry = web.post(f"/api/v1/jobs/{job_id}/retry", headers=headers)
    assert retry.status_code == 202, retry.text
    execute_job(service, job_id)
    assert web.get(f"/api/v1/jobs/{job_id}").json()["data"]["state"] == "succeeded"
    assert len(requests) == 2


def test_graph_diagnosis_filters_before_counting_and_exporting(pilot):
    url = pilot["prefix"] + "/improvement-plan"
    body = {**pilot["scope"], "graph_key": "example"}
    response = pilot["web"].post(url, json=body, headers=pilot["limited"])
    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result["module_count"] == 1 and result["modules"][0]["counts"]["evidence_needed"] == 1
    assert not result["modules"][0]["complete"]
    for hidden in ("secret_step", "secret identifier", "private_scenario", "After-hidden", "Hidden service"):
        assert hidden not in response.text
    hidden = pilot["web"].post(url, json={**body, "scenario_key": "private_scenario"}, headers=pilot["limited"])
    assert hidden.status_code == 404


def test_canvas_and_node_respect_visible_paths(pilot):
    raw = deepcopy(pilot["raw"])
    start = next(step for step in raw["steps"] if step["key"] == "start")
    start.update(action="简介。" + "完整说明" * 60, knowledge=[
        {"kind": "rule", "text": "详细业务规则", "evidence_key": "public"},
    ])
    private_json(pilot["path"], raw)
    params = {**pilot["scope"], "canvas": True}
    path = "example/scenarios/normal"
    canvas = project_get(pilot, "example", params=params).json()["data"]["initial_scene"]
    assert canvas == project_get(pilot, path, params=params).json()["data"]
    assert all(not module["prototype_refs"] for module in canvas["modules"])
    assert "knowledge" not in canvas["steps"][0]
    assert len(canvas["steps"][0]["action"]) <= 121
    node = project_get(pilot, path + "/nodes/start").json()["data"]
    assert node["has_details"] and "knowledge" not in node["step"]
    assert node["step"]["action"] == start["action"]
    compact = project_get(pilot, path + "/nodes/start", params={**pilot["scope"], "compact": True}).json()["data"]
    assert compact["step"]["action"] == start["action"]
    assert "knowledge" not in compact["step"]
    detail = project_get(pilot, path + "/nodes/start", params={**pilot["scope"], "details": True}).json()["data"]
    assert detail["step"] == start
    assert not detail["module"]["prototype_refs"]
    assert len(node["module"]["prototype_refs"]) == 2
    assert [row["key"] for row in node["evidence"]] == ["public"]
    limited = project_get(pilot, path + "/nodes/start", actor="limited").json()["data"]
    assert limited["module"]["prototype_refs"] == [pilot["menu"]]
    for key in ("secret_step", "after", "missing"):
        assert project_get(pilot, path + "/nodes/" + key, actor="limited").status_code == 404


def test_read_layers_match_full_scene_and_directory_skips_gaps(pilot, monkeypatch):
    path = "example/scenarios/normal"
    for actor in ("limited", "full"):
        def part(**params):
            return project_get(pilot, path, actor=actor, params={**pilot["scope"], **params}).json()["data"]
        full = part()
        canvas = part(canvas=True)
        assert all(not canvas[key] for key in ("effects", "data_objects", "impacts", "gaps", "evidence"))
        assert canvas["main_path"] == full["main_path"]
        related = part(part="related")
        assert all(not related[key] for key in ("steps", "modules", "transitions", "gaps"))
        for key in ("effects", "data_objects", "impacts"):
            assert related[key] == full[key]
        gaps = part(part="gaps")
        assert gaps["gaps"] == full["gaps"]
        assert not any(gaps[key] for key in ("steps", "modules", "effects", "impacts", "evidence"))
        node = project_get(pilot, path + "/nodes/start", actor=actor).json()["data"]
        assert node["effects"] == [row for row in full["effects"] if row["step_key"] == "start"]
        assert node["data_objects"] == full["data_objects"]
    assert project_get(pilot, path, params={**pilot["scope"], "canvas": True, "part": "gaps"}).status_code == 422
    params = {**pilot["scope"], "summary": True}
    full = project_get(pilot, "gaps/overview", actor="limited", params=params).json()["data"]
    monkeypatch.setattr(business_graph_overview, "project_gaps", lambda *a, **kw: pytest.fail("unexpected gap read"))
    directory = project_get(pilot, "gaps/overview", actor="limited", params={**params, "directory": True}).json()["data"]
    assert "gap_count" not in directory
    assert directory["modules"] == [{k: v for k, v in row.items() if k != "open_gap_count"} for row in full["modules"]]


def test_compact_node_preserves_document_order_and_authorization(pilot):
    raw = deepcopy(pilot["raw"])
    start = next(step for step in raw["steps"] if step["key"] == "start")
    first = next(ref for ref in raw["evidence"] if ref["key"] == "public")
    raw["evidence"].append({**first, "key": "second-claim", "claim": "另一项依据"})
    start["evidence_keys"].append("second-claim")
    private_json(pilot["path"], raw)
    path = "example/scenarios/normal/nodes/"
    params = {**pilot["scope"], "compact": True}
    for actor in ("full", "limited"):
        data = project_get(pilot, path + "start", actor=actor, params=params).json()["data"]
        assert data["evidence_count"] == 2
        assert data["step"]["evidence_keys"] == ["public"]
        assert [ref["key"] for ref in data["evidence"]] == ["public"]
        assert list(data["document_ids"]) == [first["document_revision_id"]]
        all_refs = project_get(pilot, path + "start", actor=actor, params={**params, "details": True}).json()["data"]
        assert [ref["key"] for ref in all_refs["evidence"]] == ["public", "second-claim"]
    assert project_get(pilot, path + "secret_step", actor="limited", params=params).status_code == 404


def test_scene_display_is_scoped_and_deleting_preserves_shared_facts(pilot):
    from vks_api.business_graph_authoring import GraphPatch
    from vks_api.graph_maintenance import protect
    from vks_api.service import DomainError

    graph = BusinessGraphInput.model_validate(pilot["raw"])

    def edit(graph, kind, **kw):
        return GraphPatch(maintenance={"operation_id": uuid4(), "kind": kind, "scene": "normal", **kw}).apply(graph)

    edited = edit(graph, "text", step="start", label="短标题", action="短说明")
    assert graph.steps == edited.steps
    assert edited.shown(edited.scenarios[0], edited.steps[0]).label == "短标题"
    assert edited.shown(edited.scenarios[1], edited.steps[0]) == graph.steps[0]
    assert edit(edited, "restore", step="start") == graph
    with pytest.raises(DomainError):
        protect(edited, graph)
    with pytest.raises(DomainError):
        edit(edited, "delete")
    remaining = edit(edited, "delete", successor="private_scenario")
    assert remaining.scenarios == graph.scenarios[1:]
    assert remaining.default_scenario_key == "private_scenario"
    assert remaining.steps == [graph.steps[0], graph.steps[-1]]
    assert remaining.evidence == graph.evidence and remaining.effects == graph.effects
    with pytest.raises(DomainError):
        protect(remaining, graph.model_copy(update={"dismissed": remaining.dismissed}))
    with pytest.raises(DomainError):
        GraphPatch(maintenance={"operation_id": uuid4(), "kind": "delete", "scene": "private_scenario"}).apply(remaining)


@pytest.mark.parametrize("node", [True, False])
def test_scoped_generation_only_adopts_target(pilot, monkeypatch, node):
    headers = configure_graph_model(pilot)
    web, scope = pilot["web"], pilot["scope"]
    endpoint = f"{pilot['prefix']}/example/generation"
    calls = []

    def model(_config, body):
        response = graph_model_response(body)
        output = response["output"][0]["content"][0]
        draft = json.loads(output["text"])
        if not node:
            request = json.loads(body["input"][1]["content"])
            assert any("wait" in source.get("step_keys", []) for source in request["sources"])
            assert "优先章节位置" not in request["instruction"]
        draft["scenarios"][0]["key"] = "private_scenario"
        draft["steps"][0]["key"] = draft["scenarios"][0]["start_step"] = "wait"
        output["text"] = json.dumps(draft)
        calls.append(body)
        return response

    monkeypatch.setattr(ai_gateway, "request_model", model)
    form = {**scope, "operation": "append", "scene_key": "private_scenario", "instruction": "精简流程"}
    assert web.post(endpoint, json={**form, "node_key": "start"}, headers=headers).status_code == 409
    assert not calls
    if node:
        form["node_key"] = "wait"
    original = web.get(endpoint.removesuffix("/generation") + "/scenarios/normal", params=scope).json()["data"]
    result = web.post(endpoint, json=form, headers=headers)
    assert result.is_success, result.text
    preview = result.json()["data"]
    assert preview["adjusted"] and preview["added_scenario_keys"] == ["private_scenario"]
    assert len(calls) == 1
    save = web.post(endpoint + "/confirm", json={**scope, "preview_id": preview["preview_id"]}, headers=headers)
    assert save.is_success, save.text
    assert web.get(endpoint.removesuffix("/generation") + "/scenarios/normal", params=scope).json()["data"] == original


@pytest.mark.parametrize("pilot", [("\n".join(
    f"# Public sample {i}\n\nBilling sample number {i}." for i in range(202)
), "public.md")], indirect=True)
def test_large_append_checkpoint_and_confirm_keep_prior_graph(pilot, monkeypatch):
    from vks_api.business_graph_generation import StoredGraphProposal, encode_graph_archive
    from vks_api.graph_preview_jobs import GraphPreviewCheckpoint
    from vks_api.jobs import execute_job

    service, web, scope = pilot["service"], pilot["web"], pilot["scope"]
    raw = pilot["raw"]
    public = raw["evidence"][0]
    chapters = InteractiveKnowledgeService(service).document(
        pilot["owner"], raw["project_id"], public["document_revision_id"], **scope,
    )["sections"]
    with service.db() as s:
        for i in range(345):
            section = s.get(Revision, chapters[1 + i % 201]["revision_id"])
            raw["evidence"].append(dict(public, key=f"prior-{i}", section_revision_id=section.id,
                                        content_sha256=section.content_sha256, claim=f"{i}" + "计费" * 340))
    private_json(pilot["path"], raw)
    original = pilot["path"].read_bytes()
    assert len(original) < business_graphs.MAX_GRAPH_BYTES
    headers = configure_graph_model(pilot)
    endpoint = f"{pilot['prefix']}/example/generation"
    form = {**scope, "operation": "append", "instruction": "新增月卡类计费出账的场景"}
    calls = []

    def model(_config, body):
        calls.append(len(json.loads(body["input"][1]["content"])["sources"]))
        return graph_model_response(body)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    with monkeypatch.context() as change:
        change.setattr(business_graphs, "MAX_GRAPH_ARCHIVE_BYTES", business_graphs.MAX_GRAPH_BYTES)
        blocked = web.post(endpoint, json=form, headers=headers)
        assert blocked.status_code == 413 and "图谱归档" in blocked.json()["error"]["message"]
        assert not calls
    accepted = web.post(endpoint + "/jobs", json=form, headers={**headers, "Idempotency-Key": "large"})
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["data"]["job_id"]
    execute_job(service, job_id)
    task = web.get(f"/api/v1/jobs/{job_id}").json()["data"]
    assert task["state"] == "succeeded", task
    assert len(calls) == 1 and 0 < calls[0] <= 10
    with service.db() as s:
        proposal = StoredGraphProposal.model_validate(s.get(GraphPreviewCheckpoint, job_id).proposal)
    assert len(proposal.inputs) == 203
    assert proposal.graph.evidence[:347] == BusinessGraphInput.model_validate(raw).evidence
    assert len(encode_graph_archive(proposal)) > business_graphs.MAX_GRAPH_BYTES
    assert web.get(f"{endpoint}/previews/{job_id}").is_success
    saved = web.post(endpoint + "/confirm", json={**scope, "preview_id": job_id}, headers=headers)
    assert saved.is_success, saved.text
    current = web.get(f"{pilot['prefix']}/example", params=scope).json()["data"]
    assert len(current["scenarios"]) == 3 and current["default_scenario_key"] == "normal"
    assert pilot["path"].read_bytes() == original


def test_append_reuses_only_identical_evidence_and_remaps_new_references(pilot):
    from vks_api.business_graph_append import append_scenarios

    base = BusinessGraphInput.model_validate(pilot["raw"])
    draft = base.model_copy(deep=True)
    for scene in draft.scenarios:
        scene.label += " additional"
    source = base.evidence[0]
    draft.evidence.extend([
        source.model_copy(update={"key": "alias"}),
        source.model_copy(update={"key": "different", "claim": "A separate fact"}),
    ])
    draft.steps[0].evidence_keys = ["public", "alias", "different"]
    draft.gaps[0].evidence_keys = ["public", "alias"]
    merged, _ = append_scenarios(base, draft, uuid4())
    assert merged.evidence == [*base.evidence, draft.evidence[-1]]
    assert merged.steps[len(base.steps)].evidence_keys == ["public", "different"]
    assert merged.gaps[len(base.gaps)].evidence_keys == ["public"]
    assert merged.steps[:len(base.steps)] == base.steps


def test_append_capacity_checked_before_job_and_after_model(pilot, monkeypatch):
    from vks_api.business_graph_contracts import MAX_GRAPH_STEPS

    headers = configure_graph_model(pilot)
    web, scope = pilot["web"], pilot["scope"]
    endpoint = f"{pilot['prefix']}/example/generation"
    form = {**scope, "operation": "append", "instruction": "new"}
    raw = pilot["raw"]
    raw["steps"].extend(dict(raw["steps"][0], key=f"retained-{i}")
                        for i in range(MAX_GRAPH_STEPS - len(raw["steps"])))
    private_json(pilot["path"], raw)
    monkeypatch.setattr(ai_gateway, "request_model", lambda *_: pytest.fail("model called"))
    result = web.post(endpoint + "/jobs", json=form, headers={**headers, "Idempotency-Key": "full"})
    assert result.status_code == 413 and "步骤" in result.json()["error"]["message"]

    raw["steps"].pop()
    private_json(pilot["path"], raw)

    def model(_config, body):
        response = graph_model_response(body)
        output = response["output"][0]["content"][0]
        draft = json.loads(output["text"])
        draft["scenarios"].append(dict(draft["scenarios"][0], key="second", label="Second", start_step="next"))
        draft["steps"].append(dict(draft["steps"][0], key="next"))
        output["text"] = json.dumps(draft)
        return response

    monkeypatch.setattr(ai_gateway, "request_model", model)
    result = web.post(endpoint, json=form, headers=headers)
    assert result.status_code == 413, result.text
    assert "步骤" in result.json()["error"]["message"]
