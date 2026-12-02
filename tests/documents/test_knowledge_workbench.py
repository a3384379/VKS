"""Cross-document traversal and exact evidence from the normal workbench routes."""

from uuid import uuid4

from vks_api.models import Artifact, Revision

from tests.documents.test_reference_core import documents, install
from tests.interactive import test_materials

materials = test_materials.materials


def test_three_hops_evidence_pagination_and_revoked_dependency(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "alpha.md": "# Alpha\n\nneedle-chain 请求上下文。\n\n[Next](beta.md#Beta)\n",
        "beta.md": "# Beta\n\n规则一。\n\n[Next](gamma.md#Gamma)\n",
        "gamma.md": "# Gamma\n\n规则二。\n\n[Next](omega.md)\n",
        "omega.md": "# Omega\n\n唯一文件级依据。\n\n[Cycle](alpha.md#Alpha)\n",
    })
    docs = documents(workspace)
    release = manager.checkpoint(owner, pid, aid, "Search scope", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Evidence", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    scope = {"release_id": release["id"]}
    search = f"/api/v1/projects/{pid}/search"
    pack_path = f"/api/v4/projects/{pid}/knowledge/evidence-packs"
    form = {**scope, "query": "needle-chain", "retrieval_mode": "keyword", "limit": 8}
    for depth in range(4):
        response = web.post(search, headers=auth, json={**form, "reference_depth": depth})
        assert response.is_success, response.text
        payload = response.json()
        related = [item for item in payload["data"] if item["match_kind"] == "reference"]
        assert [item["traversal"]["depth"] for item in related] == list(range(1, depth + 1))
        assert payload["retrieval"]["reached_depth"] == depth
        if depth == 3:
            assert related[-1]["entity"]["type"] == "document"
            assert related[-1]["target_section_revision_id"] is None
            assert "reference_path" not in related[-1]
            assert len(related[-1]["traversal"]["steps"]) == 3

    assert web.post(search, headers=auth, json={
        **form, "reference_depth": 2, "include_references": False,
    }).json()["error"]["code"] == "VKS_INVALID_INPUT"

    collect = web.post(pack_path, headers=auth, json={
        **scope, "question": "needle-chain", "reference_depth": 3, "page_size": 1,
    })
    assert collect.is_success, collect.text
    first = collect.json()["data"]
    assert first["assessment"] is None and first["next_cursor"]
    assert first["items"][0]["source"]["source_span"]["unit"] == "unicode_codepoint"
    current = first
    seen = set()
    while True:
        item = current["items"][0]
        assert item["item_id"] not in seen
        seen.add(item["item_id"])
        ref = item["source"]
        with service.db() as s:
            original = s.get(Revision, ref.get("section_revision_id") or ref["document_revision_id"])
            span = ref["source_span"]
            assert original.content[span["start"]:span["end"]] == item["quote"]
            assert original.semantic_content_sha256 == ref["content_sha256"]
        if not current["next_cursor"]:
            break
        more = web.get(f"{pack_path}/{first['pack_id']}", headers=auth, params={"cursor": current["next_cursor"]})
        assert more.is_success, more.text
        current = more.json()["data"]
    assert len(seen) == 4

    with service.db() as s:
        doc = s.get(Revision, docs["Gamma"]["revision_id"])
        s.get(Artifact, doc.artifact_id).sensitivity = "confidential"
    failed = web.get(f"{pack_path}/{first['pack_id']}", headers=auth)
    assert failed.status_code == 404
    assert "规则二" not in failed.text
    search_again = web.post(search, headers=auth, json={**form, "reference_depth": 3}).json()
    assert search_again["retrieval"]["reached_depth"] == 1
    assert all(hit["entity"]["name"] not in {"Gamma", "Omega"} for hit in search_again["data"])


def test_collect_evidence_rechecks_intermediate_paths_after_search(materials, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "alpha.md": "# Alpha\n\ncheckpoint-needle [Next](beta.md#Beta)",
        "beta.md": "# Beta\n\n[Next](omega.md#Omega)",
        "omega.md": "# Omega\n\nAccessible target beyond the intermediate step.",
    })
    docs = documents(workspace)
    release = manager.checkpoint(owner, pid, aid, "Evidence scope", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Evidence reader", "scopes": ["knowledge:read"]})["token"]
    search = service.search

    def change_permission(*args, **kwargs):
        matches = search(*args, **kwargs)
        # Keep a direct passage and the two-hop passage, so reauthorizing only
        # the returned targets does not detect the hidden intermediate revision.
        matches = [item for item in matches if item.get("traversal", {}).get("depth") in {None, 2}]
        assert any(item.get("traversal", {}).get("depth") == 2 for item in matches)
        with service.db() as s:
            doc = s.get(Revision, docs["Beta"]["revision_id"])
            s.get(Artifact, doc.artifact_id).sensitivity = "confidential"
        return matches

    monkeypatch.setattr(service, "search", change_permission)
    response = web.post(f"/api/v4/projects/{pid}/knowledge/evidence-packs", headers={
        "Authorization": f"Bearer {token}",
    }, json={"release_id": release["id"], "question": "checkpoint-needle", "reference_depth": 2})
    assert response.status_code == 404
    assert docs["Beta"]["revision_id"] not in response.text


def test_document_only_results_seed_exact_document_targets(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "entry.md": "# Document seed\n\n[Follow the reference](target.md)",
        "target.md": "# Target\n\nDocument-level evidence.",
    })
    docs = documents(workspace)
    results = service.search(owner, pid, {
        "analysis_set_id": aid, "query": "Document seed", "reference_depth": 1,
        "retrieval_mode": "keyword", "limit": 8, "kinds": ["document"],
    })
    [target] = [hit for hit in results if hit["match_kind"] == "reference"]
    assert target["entity"]["entity_revision_id"] == docs["Target"]["revision_id"]
    assert target["target_section_revision_id"] is None
    assert target["traversal"]["steps"][0]["source_document_revision_id"] == docs["Document seed"]["revision_id"]


def test_offline_file_has_the_same_frozen_view_paths_and_evidence(materials, tmp_path):
    from vks_api.readonly_export import html_library, projection
    from vks_connect.library import LibraryStore

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "1.md": "---\nmodule: Billing\n---\n# Intake\n\ncheckoutneedle request\n\n![[Rules#Rules]]\n",
        "2.md": "# Rules\n\nKeep the receipt. [Details](3.md#Appendix)\n",
        "3.md": "# Appendix\n\nRetention is seven days.\n",
    })
    editor = service.create_token(owner, pid, {
        "name": "Workbench author", "scopes": ["knowledge:read", "knowledge:edit"],
    })["token"]
    headers = {"Authorization": f"Bearer {editor}", "Idempotency-Key": "view"}
    prefix = f"/api/v4/projects/{pid}/knowledge"
    view = web.post(prefix + "/views", headers=headers, json={
        "name": "Billing notes", "visibility": "project", "workspace": {"analysis_set_id": aid},
        "definition": {"filter": {"field": "props.module", "op": "eq", "value": "Billing"}},
    })
    assert view.is_success, view.text
    saved = view.json()["data"]
    release = service.save_snapshot(owner, pid, {
        "analysis_set_id": aid, "saved_views": [{"view_id": saved["view_id"], "row_version": saved["row_version"]}],
    }, str(uuid4()))
    with service.db() as s:
        exported, _, _ = projection(
            service, s, owner, pid, release["id"],
            {"allowed_source": False, "allowed_confidential": True, "allowed_trace": True},
        )
    path = tmp_path / "workbench.html"
    path.write_bytes(html_library(exported))
    library = LibraryStore(tmp_path / "library.json").select(path)
    context = library.context()
    assert context["capabilities"]["properties"] == "ready"
    assert context["capabilities"]["embeds"] == "ready"
    assert context["capabilities"]["saved_views"] == "ready"
    assert context["capabilities"]["reference_depth_max"] == 3
    query = {"view_id": saved["view_id"], "view_row_version": saved["row_version"]}
    doc_ids, section_ids = library.workbench.selection(**query)
    assert len(doc_ids) == len(section_ids) == 1
    doc, = doc_ids
    embed_return = library.workbench.read_embeds(document_revision_id=doc)
    assert embed_return["items"][0]["target_document_title"] == "Rules"
    assert "Keep the receipt." in embed_return["items"][0]["markdown"]

    args = {"release_id": release["id"], "reference_depth": 3, **query}
    response = web.post(f"/api/v1/projects/{pid}/search", headers=headers, json={
        **args, "query": "checkoutneedle", "retrieval_mode": "keyword",
    })
    assert response.is_success, response.text
    online = [item for item in response.json()["data"] if item["match_kind"] == "reference"]
    offline = library.workbench.evidence(operation="collect", question="checkoutneedle", reference_depth=3, **query)
    related = [item for item in offline["items"] if item["retrieval_origin"] == "reference"]
    assert [
        (item["traversal"]["depth"], item["target_section_revision_id"]) for item in online
    ] == [
        (item["traversal"]["depth"], item["source"]["section_revision_id"]) for item in related
    ] == [(1, embed_return["items"][0]["target"]["section_revision_id"]), (
        2, next(rid for rid, section in library.sections.items() if section.title == "Appendix"),
    )]
    restricted = library.workbench.evidence(
        operation="collect", question="checkoutneedle", reference_depth=3, dependency_scope="within_view", **query,
    )
    assert all(item["retrieval_origin"] == "direct" for item in restricted["items"])

    old = {key: value for key, value in exported.items() if key not in {
        "knowledge_schema", "knowledge_properties", "knowledge_views", "document_embeds",
    }}
    path.write_bytes(html_library(old))
    old_library = LibraryStore(tmp_path / "old.json").select(path)
    assert old_library.context()["capabilities"]["saved_views"] == "not_available"
    assert old_library.read(next(iter(section_ids)), 0, 100)["content"]


def test_portable_property_definition_and_overrides_survive_reimport(materials, tmp_path):
    from packages.analyzers.vks_ingest import parse_bundle
    from vks_api.exports import reimport_bundle, visible_release
    from vks_api.knowledge_properties import (
        PropertySchemaWrite, effective_properties, freeze_property_schema, save_property_schema,
    )
    from vks_api.materials import MaterialService
    from vks_api.models import Analysis, Release
    from vks_api.project_tools import DocumentWrite, ProjectTools
    from vks_api.service import Service

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    work = service, owner, pid, aid, manager
    install(work, {"rule.md": "---\nmodule: 输入模块\n---\n# Rules\n\nExplicit transfer.\n"})
    with service.db() as s:
        builtin = freeze_property_schema(s, pid)
        selection = s.get(Analysis, aid).selection_version
    schema = save_property_schema(service, owner, pid, PropertySchemaWrite.model_validate({
        "expected_schema_version": builtin["schema_version"],
        "properties": builtin["properties"] + [
            {"property_id": "retention", "key": "retention", "label": "保留天数", "type": "number"},
        ],
    }), "create-retention")
    doc = documents(work)["Rules"]
    original = service.get_document(owner, doc["id"], doc["revision_id"])
    result = ProjectTools(service).save_document(owner, pid, DocumentWrite.model_validate({
        "analysis_set_id": aid, "document_id": doc["id"], "base_revision_id": doc["revision_id"],
        "row_version": original["row_version"], "expected_selection_version": selection,
        "expected_property_schema_version": schema["schema_version"],
        "property_patches": [{"op": "set", "property_id": "retention", "value": 7}],
    }), "set-retention")
    assert result["markdown"] == original["markdown"]
    saved = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, "freeze")
    caps = {"allowed_source": False, "allowed_trace": False, "allowed_confidential": False}
    with service.db() as s:
        release = s.get(Release, saved["id"])
        rows, relations, evidence = visible_release(s, release, caps)
        archive, *_ = reimport_bundle(service, s, owner, release, caps, rows, relations, evidence)
    parsed = parse_bundle(archive, "material-0")
    assert parsed.knowledge_property_definitions[-1]["property_id"] == "retention"

    imported = Service(tmp_path / "destination")
    _, importer = imported.login(imported.bootstrap_token)
    new_pid = imported.create_project(importer, {"key": "material-0", "name": "Destination"}, "project")["id"]
    other = MaterialService(imported)
    with imported.db() as s:
        mounted = imported._commit_bundle(s, new_pid, importer.id, parsed, actor=importer)
    imported_aid = mounted["analysis_set_id"]
    new_doc = documents((imported, importer, new_pid, imported_aid, other))["Rules"]
    with imported.db() as s:
        revision = s.get(Revision, new_doc["revision_id"])
        schema = freeze_property_schema(s, new_pid)
        props = effective_properties(revision, schema)
        assert revision.content == original["markdown"]
        assert props["prop_module"]["value"] == "输入模块"
        assert props["retention"] == {"value": 7, "origin": "document", "inherited": False}
    imported.engine.dispose()
