"""Offline graph exports use the exact selected prototype and evidence closure."""

import json
from base64 import b64encode
from copy import deepcopy
from gzip import compress
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from vks_api import readonly_export
from vks_api.business_graph_supplements import GraphSupplements
from vks_api.business_graphs import BusinessGraphService
from vks_api.document_references import _apply_sidecars
from vks_api.documents import DocumentService
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.materials import MaterialService, RestoreMaterialVersion
from vks_api.models import Analysis, Artifact, Entity, Revision, Selection, uid
from vks_api.prototype_menu import read_menu_positions
from vks_api.prototype_previews import PrototypePreviews
from vks_api.reading import ReadingService
from vks_api.service import DomainError

from tests.interactive import test_business_graph_supplements, test_business_graphs, test_materials
from tests.interactive.test_business_graph_authoring import writer

materials = test_materials.materials
pilot = test_business_graphs.pilot
impact_sidecar = test_business_graphs.impact_sidecar


@pytest.fixture(autouse=True)
def private_graph_directory(monkeypatch):
    monkeypatch.delenv("VKS_BUSINESS_GRAPH_DIR", raising=False)


def register(pilot, *graphs):
    path = pilot["path"].parent / "projects" / f"{pilot['raw']['project_id']}.json"
    test_business_graphs.private_json(path, {
        "schema_version": 1,
        "project_id": pilot["raw"]["project_id"],
        "menus": [{
            "graph_key": graph["graph_key"],
            "menu": graph["menu"],
            "source_release_id": graph["release_id"],
        } for graph in graphs],
    })


def projected(pilot, *, actor=None, release=None, linked=False, document_ids=None):
    service, pid = pilot["service"], pilot["raw"]["project_id"]
    actor = actor or pilot["owner"]
    with ReadingService(service).db() as s:
        caps = {
            "allowed_source": service._can(s, actor, pid, "source:read"),
            "allowed_confidential": service._can(s, actor, pid, "source:read"),
            "allowed_trace": service._can(s, actor, pid, "trace:read"),
        }
        return readonly_export.projection(
            service, s, actor, pid, release or pilot["raw"]["release_id"], caps,
            document_ids=document_ids, include_linked_graphs=linked,
        )


def test_offline_graph_contains_only_exported_prototypes_evidence_and_impacts(pilot, impact_sidecar):
    source, target, _, _, _ = impact_sidecar
    register(pilot, source, target)
    full, included, _ = projected(pilot)
    graphs = {row["graph_key"]: row for row in full["business_graphs"]}
    assert set(graphs) == {"example", "affected-report"}
    assert graphs["example"]["scenarios"][0]["impacts"][0]["target_graph_key"] == "affected-report"
    assert graphs["example"]["scenarios"][0]["impacts"][0]["target_scenario_key"] == "normal"
    assert graphs["example"]["menu"]["route"] == "/"
    assert "menu_group" not in graphs["example"]
    for graph in graphs.values():
        for scene in graph["scenarios"]:
            for ref in scene["evidence"]:
                assert {ref["document_revision_id"], ref["section_revision_id"]} <= set(included["_export_revision_ids"])
            for ref in [graph["menu"], *(ref for module in scene["modules"] for ref in module["prototype_refs"])]:
                assert ref["package_id"] in {item["id"] for item in full["prototypes"]}
                assert {"package_key", "page_ref", "binding_id"}.isdisjoint(ref)
    token = pilot["limited"]["Authorization"].removeprefix("Bearer ")
    viewer = pilot["service"].authenticate(token, "token")
    restricted, deps, _ = projected(pilot, actor=viewer)
    [visible] = restricted["business_graphs"]
    assert visible["graph_key"] == "example"
    [scene] = visible["scenarios"]
    assert scene["main_path"] == ["start"]
    assert [ref["key"] for ref in scene["evidence"]] == ["public"]
    assert scene["impacts"] == [] and scene["data_objects"][0]["correlation_keys"] == []
    assert [gap["question"] for gap in scene["gaps"]] == ["Visible question"]
    assert len(scene["modules"][0]["prototype_refs"]) == 1
    assert source["evidence"][1]["section_revision_id"] not in deps["_export_revision_ids"]
    serialized = json.dumps(restricted["business_graphs"])
    for private_value in ("Hidden service", "private_scenario", "secret identifier", "Projected metric"):
        assert private_value not in serialized

    service = pilot["service"]
    with service.db() as s:
        document = s.get(Revision, source["evidence"][0]["document_revision_id"])
        logical = s.get(Entity, document.entity_id)
        public_id = logical.id
    docs_only, _, _ = projected(pilot, document_ids=[public_id])
    assert "business_graphs" not in docs_only


def test_linked_current_export_keeps_historical_evidence_and_requires_exact_prototype(pilot, materials):
    graph = pilot["raw"]
    register(pilot, graph)
    _, service, owner, manager, _ = materials
    pid, aid = graph["project_id"], pilot["aid"]
    same = pilot["other_release"]
    assert "business_graphs" not in projected(pilot, release=same["id"])[0]
    current, _, _ = projected(pilot, release=same["id"], linked=True)
    [visible] = current["business_graphs"]
    assert visible["release_no"] != same["release_no"]
    assert visible["title"] == graph["title"]

    future = manager.checkpoint(owner, pid, aid, "A future graph source", uid())
    future_graph = {
        **graph, "release_id": future["id"], "manifest_sha256": future["manifest_sha256"],
        "title": "Graph saved later",
    }
    future_path = pilot["path"].parent / "releases" / future["id"] / "example.json"
    future_path.parent.mkdir(mode=0o700, parents=True)
    test_business_graphs.private_json(future_path, future_graph)
    assert projected(pilot, release=same["id"], linked=True)[0]["business_graphs"] == [visible]

    with service.db() as s:
        public = s.get(Revision, graph["evidence"][0]["document_revision_id"])
        document_package = public.metadata_json["material_package_id"]
    different_document = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# Public sample\n\nChanged material.",
        package_id=document_package, filename="public.md",
    )
    test_materials.activate(service, owner, manager, pid, aid, [different_document])
    after_edit = manager.checkpoint(owner, pid, aid, "Current edited evidence", uid())
    after_edit_payload, deps, _ = projected(pilot, release=after_edit["id"], linked=True)
    [after_edit_graph] = after_edit_payload["business_graphs"]
    assert after_edit_graph["graph_key"] == visible["graph_key"]
    assert after_edit_graph["title"] == visible["title"]
    assert after_edit_graph["menu"] == visible["menu"]
    [archived] = after_edit_payload["graph_evidence_sections"]
    original = graph["evidence"][0]
    assert archived["document_revision_id"] == original["document_revision_id"]
    assert archived["section_revision_id"] == original["section_revision_id"]
    assert archived["source_release"] == visible["release_no"]
    assert "The example." in archived["content"]
    origin = next(ref["origin"] for ref in after_edit_graph["scenarios"][0]["evidence"] if ref["key"] == original["key"])
    assert after_edit_graph["source_release_id"] == origin["source_release_id"] == graph["release_id"]
    assert archived["body_sha256"] == origin["body_sha256"] == sha256(archived["content"].encode("utf-8")).hexdigest()
    assert origin["revision_fingerprint"] == original["content_sha256"] != origin["body_sha256"]
    assert after_edit_payload["capabilities"]["business_graphs_version"] == 1
    assert any("Changed material." in doc["markdown"] for doc in after_edit_payload["documents"])
    assert original["document_revision_id"] not in {doc["id"] for doc in after_edit_payload["documents"]}
    assert {original["document_revision_id"], original["section_revision_id"]} <= set(deps["_export_revision_ids"])

    # Restore the exact earlier documents, then replace the prototype with a
    # distinct artifact using the same package and root route.
    restored = manager.restore(
        owner, pid, RestoreMaterialVersion(analysis_set_id=aid, release_id=same["id"]),
        str(test_materials.selected(service, owner, pid, aid)["selection_version"]), uid(),
    )
    aid = restored["analysis_set_id"]
    changed_menu = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<title>Changed menu</title>",
        package_id=graph["menu"]["package_key"],
    )
    test_materials.activate(service, owner, manager, pid, aid, [changed_menu])
    after_prototype = manager.checkpoint(owner, pid, aid, "Current updated prototype", uid())
    assert "business_graphs" not in projected(pilot, release=after_prototype["id"], linked=True)[0]


def adopt_reference_metadata(service, aid, did, *, change_document_body=False):
    with service.db() as session:
        original = session.get(Revision, did)
        analysis = session.get(Analysis, aid)
        anchors = original.metadata_json.get("reference_native_anchors", {})
        _apply_sidecars(service, session, analysis, {did: {"reference_native_anchors": anchors}}, [], {}, [])
        selected = session.get(Selection, (aid, original.entity_id))
        replacement = session.get(Revision, selected.entity_revision_id)
        assert replacement.id != original.id and replacement.artifact_id == original.artifact_id
        if change_document_body:
            altered = DocumentService(service)._revision(
                session, session.get(Entity, original.entity_id), session.get(Artifact, original.artifact_id),
                replacement.name, replacement.content + "\nEdited document body.", replacement.locator,
                replacement.metadata_json,
            )
            selected.entity_revision_id = altered.id
        return selected.entity_revision_id


@pytest.mark.parametrize("change_document_body", [False, True])
def test_linked_export_retargets_only_unchanged_document_evidence(pilot, materials, change_document_body):
    graph = pilot["raw"]
    register(pilot, graph)
    _, service, owner, manager, _ = materials
    pid, aid = graph["project_id"], pilot["aid"]
    source = graph["evidence"][0]
    new_id = adopt_reference_metadata(
        service, aid, source["document_revision_id"], change_document_body=change_document_body,
    )

    saved = manager.checkpoint(owner, pid, aid, "New document revisions", uid())
    payload, dependencies, _ = projected(pilot, release=saved["id"], linked=True)
    previous, _, _ = projected(pilot)
    assert previous["business_graphs"][0]["scenarios"][0]["evidence"][0]["document_revision_id"] == (
        source["document_revision_id"]
    )
    if change_document_body:
        [visible] = payload["business_graphs"]
        [archived] = payload["graph_evidence_sections"]
        evidence = next(ref for ref in visible["scenarios"][0]["evidence"] if ref["key"] == "public")
        assert evidence["document_revision_id"] == archived["document_revision_id"] == source["document_revision_id"]
        assert evidence["section_revision_id"] == archived["section_revision_id"] == source["section_revision_id"]
        assert "The example." in archived["content"]
        assert any(doc["id"] == new_id and "Edited document body." in doc["markdown"] for doc in payload["documents"])
        return

    [visible] = payload["business_graphs"]
    evidence = next(ref for ref in visible["scenarios"][0]["evidence"] if ref["key"] == "public")
    assert evidence["document_revision_id"] == new_id
    assert evidence["section_revision_id"] == source["section_revision_id"]
    assert evidence["claim"] == source["claim"]
    assert evidence["origin"]["document_revision_id"] == source["document_revision_id"]
    assert evidence["origin"]["section_revision_id"] == source["section_revision_id"]
    assert evidence["origin"]["relation_to_readable"] == "verified_equivalent"
    assert {new_id, source["section_revision_id"]} <= set(dependencies["_export_revision_ids"])
    assert source["document_revision_id"] not in {doc["id"] for doc in payload["documents"]}

    token = pilot["limited"]["Authorization"].removeprefix("Bearer ")
    actor = service.authenticate(token, "token")
    restricted, _, _ = projected(pilot, actor=actor, release=saved["id"], linked=True)
    [allowed_graph] = restricted["business_graphs"]
    [allowed_scene] = allowed_graph["scenarios"]
    assert allowed_scene["main_path"] == ["start"]
    assert allowed_scene["evidence"] == [evidence]


def test_graph_gap_coverage_is_applied_only_with_the_exact_exported_supplement(pilot):
    raw = pilot["raw"]
    graph, pending = test_business_graph_supplements.current_gap(pilot, "Visible question")
    register(pilot, raw)
    answer = "Visible question requires writing back to the original payment after approval."
    source = test_business_graph_supplements.supplement_release(pilot, {
        "answer.md": (
            test_business_graph_supplements.manifest(
                graph["graph_key"], graph["release_id"], graph["release_no"], graph["menu"]["page_ref"],
            )
            + test_business_graph_supplements.gap(pending["key"], "待验证").replace("人工记录，保留待验证。", answer)
        ),
    })
    response = pilot["web"].post(pilot["prefix"] + "/supplements", headers=writer(pilot), json={
        "source_release_id": source["id"], "filenames": ["answer.md"],
    })
    assert response.status_code == 200, response.text
    service, owner, pid = pilot["service"], pilot["owner"], raw["project_id"]
    assessments = GraphSupplements(BusinessGraphService(service))
    [work] = assessments.coverage_work(owner, pid, release_id=graph["release_id"], graph_key="example")
    assert assessments.save_coverage(owner, pid, [work], {work.key: {
        "sufficient": True, "reason": "书面证据覆盖了回写条件", "quote": answer,
    }}) == 1

    known, _, _ = projected(pilot, release=source["id"], linked=True)
    old, _, _ = projected(pilot)
    assert pending["key"] not in {gap["key"] for gap in known["business_graphs"][0]["scenarios"][0]["gaps"]}
    [gap] = [
        gap for gap in old["business_graphs"][0]["scenarios"][0]["gaps"] if gap["key"] == pending["key"]
    ]
    assert gap["status"] == "未补资料"

    [link] = response.json()["data"]["links"]
    aid = pilot["aid"]
    new_id = adopt_reference_metadata(service, aid, link["document_revision_id"])
    manager = MaterialService(service)
    rereleased = manager.checkpoint(owner, pid, aid, "Evidence metadata indexed", uid())
    after_metadata, _, _ = projected(pilot, release=rereleased["id"], linked=True)
    assert after_metadata["business_graphs"] == known["business_graphs"]

    adopt_reference_metadata(service, aid, new_id, change_document_body=True)
    edited = manager.checkpoint(owner, pid, aid, "Supplement changed", uid())
    after_edit, _, _ = projected(pilot, release=edited["id"], linked=True)
    [reopened] = [
        gap for gap in after_edit["business_graphs"][0]["scenarios"][0]["gaps"] if gap["key"] == pending["key"]
    ]
    assert reopened["status"] == "未补资料"


def test_job_discards_graph_changes_while_building(pilot, monkeypatch):
    service, owner, graph = pilot["service"], pilot["owner"], pilot["raw"]

    def changed_during_index(*_):
        changed = deepcopy(graph)
        changed["title"] = "Changed in flight"
        test_business_graphs.private_json(pilot["path"], changed)
        return {"chunks": []}

    monkeypatch.setattr(readonly_export, "studio_local_index", changed_during_index)
    job = service.export(owner, graph["project_id"], {
        "release_id": graph["release_id"], "format": "readonly_html", "include_source": False, "local_vectors": True,
    }, uid())
    service.process_job(job["id"])
    result = service.get_job(owner, job["id"])
    assert result["state"] == "failed"
    assert result["error"]["code"] == "VKS_VERSION_CONFLICT"


def test_job_restricts_download_when_graph_evidence_permission_changes(pilot, monkeypatch):
    service, owner, graph = pilot["service"], pilot["owner"], pilot["raw"]
    monkeypatch.setattr(readonly_export, "studio_local_index", lambda *_: {"chunks": []})
    publisher = service.create_token(owner, graph["project_id"], {
        "name": "readonly graph publisher", "scopes": ["knowledge:export", "knowledge:read"],
    })
    actor = service.authenticate(publisher["token"], "token")
    job = service.export(actor, graph["project_id"], {
        "release_id": graph["release_id"], "format": "readonly_html", "include_source": False, "local_vectors": True,
    }, uid())
    service.process_job(job["id"])
    result = service.get_job(actor, job["id"])
    assert result["state"] == "succeeded", result
    source_id = graph["evidence"][0]["section_revision_id"]
    with service.db() as s:
        s.get(Artifact, s.get(Revision, source_id).artifact_id).sensitivity = "confidential"
    with pytest.raises(DomainError) as error:
        service.download_export(actor, graph["project_id"], job["id"])
    assert error.value.code == "VKS_FORBIDDEN"


def sidebar_prototype(groups):
    pages = {
        f"{key}.html": {"title": key.title(), "html": f"<title>{key.title()}</title><p>{key}</p>"}
        for key in ("first", "second", "unlisted")
    }

    def data_node(node_id, value):
        encoded = b64encode(compress(value.encode())).decode()
        return f'<script id="{node_id}" type="application/octet-stream">{encoded}</script>'

    payload = {
        "routeMap": {f"/{path[:-5]}": path for path in pages},
        "pages": pages,
        "resources": [{"type": "text/javascript", "gzip": True}] * 2,
        "repoAssets": {},
    }
    menu_json = groups if isinstance(groups, str) else json.dumps(groups)
    return "".join((
        '<title>Fixture sidebar</title><nav id="businessMenu"></nav>',
        data_node("prototypePackPayload", json.dumps(payload)),
        data_node("prototypePackResource-0", 'window.PROTOTYPE_ROUTE_GROUPS=[["Unused group", []]];'),
        data_node("prototypePackResource-1", f"window.PROTOTYPE_ROUTE_GROUPS={menu_json};"),
        ('<script>(async function boot(portalResources, childBootstrap) {'
         '})({"css":[],"js":[1]},"function(page, assets) {}");</script>'),
    )).encode()


def first_level(label):
    return [label, [["Second", "", "second.html", "/second"], ["First", "", "first.html", "/first"]]]


def test_exact_prototype_sidebar_groups_are_shared_by_draft_saved_and_offline(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    source = test_materials.stage(service, owner, manager, pid, aid, "prototype", sidebar_prototype([
        ["Without registered entries", []], first_level("Original group"),
    ]), filename="public.html")
    restricted_source = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", sidebar_prototype([first_level("Restricted group")]),
        filename="hidden.html",
    )
    guide = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Guide\n\nVisible details.")
    test_materials.activate(service, owner, manager, pid, aid, [source, restricted_source, guide])
    with service.db() as session:
        session.get(Artifact, restricted_source["artifact_id"]).sensitivity = "confidential"
    saved = manager.checkpoint(owner, pid, aid, "Pinned sidebar", uid())
    rid = saved["id"]
    links, previews = InteractiveKnowledgeService(service), PrototypePreviews(service)
    [document] = links.catalog(owner, pid, release_id=rid)["documents"]
    [section] = links.document(owner, pid, document["revision_id"], release_id=rid)["sections"]
    with service.db() as session:
        digest = session.get(Revision, section["revision_id"]).content_sha256
    evidence = [{
        "key": key,
        "document_revision_id": document["revision_id"],
        "section_revision_id": section["revision_id"],
        "content_sha256": digest,
        "claim": "Visible details",
    } for key in ("public", "private")]

    def graph(key, package, entry):
        rows = previews.studio_pages(owner, pid, None, rid, package["package_id"], None, f"/{entry}.html",
                                     ["actualPage"], 0, 1)["items"]
        [page] = rows
        ref = {"package_key": package["package_id"], "page_ref": page["page_ref"], "label": key.title()}
        return {**test_business_graphs.example_graph(pid, saved, ref, ref, evidence), "graph_key": key}

    first = graph("first", source, "first")
    second = graph("second", source, "second")
    unlisted = graph("unlisted", source, "unlisted")
    hidden = graph("hidden", restricted_source, "first")
    root = service.data_dir / "business-graphs"
    pilot = {"raw": first, "service": service, "owner": owner, "path": root / f"{rid}.json"}
    root.mkdir(mode=0o700)
    register(pilot, first, second, unlisted, hidden)
    directory = root / "releases" / rid
    directory.mkdir(mode=0o700, parents=True)
    for row in (first, unlisted, hidden):
        test_business_graphs.private_json(directory / f"{row['graph_key']}.json", row)

    assert web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token}).is_success
    endpoint = f"/api/v3/projects/{pid}/business-graphs/gaps/overview"
    pages_path = f"/api/v3/projects/{pid}/interactive/previews/pages"
    page_scope = {"release_id": rid, "directory": "true", "package": source["package_id"]}
    first_page = web.get(pages_path, params={**page_scope, "limit": 1}).json()["data"]
    assert [(row["route"], row["menu_group"]) for row in first_page["items"]] == [("/second.html", "Original group")]
    assert first_page["total"] == 2 and first_page["next_offset"] == 1
    second_page = web.get(pages_path, params={**page_scope, "query": "First Original"}).json()["data"]
    assert [row["route"] for row in second_page["items"]] == ["/first.html"]

    def modules(params, **kwargs):
        response = web.get(endpoint, params=params, **kwargs)
        assert response.is_success, response.text
        return {row["graph_key"]: row for row in response.json()["data"]["modules"]}

    pinned = modules({"release_id": rid})
    assert modules({"analysis_set_id": aid}) == pinned
    assert set(pinned) == {"first", "second", "unlisted", "hidden"}
    group = pinned["first"]["menu_group"]
    assert group["label"] == "Original group" and group["order"] == 1
    assert pinned["second"]["menu_group"] == group
    assert (pinned["second"]["menu_order"], pinned["first"]["menu_order"]) == (0, 1)
    assert not pinned["second"]["has_graph"]
    assert "menu_group" not in pinned["unlisted"] and "menu_order" not in pinned["unlisted"]

    offline = {row["graph_key"]: row for row in projected(pilot)[0]["business_graphs"]}
    assert offline["first"]["menu_group"] == group
    assert offline["first"]["menu_order"] == 1
    assert "menu_group" not in offline["unlisted"]

    # Warm the shared cache as owner before checking a reader's permissions.
    assert pinned["hidden"]["menu_group"]["label"] == "Restricted group"
    assert "hidden" in offline
    token = service.create_token(owner, pid, {"name": "viewer", "scopes": ["knowledge:read"]})["token"]
    viewer = service.authenticate(token, "token")
    with TestClient(web.app) as other:
        headers = {"Authorization": f"Bearer {token}"}
        reply = other.get(endpoint, params={"release_id": rid}, headers=headers)
        visible_pages = other.get(pages_path, params={"release_id": rid, "directory": "true"}, headers=headers)
    assert visible_pages.is_success and "Restricted group" not in visible_pages.text
    assert reply.is_success, reply.text
    assert "Restricted group" not in reply.text
    assert "Restricted group" not in json.dumps(projected(pilot, actor=viewer)[0]["business_graphs"])

    # A replacement in the draft changes the position while a saved version
    # continues using its own artifact even with both cache entries warmed.
    replacement = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", sidebar_prototype([first_level("Replacement group")]),
        package_id=source["package_id"], filename="public.html",
    )
    test_materials.activate(service, owner, manager, pid, aid, [replacement])
    [replacement_page] = previews.studio_pages(
        owner, pid, aid, None, source["package_id"], None, "/first.html", ["actualPage"], 0, 1,
    )["items"]
    registry_file = root / "projects" / f"{pid}.json"
    registry = json.loads(registry_file.read_bytes())
    row = registry["menus"][0]
    row["source_page_ref"] = row["menu"]["page_ref"]
    row["menu"]["page_ref"] = replacement_page["page_ref"]
    test_business_graphs.private_json(registry_file, registry)
    current = modules({"analysis_set_id": aid})
    assert current["first"]["menu_group"]["label"] == "Replacement group"
    assert modules({"release_id": rid})["first"]["menu_group"] == group


def test_authored_prototype_directory_requires_a_unique_exact_route():
    entries = first_level("Group")[1]
    ambiguous = sidebar_prototype([["One", [entries[0]]], ["Two", [entries[0], entries[1]]]])
    assert read_menu_positions(ambiguous) == {"/first.html": ("Two", 1, 1)}
    mismatched = sidebar_prototype([["Group", [["No", "", "second.html", "/first"]]]])
    assert read_menu_positions(mismatched) == {}
    original = sidebar_prototype([first_level("Group")])
    assert read_menu_positions(original.replace(b'"js":[1]', b'"js":[2]')) == {}
    untrusted = original.replace(b"<script>(", b"<!--<script>(") + b"-->"
    assert read_menu_positions(untrusted) == {}
    unpaired_surrogate = sidebar_prototype([first_level(chr(0xD800))])
    assert read_menu_positions(unpaired_surrogate) == {}
    assert read_menu_positions(sidebar_prototype("[" + "9" * 5000 + "]")) == {}
    assert read_menu_positions(sidebar_prototype("[" * 2000 + "]" * 2000)) == {}


@pytest.mark.parametrize("metadata", [
    {"material_purpose": "graph_supplement"},
    {"material_path": "graph-supplements/0123456789abcdef01234567/answer.md"},
])
def test_graph_material_is_only_readable_from_graph_evidence(pilot, metadata):
    raw = pilot["raw"]
    register(pilot, raw)
    public, private = raw["evidence"]
    did, sid = private["document_revision_id"], private["section_revision_id"]
    with pilot["service"].db() as s:
        doc = s.get(Revision, did)
        doc.metadata_json = {**doc.metadata_json, **metadata}
        original = s.get(Revision, sid).content
        s.get(Revision, public["document_revision_id"]).name = "VKS 图谱资料补充"
    payload, deps, search = projected(pilot)
    assert did not in {d["id"] for d in payload["documents"]}
    assert any(d["title"] == "VKS 图谱资料补充" for d in payload["documents"])
    assert sid not in search and did not in json.dumps(payload["navigation"])
    assert {sid, did} <= set(deps["_export_revision_ids"])
    [chapter] = payload["graph_evidence_sections"]
    assert chapter["section_revision_id"] == sid and chapter["content"] == original
    assert any(ref["document_revision_id"] == did for scene in payload["business_graphs"][0]["scenarios"]
               for ref in scene["evidence"])
    token = pilot["limited"]["Authorization"].removeprefix("Bearer ")
    restricted, _, _ = projected(pilot, actor=pilot["service"].authenticate(token, "token"))
    assert did not in json.dumps(restricted)
