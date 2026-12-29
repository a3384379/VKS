"""Exact property inheritance, filtering, and saved-view access through real routes."""

from uuid import uuid4

import pytest
from vks_api.knowledge import KnowledgeService
from vks_api.models import Analysis, Artifact, Entity, Release, Revision
from vks_api.service import canonical, sha

from tests.documents.test_reference_core import documents, install
from tests.interactive import test_materials

materials = test_materials.materials


def _fixture(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    header = {
        "Authorization": "Bearer "
        + service.create_token(
            owner,
            pid,
            {"name": "Library editor", "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"]},
        )["token"],
    }
    return web, service, owner, pid, aid, header, (service, owner, pid, aid, manager)


def _data(response):
    assert response.is_success, response.text
    return response.json()["data"]


def _post(web, url, header, body):
    return web.post(url, headers=dict(header, **{"Idempotency-Key": str(uuid4())}), json=body)


def _revision(s, dto):
    return s.get(Revision, dto["entity_revision_id"])


def _patch(web, service, pid, aid, header, doc, patches, **extra):
    with service.db() as s:
        selection_version = s.get(Analysis, aid).selection_version
        row = _revision(s, doc)
        values = {
            "analysis_set_id": aid,
            "document_id": row.entity_id,
            "base_revision_id": row.id,
            "row_version": row.metadata_json.get("row_version", 1),
            "expected_selection_version": selection_version,
        }
    return _post(
        web,
        f"/api/v3/projects/{pid}/interactive/tools/document/save",
        header,
        {
            **values,
            "property_patches": patches,
            **extra,
        },
    )


def _project(web, path, header, scope, doc, section=None):
    return _data(
        _post(
            web,
            path + "/properties",
            header,
            {
                **scope,
                "document_id": doc.get("entity_id") or doc["document_id"],
                "document_revision_id": doc["entity_revision_id"],
                **({"section_revision_id": section} if section else {}),
            },
        )
    )


def test_exact_properties_keep_empty_false_and_inheritance_across_snapshots(materials):
    web, service, owner, pid, aid, header, workspace = _fixture(materials)
    path = f"/api/v4/projects/{pid}/knowledge"
    draft = {"analysis_set_id": aid}
    schema = _data(web.get(path + "/schema", headers=header, params=draft))
    assert schema["schema_version"] == 1
    schema_update = {
        "expected_schema_version": 1,
        "properties": [
            *schema["properties"],
            {
                "property_id": "approved_flag",
                "key": "checked",
                "label": "已核对",
                "type": "boolean",
            },
        ],
    }
    schema_headers = dict(header, **{"Idempotency-Key": "test-property-schema"})
    result = _data(web.put(path + "/schema", headers=schema_headers, json=schema_update))
    assert result["schema_version"] == 2
    assert _data(web.put(path + "/schema", headers=schema_headers, json=schema_update)) == result
    altered = {**schema_update, "properties": [*schema["properties"]]}
    assert (
        web.put(path + "/schema", headers=schema_headers, json=altered).json()["error"]["code"]
        == "VKS_IDEMPOTENCY_CONFLICT"
    )
    assert (
        web.put(path + "/schema", headers=dict(header, **{"Idempotency-Key": "stale"}), json=schema_update).status_code
        == 412
    )
    package = install(
        workspace,
        {"rules.md": "---\nmodule: 原文模块\nchecked: false\ntags: [旧标签]\n---\n# Rule\n\n## Detail\n\n原文不变。"},
    )
    first = documents(workspace)["Rule"]
    with service.db() as s:
        revision = _revision(s, first)
        artifact_id, section_ids, body = (
            revision.artifact_id,
            revision.metadata_json["section_revision_ids"],
            revision.content,
        )
        detail_id = next(rid for rid in section_ids if s.get(Revision, rid).name == "Detail")
        detail_key = s.get(Entity, s.get(Revision, detail_id).entity_id).stable_key
    projected = _project(web, path, header, draft, first, detail_id)
    assert projected["values"]["approved_flag"] == {"value": False, "origin": "source", "inherited": True}
    release = service.save_snapshot(owner, pid, draft, "before-property-edits")
    draft = {
        "analysis_set_id": KnowledgeService(service).clone(owner, pid, aid, "Update properties", "new-draft")["id"]
    }
    changed = _data(
        _patch(
            web,
            service,
            pid,
            draft["analysis_set_id"],
            header,
            first,
            [
                {"property_id": "prop_module", "op": "set", "value": "手工模块"},
                {"property_id": "approved_flag", "section_key": detail_key, "op": "block_inheritance"},
                {"property_id": "prop_tags", "section_key": detail_key, "op": "set", "value": []},
            ],
        )
    )
    assert changed["entity_revision_id"] != first["entity_revision_id"]
    with service.db() as s:
        current = _revision(s, changed)
        assert (current.artifact_id, current.metadata_json["section_revision_ids"], current.content) == (
            artifact_id,
            section_ids,
            body,
        )
    detail_projection = _project(web, path, header, draft, changed, detail_id)
    assert detail_projection["fallback_values"]["prop_module"] == "手工模块"
    assert detail_projection["fallback_values"]["approved_flag"] is False
    assert _project(web, path, header, draft, changed)["fallback_values"]["prop_module"] == "原文模块"
    values = detail_projection["values"]
    assert values["prop_module"] == {"value": "手工模块", "origin": "document", "inherited": True}
    assert values["approved_flag"] == {"value": None, "origin": "blocked", "inherited": False}
    assert values["prop_tags"] == {"value": [], "origin": "section", "inherited": False}
    frozen = _project(web, path, header, {"release_id": release["id"]}, first, detail_id)
    assert frozen["values"]["prop_module"]["value"] == "原文模块"
    assert frozen["values"]["approved_flag"]["value"] is False
    restored = _data(
        _patch(
            web,
            service,
            pid,
            draft["analysis_set_id"],
            header,
            changed,
            [
                {"property_id": "approved_flag", "section_key": detail_key, "op": "unset_override"},
            ],
        )
    )
    assert _project(web, path, header, draft, restored, detail_id)["values"]["approved_flag"]["value"] is False
    reuploaded = install(
        workspace,
        {"rules.md": "---\nmodule: 原文改动\nchecked: true\n---\n# Rule\n\n## Detail\n\n正文更新。"},
        aid=draft["analysis_set_id"],
        package_id=package["package_id"],
    )
    assert reuploaded["package_id"] == package["package_id"]
    reloaded = documents(workspace, draft["analysis_set_id"])["Rule"]
    doc_values = _project(web, path, header, draft, reloaded)["values"]
    assert doc_values["prop_module"]["value"] == "手工模块"
    assert doc_values["approved_flag"]["value"] is True


def test_views_filter_before_paging_respect_permissions_and_freeze_definition(materials):
    web, service, owner, pid, aid, header, workspace = _fixture(materials)
    prefix = f"/api/v4/projects/{pid}/knowledge"
    draft = {"analysis_set_id": aid}
    install(
        workspace,
        {
            "a.md": "# Alpha\n\nBase.",
            "b.md": "# Beta\n\nBase.",
            "z.md": "---\ntags: [only-last]\n---\n# Zulu\n\nBase.",
            "hidden.md": "---\ntags: [only-last, hidden-tag]\n---\n# Hidden title\n\nPrivate.",
        },
    )
    docs = documents(workspace)
    definition = {
        "object_kind": "document",
        "columns": ["title", "props.tags"],
        "filter": {"and": [{"field": "props.tags", "op": "contains_any", "value": ["only-last"]}]},
    }
    query = {"definition": definition, "limit": 1, "facets": ["props.tags"]}
    first = _data(_post(web, prefix + "/query", header, {**draft, **query}))
    assert first["total"] == 2 and first["items"][0]["title"] == "Hidden title"
    assert _post(web, prefix + "/query", header, {
        **draft, **query, "cursor": "1.无效",
    }).json()["error"]["code"] == "VKS_CURSOR_STALE"
    more = _data(_post(web, prefix + "/query", header, {**draft, **query, "cursor": first["next_cursor"]}))
    assert more["items"][0]["title"] == "Zulu" and more["next_cursor"] is None
    assert (
        _post(
            web,
            prefix + "/query",
            header,
            {**draft, **query, "cursor": first["next_cursor"], "definition": {**definition, "query": "Zulu"}},
        ).json()["error"]["code"]
        == "VKS_CURSOR_STALE"
    )
    saved = _data(
        _post(
            web,
            prefix + "/views",
            header,
            {
                "name": "共享检索",
                "visibility": "project",
                "definition": definition,
            },
        )
    )
    assert saved["definition"]["filter"]["and"][0] == {
        "field": "property:prop_tags",
        "op": "contains_any",
        "value": ["only-last"],
    }
    private = _data(
        _post(
            web,
            prefix + "/views",
            header,
            {
                "name": "私有筛选",
                "visibility": "private",
                "definition": definition,
            },
        )
    )
    with service.db() as s:
        s.get(Artifact, _revision(s, docs["Hidden title"]).artifact_id).sensitivity = "confidential"
    author = service.authenticate(header["Authorization"].split(" ", 1)[1], "token")
    release = service.save_snapshot(
        author,
        pid,
        {
            **draft,
            "saved_views": [
                {"view_id": saved["view_id"], "row_version": saved["row_version"]},
                {"view_id": private["view_id"], "row_version": private["row_version"]},
            ],
        },
        "property-views",
    )
    scope = {"release_id": release["id"]}
    limited = {
        "Authorization": "Bearer "
        + service.create_token(owner, pid, {"name": "Library reader", "scopes": ["knowledge:read"]})["token"]
    }
    view_list = _data(web.get(prefix + "/views", headers=limited, params=scope))
    assert [row["name"] for row in view_list["items"]] == ["共享检索"]
    run = _data(
        _post(
            web,
            f"{prefix}/views/{saved['view_id']}/query",
            limited,
            {
                **scope,
                "view_row_version": saved["row_version"],
                "facets": ["props.tags"],
            },
        )
    )
    assert run["total"] == 1 and run["items"][0]["title"] == "Zulu"
    assert run["facets"] == {"property:prop_tags": [{"value": "only-last", "count": 1}]}
    assert run["definition"]["scope"]["release_id"] == release["id"]
    assert (
        _post(
            web,
            f"{prefix}/views/{private['view_id']}/query",
            limited,
            {
                **scope,
                "view_row_version": private["row_version"],
            },
        ).status_code
        == 404
    )
    archived = _data(
        _post(
            web,
            f"{prefix}/views/{saved['view_id']}/archive",
            header,
            {
                "row_version": saved["row_version"],
            },
        )
    )
    assert archived["archived"] and archived["row_version"] > saved["row_version"]
    assert (
        _data(
            _post(
                web,
                f"{prefix}/views/{saved['view_id']}/query",
                limited,
                {
                    **scope,
                    "view_row_version": saved["row_version"],
                },
            )
        )["items"][0]["title"]
        == "Zulu"
    )


def test_old_release_has_no_current_definitions_but_basic_query_still_works(materials):
    web, service, owner, pid, aid, header, workspace = _fixture(materials)
    prefix = f"/api/v4/projects/{pid}/knowledge"
    install(workspace, {"old.md": "# Old\n\nHistorical."})
    release = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, "old-shape")
    with service.db() as s:
        record = s.get(Release, release["id"])
        old = dict(record.manifest_json)
        old.pop("knowledge_property_schema")
        record.manifest_json = old
        record.manifest_sha256 = sha(canonical(old))
    scope = {"release_id": release["id"]}
    assert _data(web.get(prefix + "/schema", headers=header, params=scope)) == {
        "available": False,
        "schema_version": 0,
        "properties": [],
        "sha256": None,
    }
    assert _data(_post(web, prefix + "/query", header, scope))["items"][0]["title"] == "Old"
    missing = _post(
        web,
        prefix + "/query",
        header,
        {
            **scope,
            "definition": {"filter": {"field": "props.tags", "op": "exists"}},
        },
    )
    assert missing.json()["error"]["code"] == "VKS_VIEW_INCOMPATIBLE"


def test_warm_fixed_scope_queries_do_not_fetch_full_manifest(materials):
    from sqlalchemy import event

    web, service, owner, pid, aid, header, workspace = _fixture(materials)
    prefix = f"/api/v4/projects/{pid}/knowledge"
    install(workspace, {"rule.md": "---\nmodule: billing\n---\n# Rule\n\nSaved."})
    release = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, "metadata-cache")
    scope = {"release_id": release["id"]}
    query = {**scope, "definition": {
        "object_kind": "section", "filter": {"field": "props.module", "op": "eq", "value": "billing"},
    }}
    assert _data(_post(web, prefix + "/query", header, query))["total"] == 1
    full_reads = []

    def record(_conn, _cursor, statement, *_):
        if "knowledge_release.manifest_json" in statement:
            full_reads.append(statement)

    event.listen(service.engine, "before_cursor_execute", record)
    try:
        assert _data(_post(web, prefix + "/query", header, query))["total"] == 1
        assert _data(web.get(prefix + "/schema", headers=header, params=scope))["available"]
        assert _data(web.get(prefix + "/views", headers=header, params=scope))["items"] == []
    finally:
        event.remove(service.engine, "before_cursor_execute", record)
    assert not full_reads


def test_portable_schema_limit_applies_to_merged_project_definitions(materials):
    from vks_api.knowledge_properties import MAX_PROPERTIES, freeze_property_schema
    from vks_api.knowledge_property_bundle import install_portable_properties
    from vks_api.service import DomainError

    _, service, owner, pid, _, _, _ = _fixture(materials)
    with service.db() as s:
        builtin = freeze_property_schema(s, pid)["properties"]
    incoming = [
        {"property_id": f"extra_{i}", "key": f"extra_{i}", "label": f"Extra {i}", "type": "text"}
        for i in range(MAX_PROPERTIES - len(builtin) + 1)
    ]
    with pytest.raises(DomainError) as exc, service.db() as s:
        install_portable_properties(service, s, owner, pid, incoming, [])
    assert exc.value.code == "VKS_INVALID_INPUT"
    with service.db() as s:
        assert freeze_property_schema(s, pid)["properties"] == builtin


def test_reference_based_view_cursor_is_bound_to_the_index_generation(materials):
    from vks_api.models import DocumentReferenceGeneration

    web, service, _, pid, aid, header, work = _fixture(materials)
    install(work, {"one.md": "# One\n\n[Two](two.md#Two)", "two.md": "# Two"})
    url = f"/api/v4/projects/{pid}/knowledge/query"
    request = {"analysis_set_id": aid, "definition": {"columns": ["title", "references.content_status"]}, "limit": 1}
    page = _data(_post(web, url, header, request))
    with service.db() as s:
        row = s.get(DocumentReferenceGeneration, aid)
        assert row.generation == page["scope"]["generation"]
        row.generation = sha("a refreshed index with identical projected rows")
    stale = _post(web, url, header, {**request, "cursor": page["next_cursor"]})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "VKS_CURSOR_STALE"


@pytest.mark.parametrize("transfer", ["refresh", "bundle", "configured_bundle"])
def test_source_enum_ids_survive_renamed_reused_and_retired_labels(materials, tmp_path, transfer, monkeypatch):
    from vks_api import knowledge_properties
    from vks_api.exports import reimport_bundle, visible_release
    from vks_api.knowledge_properties import (
        PropertySchemaWrite,
        effective_properties,
        freeze_property_schema,
        read_property_schema,
        save_property_schema,
    )
    from vks_api.materials import MaterialService
    from vks_api.service import Service

    from packages.analyzers.vks_ingest import parse_bundle

    web, service, owner, pid, aid, header, work = _fixture(materials)
    prefix = f"/api/v4/projects/{pid}/knowledge"
    schema = _data(web.get(prefix + "/schema", headers=header, params={"analysis_set_id": aid}))
    fields = [
        {"property_id": name, "key": name, "label": name, "type": kind,
         "options": [{"option_id": "original", "label": "原标签"}, {"option_id": "unused", "label": "其他"}]}
        for name, kind in (("priority", "select"), ("teams", "multi_select"), ("historical", "select"))
    ]
    initial = _data(web.put(prefix + "/schema", headers={**header, "Idempotency-Key": "configure"}, json={
        "expected_schema_version": 1, "properties": [*schema["properties"], *fields],
    }))
    body = "---\npriority: 原标签\nteams: [原标签, 其他]\nhistorical: 原标签\n---\n# Rules\n\nOriginal."
    parse_enum = knowledge_properties._imported_enum
    # Generate a genuine immutable old-shape revision without optional token bindings.
    with monkeypatch.context() as legacy:
        legacy.setattr(knowledge_properties, "_imported_enum", lambda *args: {"value": parse_enum(*args)["value"]})
        package = install(work, {"rules.md": body})
    first = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, "initial-snapshot")
    cloned = KnowledgeService(service).clone(owner, pid, aid, "Enum edits", "enum-draft")["id"]
    new_fields = [
        {**field, "label": "新版 " + field["label"], "retired": field["key"] == "historical", "options": [
            {"option_id": "original", "label": "新标签", "retired": True},
            {"option_id": "unused", "label": "原标签"}, {"option_id": "new", "label": "新选项"},
        ]} for field in fields
    ]
    new_builtin = [{**field, "label": "新模块名称"} if field["key"] == "module" else field for field in schema["properties"]]
    _data(web.put(prefix + "/schema", headers={**header, "Idempotency-Key": "rename"}, json={
        "expected_schema_version": initial["schema_version"], "properties": [*new_builtin, *new_fields],
    }))

    def values(revision, schema):
        facts = effective_properties(revision, schema)
        return {key: (facts[key]["value"], facts[key]["origin"]) for key in ("priority", "teams", "historical")}

    expected = {"priority": ("original", "source"), "teams": (["original", "unused"], "source"),
                "historical": ("original", "source")}
    revision_id = documents(work, cloned)["Rules"]["revision_id"]
    with service.db() as s:
        historical = read_property_schema(service, s, pid, s.get(Release, first["id"]))
        assert historical["properties"][-1]["label"] == "historical"
        assert values(s.get(Revision, revision_id), historical) == expected
        assert values(s.get(Revision, revision_id), freeze_property_schema(s, pid)) == expected
    if transfer == "refresh":
        content = body.replace("原标签, 其他", "原标签, 其他, 新选项").replace("Original.", "Updated body.")
        expected["teams"] = (["original", "unused", "new"], "source")
        install(work, {"rules.md": content, "fresh.md": "---\npriority: 原标签\nhistorical: 原标签\n---\n# Fresh"},
                aid=cloned, package_id=package["package_id"])
        with service.db() as s:
            fresh = s.get(Revision, documents(work, cloned)["Fresh"]["revision_id"])
            new_values = effective_properties(fresh, freeze_property_schema(s, pid))
            assert new_values["priority"]["value"] == "unused" and "historical" not in new_values
        updated = documents(work, cloned)["Rules"]
        for field in ("priority", "historical"):
            denied = _patch(web, service, pid, cloned, header, updated, [
                {"property_id": field, "op": "set", "value": "original"},
            ])
            assert denied.status_code == 422
        new_id = updated["revision_id"]
        reading, project_id = service, pid
    else:
        content = body
        snapshot = service.save_snapshot(owner, pid, {"analysis_set_id": cloned}, "renamed-snapshot")
        caps = {"allowed_source": False, "allowed_trace": False, "allowed_confidential": False}
        with service.db() as s:
            release = s.get(Release, snapshot["id"])
            archive, *_ = reimport_bundle(service, s, owner, release, caps, *visible_release(s, release, caps))
        parsed = parse_bundle(archive, "material-0")
        reading = Service(tmp_path / "destination")
        _, importer = reading.login(reading.bootstrap_token)
        project_id = reading.create_project(importer, {"key": "material-0", "name": "Destination"}, "new")["id"]
        if transfer == "configured_bundle":
            configured = [{**field, "label": "目标库 " + field["key"]} for field in new_fields]
            save_property_schema(reading, importer, project_id, PropertySchemaWrite.model_validate({
                "expected_schema_version": 1, "properties": [*schema["properties"], *configured],
            }), "local-names")
        with reading.db() as s:
            mounted = reading._commit_bundle(s, project_id, importer.id, parsed, actor=importer)
        new_id = documents((reading, importer, project_id, mounted["analysis_set_id"], MaterialService(reading)))["Rules"]["revision_id"]
    try:
        with reading.db() as s:
            revision = s.get(Revision, new_id)
            assert revision.content == content
            current = freeze_property_schema(s, project_id)
            assert values(revision, current) == expected
            assert current["properties"][0]["label"] == ("业务模块" if transfer == "configured_bundle" else "新模块名称")
            if transfer == "configured_bundle":
                assert current["properties"][-1]["label"] == "目标库 historical"
    finally:
        if reading is not service:
            reading.engine.dispose()


def test_legacy_sidecar_reconstructs_source_and_corrupt_frozen_source_rolls_back(materials, tmp_path, monkeypatch):
    from vks_api import knowledge_property_bundle
    from vks_api.exports import reimport_bundle, visible_release
    from vks_api.knowledge_properties import effective_properties, freeze_property_schema
    from vks_api.materials import MaterialService
    from vks_api.service import DomainError, Service

    from packages.analyzers.vks_ingest import parse_bundle

    web, service, owner, pid, aid, header, work = _fixture(materials)
    install(work, {"doc.md": "---\nmodule: 原文标记\n---\n# Original"})
    document = documents(work)["Original"]
    _data(_patch(web, service, pid, aid, header, document, [
        {"property_id": "prop_tags", "op": "set", "value": ["人工标签"]},
    ]))
    snapshot = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, "source")
    project = Service(tmp_path / "other")
    _, actor = project.login(project.bootstrap_token)
    target = project.create_project(actor, {"key": "material-0", "name": "Target"}, "new")["id"]
    caps = {"allowed_source": False, "allowed_trace": False, "allowed_confidential": False}
    original_projection = knowledge_property_bundle.portable_properties

    def archive(*, legacy):
        def alternative(*args):
            value = original_projection(*args)
            for doc in value["documents"]:
                if legacy:
                    doc.pop("imported")
                else:
                    # Copy to keep the immutable source revision unchanged.
                    doc["imported"] = {**doc["imported"], "document": {"prop_module": {"value": "错误值"}}}
            return value

        with monkeypatch.context() as patch, service.db() as s:
            patch.setattr(knowledge_property_bundle, "portable_properties", alternative)
            release = s.get(Release, snapshot["id"])
            payload, *_ = reimport_bundle(service, s, owner, release, caps, *visible_release(s, release, caps))
        return parse_bundle(payload, "material-0")

    try:
        corrupt = archive(legacy=False)
        for _ in range(2):
            with pytest.raises(DomainError) as error, project.db() as s:
                project._commit_bundle(s, target, actor.id, corrupt, actor=actor)
            assert error.value.code == "VKS_INVALID_INPUT"
        legacy = archive(legacy=True)
        with project.db() as s:
            mounted = project._commit_bundle(s, target, actor.id, legacy, actor=actor)
        restored = documents((project, actor, target, mounted["analysis_set_id"], MaterialService(project)))["Original"]
        with project.db() as s:
            props = effective_properties(s.get(Revision, restored["revision_id"]), freeze_property_schema(s, target))
            assert props["prop_module"] == {"value": "原文标记", "origin": "source", "inherited": False}
            assert props["prop_tags"] == {"value": ["人工标签"], "origin": "document", "inherited": False}
    finally:
        project.engine.dispose()


def test_reference_columns_need_only_owned_chapter_ids_for_full_document_reads(materials, monkeypatch):
    from sqlalchemy import event
    from vks_api.reading import ReadingService

    web, _, _, pid, aid, header, work = _fixture(materials)
    install(work, {"one.md": "# One\n\n[Two](two.md#Two)", "two.md": "# Two"})
    url = f"/api/v4/projects/{pid}/knowledge/query"
    body = {"analysis_set_id": aid, "definition": {
        "columns": ["title", "references.content_status", "references.resolution_status"],
    }}
    loaded = []

    def loaded_revision(row, context):
        loaded.append(row.id)

    event.listen(Revision, "load", loaded_revision)
    try:
        result = _data(_post(web, url, header, body))
    finally:
        event.remove(Revision, "load", loaded_revision)
    assert set(loaded) == {row["document_revision_id"] for row in result["items"]}
    assert any(row["values"]["references.resolution_status"] for row in result["items"])
    # Force the full policy path with the same principal for an exact comparison.
    monkeypatch.setattr(ReadingService, "permissions", lambda *_: (False, False))
    assert _data(_post(web, url, header, body)) == result


def test_idle_status_preparation_yields_before_library_work(materials, monkeypatch):
    from vks_api.knowledge_views import PropertyQuery, query_views

    _, service, owner, pid, aid, _, work = _fixture(materials)
    install(work, {"one.md": "# One\n\n[Two](two.md#Two)", "two.md": "# Two"})
    cache = service.projections
    cache._prepare("keywords", pid, aid)
    slot = "document-statuses", pid, aid
    assert slot in cache.pending
    monkeypatch.setattr(cache, "running", 1)
    cache.pending.pop(slot)()
    assert slot in cache.pending and not cache.stats["document-statuses", "miss"]
    monkeypatch.setattr(cache, "running", 0)
    cache.pending.pop(slot)()
    assert cache.stats["document-statuses", "miss"] == 1
    form = PropertyQuery(analysis_set_id=aid, definition={"columns": ["title", "references.content_status"]})
    page = query_views(service, owner, pid, form)
    assert any(item["values"]["references.content_status"] for item in page["items"])
    assert cache.stats["document-statuses", "hit"] == 1


def test_cached_document_statuses_skip_the_section_join_only_for_a_current_owner(materials, monkeypatch):
    from sqlalchemy import text
    from vks_api.knowledge_views import PropertyQuery, query_views
    from vks_api.reading import ReadingService

    _, service, owner, pid, aid, _, work = _fixture(materials)
    install(work, {"one.md": "# One\n\n[Two](two.md#Two)", "two.md": "# Two"})
    form = PropertyQuery(analysis_set_id=aid, definition={"columns": ["title", "references.resolution_status"]})
    joins = []
    original = ReadingService._owned_revisions

    def owned(project):
        joins.append(project)
        return original(project)

    monkeypatch.setattr(ReadingService, "_owned_revisions", staticmethod(owned))
    initial = query_views(service, owner, pid, form)
    assert any(row["values"]["references.resolution_status"] for row in initial["items"])
    assert joins
    joins.clear()
    assert query_views(service, owner, pid, form) == initial
    assert not joins
    cache = service.projections
    hits = cache.stats["document-statuses", "hit"]
    with service.Session.begin() as s:
        s.execute(text("UPDATE artifact SET sensitivity=sensitivity WHERE project_id=:pid"), {"pid": pid})
    assert query_views(service, owner, pid, form) == initial
    assert joins and cache.stats["document-statuses", "hit"] == hits
    monkeypatch.setattr(ReadingService, "permissions", lambda *_: (False, False))
    assert query_views(service, owner, pid, form) == initial
    assert cache.stats["document-statuses", "hit"] == hits


def test_document_reference_status_cache_tracks_in_place_edits(materials):
    from sqlalchemy import text
    from vks_api.knowledge_views import PropertyQuery, query_views

    _, service, owner, pid, aid, _, work = _fixture(materials)
    install(work, {"one.md": "# One\n\n[Two](two.md#Two)", "two.md": "# Two"})
    form = PropertyQuery(analysis_set_id=aid, definition={"columns": ["title", "references.resolution_status"]})

    def statuses():
        page = query_views(service, owner, pid, form)
        return [item["values"]["references.resolution_status"] for item in page["items"]]

    initial = statuses()
    assert any(initial)
    hits = service.projections.stats["document-statuses", "hit"]
    assert statuses() == initial
    assert service.projections.stats["document-statuses", "hit"] == hits + 1
    with service.Session.begin() as s:
        s.execute(text("""UPDATE document_reference_index
            SET payload=json_set(payload, '$.reference.excluded', json('true'))
            WHERE analysis_set_id=:aid"""), {"aid": aid})
    assert not any(statuses())
    assert service.projections.stats["document-statuses", "hit"] == hits + 1


def test_library_headers_match_policy_path_and_expire_on_edit(materials, monkeypatch):
    from sqlalchemy import text
    from vks_api.knowledge_views import PropertyQuery, query_views

    _, service, owner, pid, aid, _, work = _fixture(materials)
    install(work, {"one.md": "# One\n\nExample", "two.md": "# Two"})
    form = PropertyQuery(analysis_set_id=aid, definition={"columns": ["title", "system.path", "system.source"]})
    cache = service.projections
    expected = query_views(service, owner, pid, form)
    hits = cache.stats["library-headers", "hit"]
    assert query_views(service, owner, pid, form) == expected
    assert cache.stats["library-headers", "hit"] == hits + 1
    with monkeypatch.context() as patch:
        patch.setattr(cache, "enabled", False)
        assert query_views(service, owner, pid, form) == expected
    with service.Session.begin() as s:
        s.execute(text("UPDATE entity_revision SET name='Changed' WHERE id=:rid"),
                  {"rid": expected["items"][0]["document_revision_id"]})
    updated = query_views(service, owner, pid, form)
    assert any(item["title"] == "Changed" for item in updated["items"])
    assert cache.stats["library-headers", "hit"] == hits + 1
