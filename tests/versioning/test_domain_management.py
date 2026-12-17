"""Studio version filters apply to the full change set and work with exact scopes."""

from vks_api.models import Analysis
from vks_api.versioning import comparison_jobs
from vks_api.versioning.commits import publish
from vks_api.versioning.service import VersionService
from vks_api.versioning.state_tree import StateTree

from tests.interactive import test_materials

materials = test_materials.materials


def _headers(service, owner, pid, scopes=("knowledge:read", "source:read", "trace:read")):
    token = service.create_token(owner, pid, {"name": "Version test", "scopes": list(scopes)})["token"]
    return {"Authorization": f"Bearer {token}"}


def _data(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_history_domains_count_whole_feed_and_keep_prototype_and_graph_keys_distinct(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    document = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# Guide\n\n## First\n\nOne.\n\n## Second\n\nTwo.", name="Guide",
    )
    prototype = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<h1>Prototype</h1>", name="Prototype",
    )
    test_materials.activate(service, owner, manager, pid, aid, [document, prototype])
    legacy = manager.checkpoint(owner, pid, aid, "Original 4.1", "legacy")
    versions = VersionService(service)
    named = versions.save_named(owner, pid, {"name": "Budget 100%"}, 0, "domain-version")
    with service.db() as session:
        tree = StateTree(service.objects, session)
        graph = tree.put_record({"graph_key": "orders"})
        changed = publish(
            session, service.objects, owner.id, session.get(Analysis, aid),
            {"graphs": {f"{legacy['id']}/orders": graph, f"{named['release_id']}/orders": graph}},
            expected=1, kind="graph.update",
        )

    headers = _headers(service, owner, pid)
    base = f"/api/v5/projects/{pid}"
    first = _data(web.get(base + "/history", headers=headers, params={"domain": "documents", "limit": 1}))
    assert first["total"] == first["domain_counts"]["documents"] == first["domain_counts"]["prototypes"] == 2
    assert first["domain_counts"]["graphs"] == 1
    assert first["workspace_counts"] == {"documents": 1, "prototypes": 1, "graphs": 1}
    page = _data(web.get(base + "/history/page", headers=headers, params={"domain": "documents", "limit": 1}))
    assert page == {k: first[k] for k in ("items", "next_cursor", "has_more")}
    [first_item] = first["items"]
    assert first_item["domain_counts"]["documents"] == first_item["domain_counts"]["prototypes"] == 1
    second = _data(web.get(base + "/history", headers=headers, params={
        "domain": "documents", "limit": 1, "after": first["next_cursor"],
    }))
    page2 = _data(web.get(base + "/history/page", headers=headers, params={
        "domain": "documents", "limit": 1, "after": page["next_cursor"],
    }))
    assert page2["items"] == second["items"] and not page2["has_more"]
    [second_item] = second["items"]
    assert second_item["item_kind"] != first_item["item_kind"]
    assert second["domain_counts"] == first["domain_counts"] and second["next_cursor"] is None
    graph_feed = _data(web.get(base + "/history", headers=headers, params={"domain": "graphs"}))
    [graph_record] = graph_feed["items"]
    assert graph_record["commit_id"] == changed["commit_id"] and graph_record["domain_counts"]["graphs"] == 2
    search = _data(web.get(base + "/history", headers=headers, params={"kind": "release", "query": "100%"}))
    assert [item["release_id"] for item in search["items"]] == [named["release_id"]]
    assert search["domain_counts"]["documents"] == 1
    unfiltered = _data(web.get(base + "/history", headers=headers))
    for params, expected in [({}, unfiltered), ({"kind": "release", "query": "100%"}, search)]:
        stats = _data(web.get(base + "/history/statistics", headers=headers, params=params))
        assert stats == {k: expected[k] for k in ("total", "domain_counts", "workspace_counts")}
    old = next(item for item in unfiltered["items"] if item.get("release_id") == legacy["id"])
    assert "domain_counts" not in old
    assert _data(web.get(base + f"/objects/{prototype['package_id']}/history", headers=headers))["items"]
    graph = _data(web.get(base + "/objects/orders/history", headers=headers, params={"domain": "graphs"}))
    assert [item["commit_id"] for item in graph["items"]] == [changed["commit_id"]]
    restricted = _headers(service, owner, pid, ("knowledge:read", "source:read"))
    for path in ("/history/page", "/history/statistics"):
        assert web.get(base + path, headers=restricted).status_code == 403
    assert web.get(base + "/history", headers=restricted, params={"domain": "graphs"}).status_code == 403


def test_comparison_filter_survives_background_and_pages_across_domain_boundaries(materials, monkeypatch):
    web, service, owner, _, projects = materials
    pid, aid = projects[0]
    with service.db() as session:
        tree = StateTree(service.objects, session)
        draft = session.get(Analysis, aid)
        old = tree.put_record("Old")
        new = tree.put_record("New")
        before = publish(session, service.objects, owner.id, draft, {"workspace": {"settings": old}},
                         expected=0, kind="initial")
        after = publish(session, service.objects, owner.id, draft, {
            "graphs": dict.fromkeys((f"release/graph-{i:03}" for i in range(130)), new),
            "references": dict.fromkeys((f"reference-{i:03}" for i in range(170)), new),
            "workspace": {"settings": new},
        }, expected=1, kind="changes")

    headers = _headers(service, owner, pid)
    base = f"/api/v5/projects/{pid}"
    payload = {"from_commit": before["commit_id"], "to_commit": after["commit_id"], "domain": "references",
               "offset": 65, "limit": 71}
    expected = _data(web.post(base + "/comparisons", headers=headers, json=payload))
    assert expected["domain_counts"]["graphs"] == 130
    assert expected["domain_counts"]["references"] == expected["total"] == 170
    assert expected["domain_counts"]["other"] == 1
    assert expected["next_offset"] == 136
    assert len(expected["items"]) == 71 and {row["domain"] for row in expected["items"]} == {"references"}
    assert expected["items"][0]["stable_id"] == "reference-065"

    monkeypatch.setattr(comparison_jobs, "FOREGROUND_SECONDS", -1)
    pending = _data(web.post(base + "/comparisons", headers=headers, json={**payload, "domain": "graphs"}))
    same = _data(web.post(base + "/comparisons", headers=headers, json=payload))
    assert pending["job_id"] == same["job_id"]
    service.process_job(pending["job_id"])
    result = _data(web.get(base + f"/comparisons/{pending['job_id']}", headers=headers, params={
        "domain": "references", "offset": 65, "limit": 71,
    }))
    assert result == expected
    parent = _data(web.get(base + f"/commits/{after['commit_id']}/changes", headers=headers, params={
        "domain": "references", "offset": 65, "limit": 71,
    }))
    assert parent == expected


def test_compare_describes_prototype_point_resource_evidence_and_relation(materials, monkeypatch):
    monkeypatch.setattr(comparison_jobs, "FOREGROUND_SECONDS", float("inf"))
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    document = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# 核对依据\n\n## 办理条件\n\n核对说明。",
    )
    test_materials.activate(service, owner, manager, pid, aid, [document])
    selected = test_materials.selected(service, owner, pid, aid)["documents"][0]

    with service.db() as session:
        tree = StateTree(service.objects, session)
        draft = session.get(Analysis, aid)
        relation = {
            "relation_type": "documents",
            "from_revision_id": selected["revision_id"],
            "to_revision_id": selected["revision_id"],
            "excluded": False,
            "validity_status": "valid",
        }
        before = publish(
            session, service.objects, owner.id, draft,
            {"relations": {"example": tree.put_record(relation)}}, expected=0, kind="initial",
        )
        wording = service.objects.put(session, b'{"title":"Saved prototype point","summary":"Original wording"}')
        resource = tree.put_record(
            {"id": "prototype-resource", "relative_path": "prototype-points/internal.json", "object_key": wording.hash},
            dependencies=[wording.hash],
        )
        evidence = tree.put_record({"claim": "办理条件", "excerpt": "核对说明。"})
        after = publish(
            session, service.objects, owner.id, draft,
            {
                "artifacts": {"prototype-resource": resource},
                "evidence": {"example": evidence},
                "relations": {"example": tree.put_record({**relation, "excluded": True})},
            },
            expected=1, kind="changes",
        )

    base = f"/api/v5/projects/{pid}/comparisons"
    headers = _headers(service, owner, pid)
    pair = {"from_commit": before["commit_id"], "to_commit": after["commit_id"], "limit": 1}
    result = _data(web.post(base, headers=headers, json=pair))
    assert result["total"] == 3
    assert result["domain_breakdown"]["prototype_points"] == {"added": 1, "modified": 0, "removed": 0}
    assert result["domain_breakdown"]["relations"]["modified"] == 1
    assert result["domain_breakdown"]["evidence"]["added"] == 1
    [item] = result["items"]
    assert item["details"]["after"]["title"] == "Saved prototype point"
    assert item["details"]["after"]["description"] == "Original wording"
    result = _data(web.post(base, headers=headers, json={**pair, "domain": "relations"}))
    [item] = result["items"]
    assert item["details"]["before"]["title"] == "核对依据"
    assert item["details"]["after"]["target"] == "核对依据"
    assert item["details"]["changed_fields"] == ["排除状态"]
    assert item["details"]["after"]["excluded"] is True
    result = _data(web.post(base, headers=headers, json={**pair, "domain": "evidence"}))
    [item] = result["items"]
    assert item["details"]["after"]["description"] == "核对说明。"


def test_commit_lookup_index_installed_on_upgrade_and_preserves_object_index(materials):
    from sqlalchemy import inspect
    from vks_api.query_indexes import ensure_sqlite_query_indexes

    _, service, *_ = materials
    with service.engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_v5_change_project_commit")
        ensure_sqlite_query_indexes(conn)
        ensure_sqlite_query_indexes(conn)
        indexes = {row["name"]: row["column_names"] for row in inspect(conn).get_indexes("v5_commit_change")}
        assert indexes["ix_v5_change_project_commit"] == ["project_id", "commit_id", "collection", "stable_id"]
        assert indexes["ix_v5_change_history"] == ["project_id", "stable_id", "sequence"]


def test_bulk_compare_batches_verified_catalogue_reads_and_preserves_page(materials):
    from sqlalchemy import event

    _, service, owner, _, projects = materials
    pid, aid = projects[0]
    with service.db() as session:
        tree = StateTree(service.objects, session)
        draft = session.get(Analysis, aid)
        before = publish(session, service.objects, owner.id, draft, {
            "entities": {str(i): tree.put_record({"entity_type": "document", "title": str(i)}) for i in range(600)}
        }, expected=0, kind="initial")
        after = publish(session, service.objects, owner.id, draft, {
            "entities": {str(i): tree.put_record({"entity_type": "document", "title": f"new-{i}"}) for i in range(600)}
        }, expected=1, kind="update")
    queries = []

    def trace(conn, cursor, statement, params, context, many):
        if "FROM v5_object_catalog" in statement:
            queries.append(statement)

    versions = VersionService(service)
    event.listen(service.engine, "before_cursor_execute", trace)
    try:
        page = versions.compare(owner, pid, None, after["commit_id"], parent=True, statistics=True,
                                domain="documents", offset=17, limit=10)
    finally:
        event.remove(service.engine, "before_cursor_execute", trace)
    assert 0 < len(queries) < 60
    full = versions.compare(owner, pid, before["commit_id"], after["commit_id"], limit=600, statistics=True)
    assert page["total"] == full["total"] == 600
    assert page["items"] == full["items"][17:27]
    assert all(row["title"] == "new-" + row["stable_id"] for row in page["items"])
