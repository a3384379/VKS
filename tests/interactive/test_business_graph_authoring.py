"""Exercise direct authoring through the same endpoints read by Studio."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

from vks_api import ai_gateway

from tests.interactive import test_business_graphs
from tests.interactive.test_business_graphs import private_json

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
impact_sidecar = test_business_graphs.impact_sidecar
use_test_data_directory = test_business_graphs.use_test_data_directory


def writer(pilot, *, can_read_sources=True):
    scopes = ["knowledge:read", "knowledge:edit"]
    if can_read_sources:
        scopes.extend(("source:read", "trace:read"))
    token = pilot["service"].create_token(
        pilot["owner"], pilot["raw"]["project_id"], {"name": "author", "scopes": scopes},
    )
    return {"Authorization": f"Bearer {token['token']}"}


def authoring(pilot, headers, release_id):
    response = pilot["web"].get(
        f"{pilot['prefix']}/example/authoring", headers=headers, params={"release_id": release_id},
    )
    assert response.is_success, response.text
    return response.json()["data"]


def save(pilot, headers, context, graph):
    return pilot["web"].put(f"{pilot['prefix']}/example/authoring", headers=headers, json={
        "release_id": context["release_id"],
        "base_graph_version": context["graph_version"],
        "graph": graph,
    })


def test_publish_graph_on_new_saved_release_and_repeat_write(pilot, monkeypatch):
    def model_must_not_run(*args, **kwargs):
        raise AssertionError("Direct graph authoring cannot invoke the configured model")

    monkeypatch.setattr(ai_gateway, "request_model", model_must_not_run)
    original = pilot["path"].read_bytes()
    first_release, release = pilot["scope"]["release_id"], pilot["other_release"]
    pid = pilot["raw"]["project_id"]
    registry = pilot["path"].parent / "projects" / f"{pid}.json"
    private_json(registry, {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": pilot["raw"]["menu"], "source_release_id": first_release}],
    })
    headers = writer(pilot)
    context = authoring(pilot, headers, release["id"])
    assert context["graph"] is None
    assert context["menu"] == pilot["raw"]["menu"]
    draft = {
        **pilot["raw"], "release_id": release["id"], "manifest_sha256": release["manifest_sha256"],
        "title": "Authored business graph",
    }
    original_summary = pilot["web"].get(f"{pilot['prefix']}/example", params=pilot["scope"], headers=pilot["full"])
    assert original_summary.json()["data"]["title"] == pilot["raw"]["title"]

    response = save(pilot, headers, context, draft)
    assert response.is_success, response.text
    current = response.json()["data"]
    assert current["graph_version"] != context["graph_version"]
    assert current["graph"]["title"] == "Authored business graph"
    assert save(pilot, headers, context, draft).json()["data"] == current
    assert authoring(pilot, headers, release["id"]) == current
    assert save(pilot, headers, context, {**draft, "title": "Stale edit"}).status_code == 412
    latest = pilot["web"].get(f"{pilot['prefix']}/example", params={"release_id": release["id"]}, headers=pilot["full"])
    assert latest.json()["data"]["title"] == "Authored business graph"
    current_entry = pilot["web"].get(f"{pilot['prefix']}/entry", headers=headers, params={
        "analysis_set_id": pilot["aid"], "package_key": pilot["menu"]["package_key"], "page_ref": pilot["menu"]["page_ref"],
    })
    assert current_entry.json()["data"]["release_id"] == release["id"]
    assert pilot["path"].read_bytes() == original
    old = pilot["web"].get(f"{pilot['prefix']}/example", params=pilot["scope"], headers=pilot["full"])
    assert old.json()["data"] == original_summary.json()["data"]


def test_only_one_concurrent_update_can_publish_and_history_is_kept(pilot):
    headers = writer(pilot)
    release_id = pilot["scope"]["release_id"]
    context = authoring(pilot, headers, release_id)
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(
            lambda title: save(pilot, headers, context, {**context["graph"], "title": title}),
            ("First edit", "Second edit"),
        ))
    assert sorted(reply.status_code for reply in attempts) == [200, 412]
    first = next(reply.json()["data"] for reply in attempts if reply.is_success)
    another = save(pilot, headers, first, {**first["graph"], "title": "Later edit"}).json()["data"]
    assert authoring(pilot, headers, release_id) == another
    history = pilot["path"].parent / "authored" / release_id / "example"
    assert {row.stem for row in history.iterdir()} == {first["graph_version"], another["graph_version"]}


def test_existing_and_new_evidence_and_reference_access(pilot, impact_sidecar):
    _, _, _, overlay, sidecar_path = impact_sidecar
    headers = writer(pilot)
    release_id = pilot["scope"]["release_id"]
    endpoint = f"{pilot['prefix']}/example/authoring"
    context = authoring(pilot, headers, release_id)
    assert context["graph"]["impacts"] == overlay["impacts"]
    assert pilot["web"].get(endpoint, params=pilot["scope"], headers=pilot["full"]).status_code == 403
    assert pilot["web"].get(
        endpoint, params=pilot["scope"], headers=writer(pilot, can_read_sources=False),
    ).status_code == 403

    with_wrong_source = deepcopy(context["graph"])
    with_wrong_source["evidence"][0]["content_sha256"] = "0" * 64
    assert save(pilot, headers, context, with_wrong_source).status_code == 422
    with_wrong_source["evidence"][0] = {
        **context["graph"]["evidence"][0],
        "document_revision_id": context["graph"]["evidence"][1]["document_revision_id"],
    }
    assert save(pilot, headers, context, with_wrong_source).status_code == 422
    with_wrong_prototype = deepcopy(context["graph"])
    with_wrong_prototype["modules"][0]["prototype_refs"][0]["page_ref"] = "0" * 64
    assert save(pilot, headers, context, with_wrong_prototype).status_code == 422
    with_wrong_target = deepcopy(context["graph"])
    with_wrong_target["impacts"][0]["target_scenario_key"] = "missing"
    assert save(pilot, headers, context, with_wrong_target).status_code == 422
    assert save(pilot, headers, context, {**context["graph"], "release_id": pilot["other_release"]["id"]}).status_code == 422
    assert authoring(pilot, headers, release_id) == context

    # A contribution to a graph must not be reverted by a stale sidecar.
    original_sidecar = sidecar_path.read_bytes()
    replacement = deepcopy(context["graph"])
    replacement["gaps"] = [row for row in replacement["gaps"] if row["target_key"] != "report-input"]
    replacement["evidence"] = [row for row in replacement["evidence"] if row["key"] != "report-rule"]
    replacement["impacts"] = []
    result = save(pilot, headers, context, replacement)
    assert result.is_success, result.text
    saved = authoring(pilot, headers, release_id)
    assert saved["graph"]["impacts"] == []
    assert save(pilot, headers, context, replacement).json()["data"] == saved
    assert sidecar_path.read_bytes() == original_sidecar
    scene = pilot["web"].get(f"{pilot['prefix']}/example/scenarios/normal", params=pilot["scope"], headers=pilot["full"])
    assert scene.json()["data"]["impacts"] == []


def test_patch_replay_keeps_unrelated_rows_and_cannot_overwrite_subsequent_edits(pilot):
    headers = writer(pilot)
    rid = pilot["raw"]["release_id"]
    base = authoring(pilot, headers, rid)
    step = base["graph"]["steps"][0]["key"]

    def patch(version, **changes):
        return pilot["web"].put(f"{pilot['prefix']}/example/authoring", headers=headers, json={
            "release_id": rid, "base_graph_version": version, "patch": changes,
        })

    version = base["graph_version"]
    assert patch(version, remove={"steps": [step]}).status_code == 422
    assert patch(version, remove={"steps": ["missing"]}).status_code == 422
    assert patch(version, upsert={"steps": {step: {"key": "renamed"}}}).status_code == 422
    changes = {"upsert": {"steps": {step: {"label": "Changed step"}}}}
    first = patch(version, **changes)
    assert first.is_success, first.text
    receipt = first.json()["data"]
    assert "graph" not in receipt
    assert patch(version, **changes).json()["data"] == receipt
    stored = authoring(pilot, headers, rid)
    expected = deepcopy(base["graph"])
    expected["steps"][0]["label"] = "Changed step"
    assert stored["graph"] == expected
    assert patch(version, title="Stale title").status_code == 412
    assert patch(receipt["graph_version"], title="Later title").is_success
    assert patch(version, **changes).status_code == 412
    assert authoring(pilot, headers, rid)["graph"]["title"] == "Later title"
