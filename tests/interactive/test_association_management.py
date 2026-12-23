"""A single authorized projection feeds management, pending controls and batch progress."""

import pytest
from sqlalchemy import event
from vks_api.models import Artifact, Entity, Relation, Revision, uid
from vks_api.reassociation_batches import ReassociationBatchService
from vks_api.service import DomainError, sha

from tests.interactive import test_bulk_association, test_materials, test_runtime_inventory

materials = test_materials.materials


def test_combined_management_matches_full_and_stale_targets_without_duplicates(materials, monkeypatch):
    web = materials[0]
    service, owner, _, pid, aid, prototype, _, _, _ = test_bulk_association.setup(materials, monkeypatch)
    test_materials.bind(service, owner, pid, aid, prototype)
    batch = ReassociationBatchService(service)
    first, = batch.engine.links.bindings(owner, pid, aid)
    web.post("/api/v1/auth/login", json={"username": "owner", "password": "owner"})
    path = f"/api/v3/projects/{pid}/associations/management"
    params = {"analysis_set_id": aid, "limit": 1}
    response = web.get(path, params=params)
    assert response.status_code == 200, response.text
    page = response.json()["data"]
    combined = web.get(path, params=params, headers={"Prefer": "include-scan"}).json()["data"]
    lazy = web.get(path, params=params, headers={"Prefer": "include-scan-lazy"}).json()["data"]
    absent = lazy.pop("without_definitions")
    assert set(absent) == {k for k, value in combined["reference_sources"].items() if "]:" not in value}
    assert lazy == {**combined, "reference_sources": {
        k: value for k, value in combined["reference_sources"].items() if k not in absent
    }}
    assert {k: combined[k] for k in page} == page
    assert "scan" in combined and "scan" not in page
    for revision, content in combined["reference_sources"].items():
        assert batch.engine.links.document(owner, pid, revision, aid, native=False)["content"] == content
    assert page["first_detail"] == first
    assert page["bindings"] == [{
        **first, "summary": "", "sections": [{"document_name": c["document_name"]} for c in first["sections"]]
    }]
    assert page["total"] == 7 and page["next_offset"] == 1 and page["pending"] == []
    assert page["batch"] == batch.inventory.status(owner, pid, aid)
    query = {**params, "version": page["version"], "offset": 1, "limit": 1000}
    tail = web.get(path, params=query).json()["data"]
    assert tail["bindings"] == [] and tail["first_detail"] is None and tail["next_offset"] is None
    assert tail["pending"] == batch.targets(owner, pid, aid, module_only=False, mode="missing")["items"]
    # Hidden body search can find an item outside the current page.
    searched = web.get(path, params={**query, "q": "保留的人工"}).json()["data"]
    assert searched["matched_ids"] == [first["id"]]
    assert web.get(path, params={**query, "q": "无此词条"}).json()["data"]["matched_ids"] == []
    assert web.get(path, params={**query, "analysis_set_id": materials[-1][1][1]}).status_code == 404
    assert web.get(path, params={**params, "limit": 1001}).status_code == 422
    with service.db() as s:
        s.get(Relation, first["id"]).validity_status = "outdated"
    assert web.get(path, params=query).status_code == 412
    new_page = web.get(path, params={"analysis_set_id": aid}).json()["data"]
    assert new_page["batch"]["coverage"]["pending"] == 7
    assert len(new_page["pending"]) == 6 and new_page["total"] == 7
    assert new_page["bindings"][0]["validity_status"] == "outdated"
    with service.db() as s:
        s.get(Relation, first["id"]).excluded = True
    removed = batch.management(owner, pid, aid)
    assert removed["first_detail"] is None and removed["bindings"][0]["excluded"]
    assert removed["total"] == 7 and len(removed["pending"]) == 6


@pytest.mark.parametrize("size", [199, 200, 201, 1000])
def test_management_pagination_orders_and_scans_once_per_snapshot(materials, monkeypatch, size):
    source = "<title>操作</title>" + "".join(f'<button id="b{n}">操作{n}</button>' for n in range(size - 1))
    service, owner, _, pid, aid, _, _, _, _ = test_bulk_association.setup(materials, monkeypatch, source)
    batch = ReassociationBatchService(service)
    original = batch.inventory.scan
    scans = []

    def observe(*args, **kwargs):
        scans.append(kwargs.get("bindings"))
        return original(*args, **kwargs)

    monkeypatch.setattr(batch.inventory, "scan", observe)
    combined = batch.management(owner, pid, aid, limit=1000)
    assert scans == [[]]
    assert combined["total"] == size and combined["next_offset"] is None
    assert len({row["item_id"] for row in combined["pending"]}) == size
    offset = 0
    rows = []
    while offset is not None:
        page = batch.management(owner, pid, aid, limit=200, offset=offset, version=combined["version"])
        offset = page["next_offset"]
        rows.extend(page["pending"])
    assert rows == combined["pending"]


def test_management_rechecks_access_and_scan_version_but_allows_progress(materials, monkeypatch):
    service, owner, _, pid, aid, prototype, _, _, _ = test_bulk_association.setup(materials, monkeypatch)
    batch = ReassociationBatchService(service)
    page = batch.management(owner, pid, aid)
    job = test_bulk_association.enqueue(batch.inventory, owner, pid, aid)
    update = batch.management(owner, pid, aid, version=page["version"])
    assert update["batch"]["jobs"][0]["id"] == job["id"]
    form, expected = test_runtime_inventory.observation(batch.inventory, owner, pid, aid)
    batch.inventory.save_inventory(owner, pid, form, expected, uid())
    with pytest.raises(DomainError) as stale:
        batch.management(owner, pid, aid, version=page["version"])
    assert stale.value.status == 412
    fresh = batch.management(owner, pid, aid)
    assert fresh["selection_version"] == page["selection_version"]
    token = service.create_token(owner, pid, {"name": "Reader", "scopes": ["knowledge:read"]})
    reader = service.authenticate(token["token"], "token")
    with pytest.raises(DomainError) as denied:
        batch.management(reader, pid, aid, version=page["version"])
    assert denied.value.status == 403
    test_materials.bind(service, owner, pid, aid, prototype)
    privileged = batch.management(owner, pid, aid)
    assert privileged["first_detail"]
    with service.db() as s:
        s.get(Artifact, prototype["artifact_id"]).sensitivity = "confidential"
    token = service.create_token(owner, pid, {"name": "Editor", "scopes": ["knowledge:read", "knowledge:edit"]})
    editor = service.authenticate(token["token"], "token")
    restricted = batch.management(editor, pid, aid, q="保留的人工")
    assert not restricted["bindings"] and not restricted["pending"]
    assert not restricted["matched_ids"] and not restricted["first_detail"]
    assert restricted["total"] == 0 and restricted["batch"] is None
    assert batch.management(editor, pid, aid)["batch"]["coverage"]["discovered"] == 0


def test_superseded_citations_do_not_issue_per_chapter_queries(materials, monkeypatch):
    service, owner, _, pid, aid, prototype, _, _, _ = test_bulk_association.setup(materials, monkeypatch)
    test_materials.bind(service, owner, pid, aid, prototype)
    batch = ReassociationBatchService(service)
    existing, = batch.engine.links.bindings(owner, pid, aid)
    with service.db() as s:
        for n in range(150):
            rid, eid = uid(), uid()
            s.add(Entity(id=eid, project_id=pid, type="section", stable_key=f"old-section-{n}"))
            s.flush()
            s.add(Revision(
                id=rid, project_id=pid, entity_id=eid, name=f"Old chapter {n}",
                content_sha256=sha(str(n)), semantic_content_sha256=sha(str(n)),
            ))
            s.flush()
            s.add(Relation(
                project_id=pid, analysis_set_id=aid, relation_type="supported_by_section",
                from_revision_id=existing["point_revision_id"], to_revision_id=rid,
            ))
    sql = []

    def count(_conn, _cur, statement, *_):
        sql.append(statement)

    event.listen(service.engine, "before_cursor_execute", count)
    try:
        page = batch.management(owner, pid, aid)
    finally:
        event.remove(service.engine, "before_cursor_execute", count)
    assert page["first_detail"]["validity_status"] == "outdated"
    assert page["first_detail"]["sections"] == existing["sections"]
    assert len(sql) < 100


def test_versioned_followups_reuse_only_unchanged_owner_metadata(materials, monkeypatch):
    service, owner, _, pid, aid, prototype, _, _, _ = test_bulk_association.setup(materials, monkeypatch)
    test_materials.bind(service, owner, pid, aid, prototype)
    service.personal_mode = True
    batch = ReassociationBatchService(service)
    first = batch.management(owner, pid, aid)
    version = first["version"]
    original = batch.inventory.scan

    def never_scan(*args, **kwargs):
        pytest.fail("unchanged followup recomputed inventory")

    monkeypatch.setattr(batch.inventory, "scan", never_scan)
    search = batch.management(owner, pid, aid, version=version, q="保留的人工")
    assert search["matched_ids"] == [first["first_detail"]["id"]]
    assert search["batch"] is None and search["first_detail"] is None
    tail = batch.management(owner, pid, aid, version=version, offset=1)
    assert tail["pending"] == first["pending"] and tail["batch"] is None
    monkeypatch.setattr(batch.inventory, "scan", original)
    # A commit by the same pooled connection increments total_changes even
    # when the draft version and PRAGMA data_version do not change.
    with service.db() as s:
        s.get(Relation, first["first_detail"]["id"]).excluded = True
    with pytest.raises(DomainError) as stale:
        batch.management(owner, pid, aid, version=version, q="保留的人工")
    assert stale.value.status == 412


def test_concurrent_sqlite_commit_cannot_reuse_a_stale_projection(materials, monkeypatch):
    import sqlite3

    service, owner, _, pid, aid, prototype, _, _, _ = test_bulk_association.setup(materials, monkeypatch)
    test_materials.bind(service, owner, pid, aid, prototype)
    service.personal_mode = True
    batch = ReassociationBatchService(service)
    original = batch.inventory.scan

    def concurrent_write(*args, **kwargs):
        result = original(*args, **kwargs)
        # This independent writer commits after the reader established its WAL
        # snapshot but before it records the reusable metadata.
        writer = sqlite3.connect(service.engine.url.database)
        try:
            with writer:
                writer.execute("UPDATE relation SET excluded=1 WHERE id=?", (kwargs["bindings"][0]["id"],))
        finally:
            writer.close()
        return result

    monkeypatch.setattr(batch.inventory, "scan", concurrent_write)
    page = batch.management(owner, pid, aid)
    assert not page["bindings"][0]["excluded"]
    monkeypatch.setattr(batch.inventory, "scan", original)
    with pytest.raises(DomainError) as stale:
        batch.management(owner, pid, aid, version=page["version"], offset=1)
    assert stale.value.status == 412
    assert batch.management(owner, pid, aid)["bindings"][0]["excluded"]
