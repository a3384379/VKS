from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.interactive import test_business_graphs
from tests.interactive.test_business_graph_authoring import writer
from vks_api.app import create_app
from vks_api.business_graph_contracts import BusinessGraphInput
from vks_api.business_graph_generation import StoredGraphProposal, generated_graph_path
from vks_api.materials import MaterialService, StudioWorkspace
from vks_api.models import Analysis, Selection
from vks_api.versioning.models import GraphSelection, ProjectHead
from vks_api.versioning.service import VersionService

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory


@pytest.mark.parametrize("existing_workspace", [False, True])
def test_direct_bundle_import_captures_the_active_workspace(tmp_path, existing_workspace):
    app = create_app(tmp_path / "instance", enable_worker=False)
    service = app.state.service
    service.catalogue_writes = True
    with TestClient(app) as web:
        _, owner = service.login(service.bootstrap_token)
        pid = service.create_project(owner, {"key": "charge-demo", "name": "API import"}, "project")["id"]
        versions = VersionService(service)
        if existing_workspace:
            original_aid = MaterialService(service).open(owner, pid)["analysis_set_id"]
            original_head = versions.history(owner, pid)["items"][0]["commit_id"]
        else:
            with service.db() as session:
                assert session.get(StudioWorkspace, pid) is None
                assert session.get(ProjectHead, pid) is None

        token = service.create_token(owner, pid, {
            "name": "Headless importer",
            "scopes": ["source:import", "knowledge:read", "source:read", "trace:read"],
        })["token"]
        headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "import-without-studio"}
        endpoint = f"/api/v1/projects/{pid}/demo-import"
        submitted = web.post(endpoint, headers=headers)
        assert submitted.status_code == 202, submitted.text
        job = submitted.json()["data"]
        service.process_job(job["id"])
        completed = service.get_job(owner, job["id"])
        assert completed["state"] == "succeeded", completed
        aid = completed["result"]["analysis_set_id"]
        with service.db() as session:
            assert session.scalar(select(Selection.entity_id).where(Selection.analysis_set_id == aid).limit(1))
            assert session.get(Analysis, aid).state == "draft"
            workspace = session.get(StudioWorkspace, pid)
            assert workspace.analysis_set_id == (original_aid if existing_workspace else aid)

        history = web.get(f"/api/v5/projects/{pid}/history", headers=headers)
        assert history.is_success, history.text
        records = history.json()["data"]["items"]
        assert len(records) == 1
        if existing_workspace:
            assert records[0]["commit_id"] == original_head
        else:
            assert records[0]["item_kind"] == "commit"
            assert records[0]["workspace_generation"] == 1
            assert records[0]["kind"] == "job.succeeded"
            material = web.get(f"/api/v5/projects/{pid}/documents", headers=headers,
                               params={"commit_id": records[0]["commit_id"]})
            assert material.is_success and material.json()["data"], material.text
        replay = web.post(endpoint, headers=headers)
        assert replay.status_code == 202 and replay.json()["data"]["id"] == job["id"]
        service.process_job(job["id"])
        assert web.get(f"/api/v5/projects/{pid}/history", headers=headers).json()["data"]["items"] == records


@pytest.mark.parametrize("already_has_head", [False, True])
def test_first_named_version_freezes_legacy_graph_with_exact_source(pilot, already_has_head):
    service, actor, web = pilot["service"], pilot["owner"], pilot["web"]
    pid = pilot["raw"]["project_id"]
    legacy = pilot["scope"]["release_id"]
    registry = pilot["path"].parent / "projects" / f"{pid}.json"
    test_business_graphs.private_json(registry, {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": pilot["raw"]["menu"], "source_release_id": legacy}],
    })
    graph_bytes = pilot["path"].read_bytes()
    versions = VersionService(service)
    generation = 0
    if already_has_head:
        # Simulate a 5.0 installation which already created a head while that
        # deployment still ignored the old files. An explicitly named past
        # commit must keep its originally empty graph set.
        pilot["path"].unlink()
        older = versions.save_named(actor, pid, {"name": "Already saved"}, 0, "older")
        test_business_graphs.private_json(pilot["path"], pilot["raw"])
        graph_bytes = pilot["path"].read_bytes()
        generation = versions.context(actor, pid)["workspace_generation"]
        before = web.get(f"/api/v5/projects/{pid}/graphs", params={"release_id": older["release_id"]},
                         headers=writer(pilot))
        assert before.is_success and before.json()["data"]["items"] == []

    service.catalogue_writes = True
    saved = versions.save_named(actor, pid, {"name": "Archive old graph"}, generation, "named")
    assert versions.save_named(actor, pid, {"name": "Archive old graph"}, generation, "named") == saved
    assert pilot["path"].read_bytes() == graph_bytes
    with service.db() as session:
        selected = session.get(GraphSelection, (pid, legacy, "example"))
        assert selected is not None

    # A newer file or installation without the source side directory cannot
    # change what the named root reads.
    changed = deepcopy(pilot["raw"])
    changed["title"] = "Different legacy side file"
    test_business_graphs.private_json(pilot["path"], changed)
    base = f"/api/v5/projects/{pid}/graphs"
    fixed = web.get(base, params={"release_id": saved["release_id"]}, headers=writer(pilot))
    assert fixed.is_success, fixed.text
    graph, = fixed.json()["data"]["items"]
    assert graph["source_release_id"] == legacy
    assert graph["title"] == pilot["raw"]["title"]
    assert [scene["key"] for scene in graph["scenarios"]] == ["normal", "private_scenario"]
    pilot["path"].unlink()
    assert web.get(base, params={"release_id": saved["release_id"]}, headers=writer(pilot)).json()["data"] == fixed.json()["data"]
    limited = web.get(base, params={"release_id": saved["release_id"]}, headers=pilot["limited"])
    assert limited.is_success, limited.text
    public, = limited.json()["data"]["items"]
    scene, = public["scenarios"]
    assert scene["key"] == "normal"
    assert [step["key"] for step in scene["steps"]] == ["start"]
    assert len(scene["modules"][0]["prototype_refs"]) == 1


def test_named_graphs_preserve_release_variants_and_generated_fallback(pilot):
    service, actor, web = pilot["service"], pilot["owner"], pilot["web"]
    original = pilot["raw"]
    pid, legacy = original["project_id"], original["release_id"]
    other = pilot["other_release"]
    second = dict(original, release_id=other["id"], manifest_sha256=other["manifest_sha256"],
                  title="Same graph key, next saved release")
    second_path = pilot["path"].parent / f"{other['id']}.json"
    test_business_graphs.private_json(second_path, second)
    generated = BusinessGraphInput.model_validate(dict(original, title="Generated graph with private inputs"))
    proposal = StoredGraphProposal(
        preview_id=uuid4(), created_by=actor.id, analysis_set_id=None, graph=generated, inputs=generated.evidence,
        input_fingerprint="a" * 64, existing_version="b" * 64,
    )
    generated_path = generated_graph_path(pilot["path"].parent, legacy, original["graph_key"])
    generated_path.parent.mkdir(parents=True, mode=0o700)
    test_business_graphs.private_json(generated_path, proposal.model_dump(mode="json"))
    versions = VersionService(service)
    saved = versions.save_named(actor, pid, {"name": "Both source releases"}, 0, "both")
    for path in (pilot["path"], second_path, generated_path):
        path.unlink()

    endpoint = f"/api/v5/projects/{pid}/graphs"
    select_version = {"release_id": saved["release_id"]}
    full = web.get(endpoint, params=select_version, headers=pilot["full"])
    limited = web.get(endpoint, params=select_version, headers=pilot["limited"])
    assert full.is_success and limited.is_success, (full.text, limited.text)
    for response in (full, limited):
        items = response.json()["data"]["items"]
        assert {item["stable_id"] for item in items} == {f"{legacy}/example", f"{other['id']}/example"}
        assert {item["source_release_no"] for item in items} == {"v1", other["release_no"]}
    full_titles = {item["title"] for item in full.json()["data"]["items"]}
    limited_titles = {item["title"] for item in limited.json()["data"]["items"]}
    assert full_titles == {generated.title, second["title"]}
    assert limited_titles == {original["title"], second["title"]}
