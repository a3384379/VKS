"""Exercise graph file imports, permissions and atomic publication."""

from copy import deepcopy

from vks_api.business_graph_generation import GraphGenerator, active_graph_revisions_path
from vks_api.service import DomainError

from tests.interactive import test_business_graphs
from tests.interactive.test_business_graph_authoring import authoring, save, writer
from tests.interactive.test_business_graphs import private_json, project_get

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
impact_sidecar = test_business_graphs.impact_sidecar
use_test_data_directory = test_business_graphs.use_test_data_directory


def post(pilot, route, headers, form):
    return pilot["web"].post(f"{pilot['prefix']}/import/{route}", headers=headers, json=form)


def incoming(pilot, impact_sidecar):
    source, target, _, overlay, _ = impact_sidecar
    pid, old_release = source["project_id"], source["release_id"]
    registry = pilot["path"].parent / "projects" / f"{pid}.json"
    private_json(registry, {
        "schema_version": 1,
        "project_id": pid,
        "menus": [
            {"graph_key": row["graph_key"], "menu": row["menu"], "source_release_id": old_release}
            for row in (source, target)
        ],
    })
    new = pilot["other_release"]
    return {
        "release_id": new["id"],
        "graphs": [
            {
                **deepcopy(source), "title": "Menu from the file", "release_id": new["id"],
                "manifest_sha256": new["manifest_sha256"],
                "impacts": deepcopy(overlay["impacts"]),
                "evidence": [*deepcopy(source["evidence"]), *deepcopy(overlay["evidence"])],
                "gaps": [*deepcopy(source["gaps"]), *deepcopy(overlay["gaps"])],
            },
            {
                **deepcopy(target), "title": "Report from the file", "release_id": new["id"],
                "manifest_sha256": new["manifest_sha256"],
            },
        ],
    }


def test_import_publishes_cross_targets_together_and_preserves_previous_release(pilot, impact_sidecar):
    draft = incoming(pilot, impact_sidecar)
    headers = writer(pilot)
    index_path = active_graph_revisions_path(pilot["path"].parent, draft["release_id"])
    original = pilot["path"].read_bytes()
    proposed = post(pilot, "preview", headers, draft)
    assert proposed.is_success, proposed.text
    preview = proposed.json()["data"]
    assert preview["release_id"] == draft["release_id"]
    assert all(not entry["existing"] and entry["changed"] for entry in preview["graphs"])
    assert not index_path.exists()

    confirm = {**draft, "batch_digest": preview["batch_digest"]}
    stored = post(pilot, "confirm", headers, confirm)
    assert stored.is_success, stored.text
    assert stored.json()["data"]["saved_count"] == 2
    assert index_path.is_file()
    assert post(pilot, "confirm", headers, confirm).json()["data"]["saved_count"] == 0
    result = pilot["web"].get(
        f"{pilot['prefix']}/gaps/overview", params={"analysis_set_id": pilot["aid"]}, headers=headers,
    )
    assert result.is_success, result.text
    summary = result.json()["data"]
    assert {row["release_id"] for row in summary["modules"]} == {draft["release_id"]}
    result = project_get(pilot, "example/scenarios/normal", params={"release_id": draft["release_id"]}).json()["data"]
    assert [impact["target_graph_key"] for impact in result["impacts"]] == ["affected-report"]
    assert pilot["path"].read_bytes() == original

    # A later individual write uses the same active catalog, including the peer.
    source = authoring(pilot, headers, draft["release_id"])
    revised = save(pilot, headers, source, {**source["graph"], "title": "Single edit after import"})
    assert revised.is_success, revised.text
    assert authoring(pilot, headers, draft["release_id"])["graph"]["title"] == "Single edit after import"
    assert project_get(pilot, "affected-report", params={"release_id": draft["release_id"]}).json()["data"]["title"] == "Report from the file"


def test_invalid_file_stops_entire_import_and_returns_file_identity(pilot, impact_sidecar):
    draft = incoming(pilot, impact_sidecar)
    index_path = active_graph_revisions_path(pilot["path"].parent, draft["release_id"])
    headers = writer(pilot)
    assert post(pilot, "preview", pilot["full"], draft).status_code == 403
    assert post(pilot, "preview", writer(pilot, can_read_sources=False), draft).status_code in (403, 404, 422)
    assert post(pilot, "preview", headers, {**draft, "graphs": draft["graphs"][:1]}).status_code == 422
    wrong = deepcopy(draft)
    wrong["graphs"][1]["evidence"][0]["content_sha256"] = "0" * 64
    blocked = post(pilot, "preview", headers, wrong)
    assert blocked.status_code == 422
    assert blocked.json()["error"]["details"]["file_index"] == 1
    assert blocked.json()["error"]["details"]["graph_key"] == "affected-report"
    assert post(pilot, "preview", headers, {**draft, **pilot["scope"]}).status_code == 422
    assert post(pilot, "preview", headers, {**draft, "graphs": [draft["graphs"][0]] * 2}).status_code == 422
    assert not index_path.exists()


def test_preview_detects_stale_graph_or_file_before_writing_any_record(pilot, impact_sidecar):
    draft = incoming(pilot, impact_sidecar)
    headers = writer(pilot)
    preview = post(pilot, "preview", headers, draft).json()["data"]
    changed = deepcopy(draft)
    changed["graphs"][1]["title"] = "Changed file"
    assert post(pilot, "confirm", headers, {**changed, "batch_digest": preview["batch_digest"]}).status_code == 412
    index_path = active_graph_revisions_path(pilot["path"].parent, draft["release_id"])
    assert not index_path.exists()
    base = authoring(pilot, headers, draft["release_id"])
    no_impact = {**draft["graphs"][0], "title": "Concurrent graph", "impacts": [],
                 "gaps": [row for row in draft["graphs"][0]["gaps"] if row["target_key"] != "report-input"]}
    assert save(pilot, headers, base, no_impact).is_success
    catalog = index_path.read_bytes()
    assert post(pilot, "confirm", headers, {**draft, "batch_digest": preview["batch_digest"]}).status_code == 412
    assert index_path.read_bytes() == catalog
    assert authoring(pilot, headers, draft["release_id"])["graph"]["title"] == "Concurrent graph"


def test_staging_failure_keeps_all_graphs_unpublished(pilot, impact_sidecar, monkeypatch):
    draft = incoming(pilot, impact_sidecar)
    headers = writer(pilot)
    preview = post(pilot, "preview", headers, draft).json()["data"]
    index_path = active_graph_revisions_path(pilot["path"].parent, draft["release_id"])
    original = GraphGenerator._save_file

    def fail_second_record(path, record, **kwargs):
        if "_revisions" in path.parts and "affected-report" in path.parts:
            raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "Test disk error", 503)
        return original(path, record, **kwargs)

    monkeypatch.setattr(GraphGenerator, "_save_file", staticmethod(fail_second_record))
    response = post(pilot, "confirm", headers, {**draft, "batch_digest": preview["batch_digest"]})
    assert response.status_code == 503
    assert not index_path.exists()
    assert authoring(pilot, headers, draft["release_id"])["graph"] is None
