from test_journeys import store as store  # pytest fixture registration
from fastapi.testclient import TestClient
from packages.source_snapshots.snapshots import Snapshot, bundle_bytes


def add_map(service, actor, pid, aid, count=150):
    content = (
        '<main data-vks-page="ui.page.map-many"><h1>Map fixture</h1>'
        + "".join(f'<button data-vks-action="ui.action.map-{i}">Map action {i}</button>' for i in range(count))
        + "</main>"
    ).encode()
    raw = bundle_bytes(
        Snapshot("local", "synthetic-map", {"map.html": content}),
        "charge-demo",
        "map-fixture",
        source_key="map-ui",
        role="prototype",
    )
    parsed = service._parse(raw, "charge-demo")
    with service.db() as s:
        service._commit_bundle(s, pid, actor.id, parsed, aid)
    return next(row for row in service.workspace(actor, pid, aid)["pages"] if row["stable_key"] == "ui.page.map-many")


def test_bounded_map_api_returns_more_than_13_nodes_and_truncates_after_permissions(store):
    service, actor, pid, w, app, token = store
    aid = w["selected_analysis_set"]["id"]
    page = add_map(service, actor, pid, aid)
    with TestClient(app) as c:
        c.cookies.set("vks_session", token)
        path = f"/api/v2/entities/{page['entity_id']}/knowledge-map"
        params = dict(project_id=pid, analysis_set_id=aid, depth=1, max_nodes=100)
        row = c.get(path, params=params)
        assert row.status_code == 200, row.text
        data = row.json()["data"]
        assert len(data["nodes"]) == 100 and data["truncated"] is True
        trusted = c.get(path, params=dict(params, valid_only=True)).json()["data"]
        assert len(trusted["nodes"]) == 100 and trusted["edges"] and trusted["truncated"]
        assert c.get(path, params=dict(params, max_nodes=101)).status_code == 422


def test_map_context_and_lookup_only_return_visible_selected_entity_summaries(store):
    service, owner, pid, workspace, app, owner_token = store
    aid = workspace["selected_analysis_set"]["id"]
    action = workspace["actions"][0]
    hidden = next(row for row in workspace["entities"] if row["type"] == "symbol")
    limited = service.create_token(owner, pid, {"name": "map reader", "scopes": ["knowledge:read"]})["token"]
    root = f"/api/v4/projects/{pid}"
    with TestClient(app) as client:
        draft = dict(analysis_set_id=aid)
        headers = {"Authorization": "Bearer " + limited}
        assert client.get(root + "/map-context", params=draft, headers=headers).status_code == 403
        client.cookies.set("vks_session", owner_token)
        row = client.get(root + "/map-context", params=dict(draft, entity=action["id"])).json()["data"]
        assert row["seed_id"] == action["id"] and row["selected_analysis_set"]["id"] == aid
        assert row["navigation_entities"] == [
            {key: action[key] for key in ("id", "entity_revision_id", "type", "name", "stable_key")}
        ]
        assert not {"relations", "evidence", "documents", "jobs", "entities"}.intersection(row)
        assert "sources" not in row["selected_analysis_set"]
        assert (
            client.get(root + "/map-entities", params=dict(draft, q=hidden["stable_key"])).json()["data"][0]["id"]
            == hidden["id"]
        )

        release = service.save_snapshot(owner, pid, dict(analysis_set_id=aid), "map release")
        saved = dict(release_id=release["id"])
        row = client.get(
            root + "/map-context", params=dict(saved, entity=hidden["id"], journey=hidden["id"]), headers=headers
        ).json()["data"]
        assert row["seed_id"] != hidden["id"] and row["selected_release"]["id"] == release["id"]
        assert row["analysis_sets"] == [] and row["navigation_entities"] == [] and "symbol" not in row["entity_types"]
        assert (
            client.get(root + "/map-entities", params=dict(saved, q=hidden["stable_key"]), headers=headers).json()[
                "data"
            ]
            == []
        )
        visible = client.get(
            root + "/map-entities", params=dict(saved, q=action["stable_key"]), headers=headers
        ).json()["data"]
        assert action["id"] in {item["id"] for item in visible}
        assert client.get(root + "/map-context", params={"release_id": "missing"}, headers=headers).status_code == 404
