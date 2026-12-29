import pytest
from sqlalchemy import func, select
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import Analysis, Evidence, Relation, Release, Selection, uid
from vks_api.versioning.models import ProjectCommit

from tests.interactive import test_materials

materials = test_materials.materials


def data(response, status=200):
    assert response.status_code == status, response.text
    return response.json()["data"] if status == 200 else response.json()["error"]


def test_open_workspace_tolerates_eviction_of_a_revision_already_collected(materials, monkeypatch):
    from vks_api.versioning import projection
    from vks_api.versioning.service import VersionService

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    document = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        "# Guide\n\n## First\n\nFirst rule.\n\n## Second\n\nSecond rule.",
    )
    test_materials.activate(service, owner, manager, pid, aid, [document])
    versions = VersionService(service)
    saved = versions.save_named(owner, pid, {"name": "Projection baseline"}, 0, "cache-baseline")
    # Opening an unchanged mounted draft no longer forces a version capture.
    # Explicitly exercise the same projection before and after eviction.
    def projected_revisions():
        from vks_api.versioning.models import ProjectHead

        with service.db() as s:
            view = projection.WorkspaceProjection(service, s, s.get(Analysis, aid), s.get(ProjectHead, pid))
            view._revisions()
            return view.state["entities"]

    assert manager.open(owner, pid)["analysis_set_id"] == aid
    expected = projected_revisions()
    memo = service._v5_revision_projection
    assert len(memo) > 1
    # Keep a hit late in the scan. Earlier misses evict it after collection.
    revision, cached = next(reversed(memo.items()))
    memo.clear()
    memo[revision] = cached
    monkeypatch.setattr(projection, "REVISION_CACHE_ROWS", 1)

    assert projected_revisions() == expected
    assert revision not in memo
    assert manager.open(owner, pid)["analysis_set_id"] == aid
    assert versions.context(owner, pid)["commit_id"] == saved["commit_id"]
    assert len(memo) <= projection.REVISION_CACHE_ROWS


@pytest.mark.asyncio
async def test_named_release_reader_gets_only_authorized_objects_in_rest_and_mcp(materials):
    import os
    import sys
    from pathlib import Path

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from vks_api.models import Artifact, Revision
    from vks_api.versioning.service import VersionService

    from tests.ui.test_frontend_browser import live_api

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    permissions = {"common": None, "source": "requires_source_read", "trace": "requires_trace_read"}
    packages = [
        test_materials.stage(
            service, owner, manager, pid, aid, "documents",
            f"# rule-{key}\n\nVisibility marker {key}.", filename=f"{key}.md", name=key,
        )
        for key in permissions
    ]
    test_materials.activate(service, owner, manager, pid, aid, packages)
    documents = {row["path"].removesuffix(".md"): row for row in test_materials.selected(service, owner, pid, aid)["documents"]}
    with service.db() as s:
        for key in ("source", "trace"):
            rev = s.get(Revision, documents[key]["revision_id"])
            artifact = s.get(Artifact, rev.artifact_id)
            artifact.metadata_json = {**artifact.metadata_json, permissions[key]: True}
    versions = VersionService(service)
    saved = versions.save_named(owner, pid, {"name": "Default reading"}, 0, "permission-version")
    rid, commit = saved["release_id"], saved["commit_id"]
    versions.set_default(owner, pid, rid, "permission-default")
    token = service.create_token(owner, pid, {"name": "Named version reader", "scopes": ["knowledge:read"]})["token"]
    headers = {"Authorization": f"Bearer {token}"}
    endpoint = f"/api/v5/projects/{pid}"
    scope = {"release_id": rid}
    public = documents["common"]["id"]
    for selector in ("default", "latest_saved"):
        facts = data(web.get(endpoint + "/versioning/context", headers=headers, params={"selector": selector}))
        assert facts["release_id"] == rid
    assert [row["stable_id"] for row in data(web.get(endpoint + "/documents", headers=headers, params=scope))] == [public]
    assert "Visibility marker common." in data(web.get(endpoint + f"/documents/{public}", headers=headers, params=scope))["markdown"]
    full = service.create_token(owner, pid, {
        "name": "Full-grant fixed reader", "scopes": ["knowledge:read", "source:read", "trace:read"],
    })["token"]
    excerpt = data(web.get(
        endpoint + f"/documents/{public}/excerpt", headers={"Authorization": f"Bearer {full}"}, params=scope,
    ))
    assert excerpt["scope"]["release_id"] == rid and excerpt["scope"]["commit_id"] == commit
    search = {"query": "Visibility", **scope}
    items = data(web.get(endpoint + "/search", headers=headers, params=search))["items"]
    assert items and {item["document_id"] for item in items} == {public}
    for key in ("source", "trace"):
        hidden = documents[key]["id"]
        data(web.get(endpoint + f"/documents/{hidden}", headers=headers, params=scope), 404)
        data(web.get(endpoint + f"/documents/{hidden}/excerpt", headers=headers, params=scope), 404)
    data(web.get(endpoint + "/history", headers=headers), 403)
    data(web.get(endpoint + f"/commits/{commit}", headers=headers), 403)
    data(web.get(endpoint + f"/documents/{public}", headers=headers, params={"commit_id": commit}), 403)
    data(web.get(f"/api/v5/projects/{projects[1][0]}/versioning/context", headers=headers, params=scope), 404)

    root = Path(__file__).resolve().parents[2]
    with live_api(web.app) as url:
        options = StdioServerParameters(
            command=sys.executable, args=["-m", "vks_api.mcp_gateway", "--profile", "requirements-readonly"],
            env={**os.environ, "PYTHONPATH": str(root / "services/api"), "VKS_API_URL": url, "VKS_TOKEN": token},
        )
        async with stdio_client(options) as (incoming, outgoing), ClientSession(incoming, outgoing) as sdk:
            await sdk.initialize()
            resolved = await sdk.call_tool("get_project_version_context", {"project_id": pid, "selector": "default"})
            assert not resolved.isError and resolved.structuredContent["data"]["release_id"] == rid
            context = {"project_id": pid, **scope}
            matches = await sdk.call_tool("search_version_documents", {**context, "query": "Visibility"})
            assert not matches.isError
            assert {item["document_id"] for item in matches.structuredContent["data"]["items"]} == {public}
            document = await sdk.call_tool("read_version_document", {**context, "document_id": public})
            assert not document.isError and "Visibility marker common." in document.structuredContent["data"]["markdown"]
            unavailable = await sdk.call_tool("read_version_document", {**context, "document_id": documents["source"]["id"]})
            assert unavailable.isError and unavailable.structuredContent["error"]["code"] == "VKS_TARGET_UNAVAILABLE"


def test_recent_baseline_uses_earliest_retained_commit_until_a_version_is_named(materials):
    from vks_api.models import Analysis
    from vks_api.versioning.commits import publish
    from vks_api.versioning.models import RetentionRoot
    from vks_api.versioning.service import VersionService
    from vks_api.versioning.state_tree import StateTree

    _, service, owner, _, projects = materials
    pid, aid = projects[0]
    with service.db() as s:
        tree = StateTree(service.objects, s)
        analysis = s.get(Analysis, aid)
        first = publish(s, service.objects, owner.id, analysis, {
            "settings": {"rules": tree.put_record("initial")},
        }, expected=0, kind="initialize")
        second = publish(s, service.objects, owner.id, analysis, {
            "settings": {"rules": tree.put_record("next")},
        }, expected=1, kind="update")
    versions = VersionService(service)
    assert versions.context(owner, pid, selector="recent_baseline")["commit_id"] == first["commit_id"]
    with service.db() as s:
        s.delete(s.get(RetentionRoot, ("commit", first["commit_id"])))
    assert versions.context(owner, pid, selector="recent_baseline")["commit_id"] == second["commit_id"]


def test_document_links_pin_both_ends_to_the_selected_version(materials):
    from io import BytesIO
    from zipfile import ZipFile

    from vks_api.models import Artifact, Revision
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    bundled = BytesIO()
    with ZipFile(bundled, "w") as archive:
        archive.writestr("source.md", "# 来源规则\n\n见[目标条款](target.md)。")
        archive.writestr("target.md", "# 目标条款\n\n旧版引用对象。")
    staged = test_materials.stage(
        service, owner, manager, pid, aid, "documents", bundled.getvalue(), filename="guide.zip"
    )
    test_materials.activate(service, owner, manager, pid, aid, [staged])
    versions = VersionService(service)
    legacy = manager.checkpoint(owner, pid, aid, "旧引用基线", "legacy-links")
    named = versions.save_named(owner, pid, {"name": "引用基线"}, 0, "links-a")
    catalog = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"]
    source = next(doc for doc in catalog if doc["name"] == "来源规则")
    target = next(doc for doc in catalog if doc["name"] == "目标条款")
    headers = {
        "Authorization": "Bearer "
        + service.create_token(
            owner, pid, {"name": "links", "scopes": ["knowledge:read", "source:read", "trace:read"]}
        )["token"]
    }
    base = f"/api/v5/projects/{pid}/documents"

    def links(doc, scope):
        return data(web.get(f"{base}/{doc['id']}/links", headers=headers, params=scope))["items"]

    pinned = {"release_id": named["release_id"]}
    assert [(row["direction"], row["target_document_id"]) for row in links(source, pinned)] == [
        ("outgoing", target["id"])
    ]
    assert [(row["direction"], row["target_document_id"]) for row in links(target, pinned)] == [
        ("incoming", source["id"])
    ]
    edit = versions.save_document(
        owner,
        pid,
        source["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": source["revision_id"],
            "markdown": "# 来源规则\n\n本版取消引用。",
            "locked_section_ids": [],
        },
        "1",
        1,
        "links-b",
    )
    assert links(source, {"commit_id": edit["commit"]["commit_id"]}) == []
    assert links(source, pinned)[0]["target_document_id"] == target["id"]
    compared = data(
        web.post(
            f"/api/v5/projects/{pid}/comparisons",
            headers=headers,
            json={"from_release": legacy["id"], "to_commit": edit["commit"]["commit_id"]},
        )
    )
    # Slow storage can send the same comparison to the background worker.
    if "job_id" in compared:
        assert compared["state"] == "queued"
        service.process_job(compared["job_id"])
        compared = data(web.get(f"/api/v5/projects/{pid}/comparisons/{compared['job_id']}", headers=headers))
    removed = {change["collection"] for change in compared["items"] if change["change_kind"] == "removed"}
    assert {"relations", "references"} <= removed
    token = service.create_token(owner, pid, {"name": "Limited links", "scopes": ["knowledge:read"]})["token"]
    reader = {"Authorization": f"Bearer {token}"}
    endpoint = f"{base}/{source['id']}/links"
    for scope in (pinned, {"release_id": legacy["id"]}):
        result = data(web.get(endpoint, headers=reader, params=scope))
        assert result["total"] == 1
        assert result["items"][0]["target_document_id"] == target["id"]
    with service.db() as s:
        rev = s.get(Revision, target["revision_id"])
        artifact = s.get(Artifact, rev.artifact_id)
        artifact.metadata_json = {**artifact.metadata_json, "requires_source_read": True}
    for scope in (pinned, {"release_id": legacy["id"]}):
        result = data(web.get(endpoint, headers=reader, params=scope))
        assert result["total"] == 0 and result["items"] == []
    data(web.get(f"{base}/{target['id']}/links", headers=reader, params=pinned), 404)


def test_compares_shared_views_from_a_legacy_saved_workspace(materials, monkeypatch):
    from vks_api.knowledge_views import ViewWrite, save_view
    from vks_api.versioning import comparison_jobs
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    staged = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 原文\n\n核对保存版。")
    test_materials.activate(service, owner, manager, pid, aid, [staged])

    def save(name, visibility="project", previous=None, definition=None):
        identity = {key: previous[key] for key in ("view_id", "row_version")} if previous else {}
        return save_view(service, owner, pid, ViewWrite(
            name=name, visibility=visibility, definition=definition or {}, **identity,
        ), name + ("-update" if previous else "-create"))

    earlier = manager.checkpoint(owner, pid, aid, "更早的保存版", "views-earlier")
    unchanged = save("未改的共享视图")
    changed = save("原来的共享视图")
    private = save("专属视图", "private")
    pinned = save("钉在更早版本的视图", definition={"scope": {"mode": "frozen", "release_id": earlier["id"]}})
    legacy = manager.checkpoint(
        owner, pid, aid, "带视图的手册", "views-legacy",
        saved_views=[{key: view[key] for key in ("view_id", "row_version")}
                     for view in (unchanged, changed, private, pinned)],
    )
    renamed = save("更新后的共享视图", previous=changed)
    save(pinned["name"], previous=pinned)
    versions = VersionService(service)
    named = versions.save_named(owner, pid, {"name": "工作区记录"}, 0, "views-current")
    token = service.create_token(owner, pid, {
        "name": "Views comparison", "scopes": ["knowledge:read", "source:read", "trace:read"],
    })["token"]
    headers = {"Authorization": f"Bearer {token}"}
    url = f"/api/v5/projects/{pid}/comparisons"
    pair = {"from_release": legacy["id"], "to_commit": named["commit_id"]}

    compared = data(web.post(url, headers=headers, json=pair))
    assert compared["algorithm"] == "legacy-selection-v1"
    changes = {item["stable_id"]: item for item in compared["items"] if item["collection"] == "shared_views"}
    assert changes.keys() == {changed["view_id"], pinned["view_id"]}
    assert changes[changed["view_id"]]["title"] == renamed["name"]
    assert all(item["change_kind"] == "modified" for item in changes.values())

    monkeypatch.setattr(comparison_jobs, "LEGACY_ROWS", 0)
    task = data(web.post(url, headers=headers, json=pair))
    service.process_job(task["job_id"])
    assert data(web.get(f"{url}/{task['job_id']}", headers=headers)) == compared

    with service.db() as session:
        archived = session.get(Release, legacy["id"])
        assert archived.manifest_sha256 == legacy["manifest_sha256"]
        assert archived.manifest_json["knowledge_saved_views"] == legacy["manifest"]["knowledge_saved_views"]


def test_project_restores_a_different_workspace_projection(materials):
    from vks_api.knowledge import KnowledgeService
    from vks_api.materials import StudioWorkspace
    from vks_api.versioning.restore import RestoreService
    from vks_api.versioning.service import VersionService

    _, service, owner, manager, projects = materials
    pid, original_aid = projects[0]
    staged = test_materials.stage(service, owner, manager, pid, original_aid, "documents", "# 操作\n\n状态 A")
    test_materials.activate(service, owner, manager, pid, original_aid, [staged])
    doc = InteractiveKnowledgeService(service).catalog(owner, pid, original_aid)["documents"][0]
    versions = VersionService(service)
    saved = versions.save_named(owner, pid, {"name": "状态 A"}, 0, "snapshot-a")
    copied = KnowledgeService(service).clone(owner, pid, original_aid, "切换工作区", "clone-test")
    with service.db() as s:
        workspace = s.get(StudioWorkspace, pid)
        workspace.analysis_set_id = copied["id"]
        workspace.row_version += 1
    generation = versions.context(owner, pid)["workspace_generation"]
    edit = versions.save_document(
        owner,
        pid,
        doc["id"],
        {
            "analysis_set_id": copied["id"],
            "base_revision_id": doc["revision_id"],
            "markdown": "# 操作\n\n状态 B",
            "locked_section_ids": [],
        },
        "1",
        generation,
        "snapshot-b",
    )["commit"]
    restoration = RestoreService(versions)
    plan = restoration.prepare(owner, pid, saved["commit_id"], "project", None, edit["workspace_generation"])
    result = restoration.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "restore-a")
    assert result["parent_id"] == edit["commit_id"] and result["restore_source_id"] == saved["commit_id"]
    assert versions.document(owner, pid, doc["id"], commit_id=result["commit_id"])["markdown"].endswith("状态 A")
    assert versions.document(owner, pid, doc["id"], commit_id=edit["commit_id"])["markdown"].endswith("状态 B")
    with service.db() as s:
        assert s.get(StudioWorkspace, pid).analysis_set_id == original_aid


def test_historical_answer_uses_only_allowed_originals_and_validates_model_citations(materials, monkeypatch):
    import json

    from vks_api import ai_gateway
    from vks_api.models import Artifact, Revision
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    staged = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 收费约定\n\n旧版收费条款为甲。")
    test_materials.activate(service, owner, manager, pid, aid, [staged])
    source = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    original = versions.save_named(owner, pid, {"name": "历史问答"}, 0, "ai-a")
    versions.save_document(
        owner,
        pid,
        source["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": source["revision_id"],
            "markdown": "# 收费约定\n\n新版收费条款为乙。",
            "locked_section_ids": [],
        },
        "1",
        1,
        "ai-b",
    )
    token = service.create_token(
        owner, pid, {"name": "问答", "scopes": ["knowledge:read", "source:read", "trace:read"]}
    )["token"]
    endpoint = f"/api/v5/projects/{pid}/answer"
    headers = {"Authorization": f"Bearer {token}"}
    arguments = {"question": "请说明收费条款", "release_id": original["release_id"]}
    assert data(web.post(endpoint, headers=headers, json=arguments), 503)["code"] == "VKS_MODEL_NOT_CONFIGURED"
    with service.db() as s:
        s.add(
            ai_gateway.ModelPolicy(
                project_id=pid,
                settings=ai_gateway.PolicyInput(
                    enabled=True, allow_external=True, allow_source=True, model_id="fixture"
                ).model_dump(),
            )
        )
    sent = []
    choose_wrong = False

    def model(_config, body):
        evidence = json.loads(body["input"][-1]["content"])["excerpts"]
        assert evidence and all("新版收费条款为乙" not in item["excerpt"] for item in evidence)
        assert any("旧版收费条款为甲" in item["excerpt"] for item in evidence)
        sent.extend(evidence)
        cited = uid() if choose_wrong else evidence[0]["revision_id"]
        return {
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": json.dumps({"answer": "旧版收费条款为甲。", "revision_ids": [cited]}),
                        }
                    ],
                }
            ],
            "usage": {"input_tokens": 20, "output_tokens": 10},
        }

    monkeypatch.setattr(ai_gateway, "request_model", model)
    answer = data(web.post(endpoint, headers=headers, json=arguments))
    assert answer["scope"]["root_hash"] == original["root_hash"]
    assert answer["sources"][0]["document_id"] == source["id"]
    choose_wrong = True
    assert data(web.post(endpoint, headers=headers, json=arguments), 409)["code"] == "VKS_INVALID_EVIDENCE"
    with service.db() as s:
        s.get(Artifact, s.get(Revision, sent[0]["revision_id"]).artifact_id).sensitivity = "confidential"
    sent.clear()
    assert data(web.post(endpoint, headers=headers, json=arguments))["sources"] == []
    assert not sent


def test_cross_workspace_document_restore_copies_relations_and_evidence(materials):
    from vks_api.knowledge import KnowledgeService
    from vks_api.materials import StudioWorkspace
    from vks_api.models import Revision
    from vks_api.versioning.restore import RestoreService
    from vks_api.versioning.service import VersionService

    _, service, owner, manager, projects = materials
    pid, initial_aid = projects[0]
    staged = test_materials.stage(service, owner, manager, pid, initial_aid, "documents", "# A\n\n## 核对\n\n状态甲")
    test_materials.activate(service, owner, manager, pid, initial_aid, [staged])
    doc = InteractiveKnowledgeService(service).catalog(owner, pid, initial_aid)["documents"][0]
    section_id = service.get_document(owner, doc["id"], doc["revision_id"])["sections"][0]["entity_revision_id"]
    proof_id, relation_id = uid(), uid()
    with service.db() as s:
        origin = s.get(Revision, section_id)
        s.add(
            Evidence(
                id=proof_id,
                project_id=pid,
                analysis_set_id=initial_aid,
                artifact_id=origin.artifact_id,
                stable_key="verified-fixture",
                evidence_kind="manual",
                content_sha256=origin.content_sha256,
                excerpt="保留的证据",
            )
        )
        s.add(
            Relation(
                id=relation_id,
                project_id=pid,
                analysis_set_id=initial_aid,
                from_revision_id=doc["revision_id"],
                to_revision_id=section_id,
                relation_type="depends_on",
                evidence_ids=[proof_id],
                manual_lock=True,
            )
        )
    versions = VersionService(service)
    saved = versions.save_named(owner, pid, {"name": "关联基线"}, 0, "linked-a")
    active = KnowledgeService(service).clone(owner, pid, initial_aid, "复制工作区", "linked-clone")["id"]
    with service.db() as s:
        workspace = s.get(StudioWorkspace, pid)
        workspace.analysis_set_id = active
        workspace.row_version += 1
    generation = versions.context(owner, pid)["workspace_generation"]
    edit = versions.save_document(
        owner,
        pid,
        doc["id"],
        {
            "analysis_set_id": active,
            "base_revision_id": doc["revision_id"],
            "markdown": "# A\n\n## 核对\n\n状态乙",
            "locked_section_ids": [],
        },
        "1",
        generation,
        "linked-b",
    )["commit"]
    restore = RestoreService(versions)
    plan = restore.prepare(owner, pid, saved["commit_id"], "document", doc["id"], edit["workspace_generation"])
    result = restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "linked-restore")
    assert versions.document(owner, pid, doc["id"], commit_id=result["commit_id"])["markdown"].endswith("状态甲")
    with service.db() as s:
        assert s.get(StudioWorkspace, pid).analysis_set_id == active
        restored = s.scalar(
            select(Relation).where(
                Relation.analysis_set_id == active,
                Relation.relation_type == "depends_on",
            )
        )
        assert restored.manual_lock and restored.id != relation_id and restored.from_revision_id == doc["revision_id"]
        copied = s.get(Evidence, restored.evidence_ids[0])
        assert copied.id != proof_id and copied.analysis_set_id == active and copied.excerpt == "保留的证据"
        assert s.get(Relation, relation_id).evidence_ids == [proof_id]


def test_real_http_document_history_naming_replay_and_comparison(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    staged = test_materials.stage(service, owner, manager, pid, aid, "documents", "# 文档\n\n第一版正文")
    test_materials.activate(service, owner, manager, pid, aid, [staged])
    legacy = manager.checkpoint(owner, pid, aid, "4.1 保存版本", uid())
    doc = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]
    sid, rid = doc["id"], doc["revision_id"]
    base = f"/api/v5/projects/{pid}"
    token = service.create_token(
        owner,
        pid,
        {
            "name": "5.0 API test",
            "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"],
        },
    )["token"]
    headers = {"Authorization": f"Bearer {token}"}

    def counts():
        with service.db() as s:
            return {
                model.__name__: s.scalar(select(func.count()).select_from(model))
                for model in (Analysis, Evidence, Relation, Selection)
            }

    before = counts()
    assert data(web.get(base + "/versioning/context", headers=headers))["workspace_generation"] == 0
    name_headers = {**headers, "If-Match": "0", "Idempotency-Key": "name-once"}
    named = data(web.post(base + "/versions", headers=name_headers, json={"name": "第一版"}))
    assert named["storage_format"] == "state_root" and "manifest_sha256" not in named
    assert counts() == before
    assert data(web.post(base + "/versions", headers=name_headers, json={"name": "第一版"})) == named
    current = data(web.get(base + "/versioning/context", headers=headers))
    change_headers = {
        **headers,
        "If-Match": str(current["workspace_generation"]),
        "X-Document-Version": "1",
        "Idempotency-Key": "edit-once",
    }
    update = {"analysis_set_id": aid, "base_revision_id": rid, "markdown": "# 文档\n\n第二版正文"}
    edited = data(web.put(base + f"/documents/{sid}/draft", headers=change_headers, json=update))
    assert edited["commit"]["parent_id"] == named["commit_id"] and edited["revision_id"] != rid
    assert data(web.put(base + f"/documents/{sid}/draft", headers=change_headers, json=update)) == edited
    stale = data(
        web.put(base + f"/documents/{sid}/draft", headers={**change_headers, "Idempotency-Key": "stale"}, json=update),
        412,
    )
    assert stale["code"] == "VKS_VERSION_CONFLICT"

    for locator in (
        f"release_id={named['release_id']}",
        f"commit_id={named['commit_id']}",
        f"release_id={legacy['id']}",
    ):
        old = data(web.get(base + f"/documents/{sid}?{locator}", headers=headers))
        assert old["read_only"] and old["entity_revision_id"] == rid
        assert "第一版正文" in old["markdown"]
    new = data(web.get(base + f"/documents/{sid}?commit_id={edited['commit']['commit_id']}", headers=headers))
    assert "第二版正文" in new["markdown"]
    values = {"from_commit": named["commit_id"], "to_commit": edited["commit"]["commit_id"]}
    diff = data(web.post(base + "/comparisons", headers=headers, json=values))
    assert any(row["stable_id"] == sid and row["change_kind"] == "modified" for row in diff["items"])
    history = data(web.get(base + "/history?limit=2", headers=headers))
    older = data(web.get(base + "/history", headers=headers, params={"after": history["next_cursor"]}))
    assert len(history["items"]) + len(older["items"]) == 4
    assert len(data(web.get(base + f"/objects/{sid}/history", headers=headers))["items"]) == 2
    plan_headers = {**headers, "If-Match": str(edited["commit"]["workspace_generation"])}
    plan = data(
        web.post(
            base + "/restore-plans",
            headers=plan_headers,
            json={
                "commit_id": named["commit_id"],
                "scope_kind": "document",
                "target_id": sid,
            },
        )
    )
    assert plan["changes"]["entities"] > 0
    confirmation = {"fingerprint": plan["fingerprint"]}
    apply_headers = {**headers, "Idempotency-Key": "apply-restore"}
    apply_path = base + f"/restore-plans/{plan['plan_id']}/apply"
    restored = data(web.post(apply_path, headers=apply_headers, json=confirmation))
    assert restored["parent_id"] == edited["commit"]["commit_id"]
    assert restored["restore_source_id"] == named["commit_id"]
    assert data(web.post(apply_path, headers=apply_headers, json=confirmation)) == restored
    assert (
        data(
            web.post(
                base + "/restore-plans",
                headers=plan_headers,
                json={
                    "commit_id": named["commit_id"],
                    "scope_kind": "project",
                },
            ),
            412,
        )["code"]
        == "VKS_VERSION_CONFLICT"
    )
    historical_b = data(web.get(base + f"/documents/{sid}?commit_id={edited['commit']['commit_id']}", headers=headers))
    assert "第二版正文" in historical_b["markdown"]
    current_doc = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]
    assert current_doc["revision_id"] == rid
    with service.db() as s:
        release = s.get(Release, named["release_id"])
        assert release.analysis_set_id is None and release.manifest_json is None and release.manifest_sha256 is None
        assert s.get(Release, legacy["id"]).manifest_sha256 == legacy["manifest_sha256"]
        assert len(s.scalars(select(ProjectCommit)).all()) == 3


def test_frozen_prototype_and_offline_library_read_exact_version(materials, tmp_path):
    from vks_api.knowledge import KnowledgeService
    from vks_api.materials import StudioWorkspace
    from vks_api.versioning.restore import RestoreService
    from vks_api.versioning.service import VersionService
    from vks_connect.library import Library, decode_envelope

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    first_prototype = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "prototype",
        "<title>第一版</title><main>原型 A</main>",
    )
    first_document = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        "# 手册\n\n原文 A",
    )
    test_materials.activate(service, owner, manager, pid, aid, [first_prototype, first_document])
    versions = VersionService(service)
    named = versions.save_named(owner, pid, {"name": "历史样本"}, 0, "named-a")
    aid = KnowledgeService(service).clone(owner, pid, aid, "原型工作区", "prototype-workspace")["id"]
    with service.db() as s:
        workspace = s.get(StudioWorkspace, pid)
        workspace.analysis_set_id = aid
        workspace.row_version += 1
    newer = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "prototype",
        "<title>第二版</title><main>原型 B</main>",
        package_id=first_prototype["package_id"],
    )
    test_materials.activate(service, owner, manager, pid, aid, [newer])
    token = service.create_token(
        owner,
        pid,
        {
            "name": "5.0 fixed reader",
            "scopes": ["knowledge:read", "knowledge:export", "source:read", "trace:read"],
        },
    )["token"]
    headers = {"Authorization": f"Bearer {token}"}
    base = f"/api/v5/projects/{pid}"
    query = "release_id=" + named["release_id"]
    response = data(web.get(base + "/prototypes?" + query, headers=headers))
    [package] = response["items"]
    assert package["id"] == first_prototype["artifact_id"]
    content = web.get(base + f"/prototypes/{package['id']}/content?" + query, headers=headers)
    assert content.status_code == 200 and "原型 A" in content.content.decode()
    assert "原型 B" not in content.content.decode()
    artifact = web.get(base + "/exports/readonly?" + query, headers=headers)
    assert artifact.status_code == 200, artifact.text
    _, exported = decode_envelope(artifact.content)
    assert exported["schema_version"] == 2 and exported["snapshot"]["root_hash"] == named["root_hash"]
    assert exported["snapshot"]["sha256"] != exported["snapshot"]["root_hash"]
    assert "原型 A" in exported["prototypes"][0]["html"]
    assert exported["documents"][0]["markdown"].endswith("原文 A")
    path = tmp_path / "独立成品.html"
    path.write_bytes(artifact.content)
    library = Library(path, "f" * 64, exported)
    assert library.context()["root_hash"] == named["root_hash"]
    current = versions.context(owner, pid)
    restore = RestoreService(versions)
    plan = restore.prepare(
        owner,
        pid,
        named["commit_id"],
        "prototype",
        first_prototype["package_id"],
        current["workspace_generation"],
    )
    result = restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "restore-exact-prototype")
    assert result["parent_id"] == current["commit_id"]
    current_query = "commit_id=" + result["commit_id"]
    replay = web.get(base + f"/prototypes/{first_prototype['artifact_id']}/content?" + current_query, headers=headers)
    assert replay.status_code == 200 and "原型 A" in replay.content.decode()
    with service.db() as s:
        assert s.get(StudioWorkspace, pid).analysis_set_id == aid


async def test_official_sdk_uses_fixed_state_root_and_readonly_profile(materials, monkeypatch):
    import os
    import sys
    from pathlib import Path

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from vks_api.versioning import comparison_jobs
    from vks_api.versioning import restore as restore_module
    from vks_api.versioning.service import VersionService

    from tests.ui.test_frontend_browser import live_api

    monkeypatch.setattr(restore_module, "BACKGROUND_RECORDS", 1)

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    staged = test_materials.stage(service, owner, manager, pid, aid, "documents", "# MCP\n\n固定版本原文")
    test_materials.activate(service, owner, manager, pid, aid, [staged])
    doc = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]
    token = service.create_token(
        owner,
        pid,
        {"name": "SDK fixture", "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"]},
    )["token"]
    root = Path(__file__).resolve().parents[2]
    common = {"project_id": pid}

    with live_api(web.app) as url:
        env = {**os.environ, "PYTHONPATH": str(root / "services/api"), "VKS_API_URL": url, "VKS_TOKEN": token}
        options = StdioServerParameters(command=sys.executable, args=["-m", "vks_api.mcp_gateway"], env=env)
        async with stdio_client(options) as (incoming, outgoing), ClientSession(incoming, outgoing) as client:
            await client.initialize()
            named = await client.call_tool(
                "save_named_version",
                {
                    **common,
                    "name": "SDK 固定版",
                    "workspace_generation": 0,
                    "idempotency_key": "sdk-named",
                },
            )
            assert not named.isError, named.structuredContent
            release = named.structuredContent["data"]
            edited = VersionService(service).save_document(
                owner,
                pid,
                doc["id"],
                {"analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": "# MCP\n\n新版正文"},
                "1",
                VersionService(service).context(owner, pid)["workspace_generation"],
                "sdk-edit",
            )["commit"]
            monkeypatch.setattr(comparison_jobs, "FOREGROUND_SECONDS", -1)
            queued = await client.call_tool(
                "compare_versions", {**common, "from_commit": release["commit_id"], "to_commit": edited["commit_id"]},
            )
            assert not queued.isError, queued.structuredContent
            comparison = queued.structuredContent["data"]
            assert comparison["state"] == "queued"
            service.process_job(comparison["job_id"])
            result = await client.call_tool("get_version_comparison", {**common, "job_id": comparison["job_id"]})
            assert not result.isError, result.structuredContent
            assert any(item["stable_id"] == doc["id"] for item in result.structuredContent["data"]["items"])
            planned = await client.call_tool(
                "prepare_version_restore",
                {
                    **common,
                    "commit_id": release["commit_id"],
                    "scope_kind": "project",
                    "workspace_generation": edited["workspace_generation"],
                },
            )
            assert not planned.isError, planned.structuredContent
            plan = planned.structuredContent["data"]
            applied = await client.call_tool(
                "apply_version_restore",
                {
                    **common,
                    "plan_id": plan["plan_id"],
                    "fingerprint": plan["fingerprint"],
                    "idempotency_key": "sdk-restore",
                },
            )
            assert not applied.isError, applied.structuredContent
            queued = applied.structuredContent["data"]
            assert queued["job_state"] == "queued"
            service.process_job(queued["job_id"])
            status = await client.call_tool("get_job", {**common, "job_id": queued["job_id"]})
            assert not status.isError, status.structuredContent
            job = status.structuredContent["data"]
            assert job["state"] == "succeeded"
            refs = job["result_refs"]
            assert len(refs) == 1 and refs[0]["kind"] == "version_commit"
            restored = await client.call_tool("get_project_version_context", {**common, "commit_id": refs[0]["id"]})
            assert not restored.isError, restored.structuredContent
            assert restored.structuredContent["data"]["parent_id"] == edited["commit_id"]
        readonly_options = options.model_copy(update={"args": [*options.args, "--profile", "requirements-readonly"]})
        async with stdio_client(readonly_options) as (incoming, outgoing), ClientSession(incoming, outgoing) as client:
            await client.initialize()
            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert "read_version_document" in tools and "save_named_version" not in tools
            context = await client.call_tool("get_project_version_context", common)
            assert not context.isError, context.structuredContent
            fixed = context.structuredContent["data"]
            assert fixed["release_id"] == release["release_id"] and fixed["root_hash"] == release["root_hash"]
            readback = await client.call_tool(
                "read_version_document",
                {
                    **common,
                    "release_id": fixed["release_id"],
                    "document_id": doc["id"],
                },
            )
            assert not readback.isError, readback.structuredContent
            assert readback.structuredContent["data"]["markdown"].endswith("固定版本原文")
            search = await client.call_tool(
                "search_version_documents",
                {**common, "release_id": fixed["release_id"], "query": "固定版本原文", "retrieval_mode": "hybrid"},
            )
            assert not search.isError, search.structuredContent
            assert search.structuredContent["data"]["degraded_reason"] == "embedding_disabled"
            hits = search.structuredContent["data"]["items"]
            assert hits and {hit["document_id"] for hit in hits} == {doc["id"]}


def test_document_save_reprojects_evidence_when_its_source_metadata_changes(materials):
    from sqlalchemy import select
    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.models import Artifact, Entity, Evidence, Relation, Revision, Selection, uid
    from vks_api.versioning.service import VersionService
    from vks_api.versioning.state_tree import StateTree

    _web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    prepared = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# 流程\n\n## 规则\n\n条款甲\n\n## 例外\n\n条款乙"
    )
    test_materials.activate(service, owner, manager, pid, aid, [prepared])
    selected = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]
    proof_id, relation_id = uid(), uid()
    with service.db() as s:
        revisions = list(
            s.scalars(
                select(Revision)
                .join(Selection, Selection.entity_revision_id == Revision.id)
                .join(Entity, Entity.id == Revision.entity_id)
                .where(Selection.analysis_set_id == aid, Entity.type == "section")
            )
        )
        artifact = s.get(Artifact, revisions[0].artifact_id)
        artifact_id = artifact.id
        s.add(
            Evidence(
                id=proof_id,
                project_id=pid,
                analysis_set_id=aid,
                artifact_id=artifact_id,
                stable_key="evidence-for-exact-capture",
                evidence_kind="manual",
                content_sha256=artifact.sha256,
                excerpt="条款甲",
            )
        )
        s.add(
            Relation(
                id=relation_id,
                project_id=pid,
                analysis_set_id=aid,
                from_revision_id=revisions[0].id,
                to_revision_id=revisions[1].id,
                relation_type="depends_on",
                evidence_ids=[proof_id],
            )
        )

    versions = VersionService(service)
    before = versions.context(owner, pid)
    with service.db() as s:
        row = s.get(Artifact, artifact_id)
        row.metadata_json = {**row.metadata_json, "requires_source_read": True}
    after = versions.save_document(
        owner,
        pid,
        selected["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": selected["revision_id"],
            "markdown": "# 流程\n\n## 规则\n\n更新后的条款甲\n\n## 例外\n\n条款乙",
        },
        "1",
        before["workspace_generation"],
        "updated-source",
    )["commit"]
    with service.db() as s:
        tree = StateTree(service.objects, s)
        old_proof = tree.find(pid, before["root_hash"], "evidence", proof_id)
        new_proof = tree.find(pid, after["root_hash"], "evidence", proof_id)
        updated_artifact = tree.find(pid, after["root_hash"], "artifacts", artifact_id)
        assert new_proof != old_proof
        assert updated_artifact in tree._load(new_proof)["dependencies"]
        assert tree.record(new_proof)["excerpt"] == "条款甲"
        relation = tree.find(pid, after["root_hash"], "relations", relation_id)
        assert new_proof in tree._load(relation)["dependencies"]


def test_project_document_writes_equal_full_capture_after_removal_and_untracked_edit(materials, monkeypatch):
    from sqlalchemy import text
    from vks_api.models import Revision
    from vks_api.project_tools import DocumentWrite, ProjectTools
    from vks_api.versioning.models import ProjectHead
    from vks_api.versioning.projection import WorkspaceProjection
    from vks_api.versioning.state_tree import StateTree
    from tests.interactive.test_document_navigation import zip_docs

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    pack = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        zip_docs([("edit.md", "# Edit\n\n## Rule\n\nOld\n\n## Note\n\nRefer to [source](source.md)."),
                  ("source.md", "# Source\n\n## Other\n\nSame")]), filename="docs.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [pack])
    documents = {v["name"]: v for v in test_materials.selected(service, owner, pid, aid)["documents"]}
    document = documents["Edit"]["id"]
    proof = uid()
    with service.db() as s:
        row = s.get(Revision, documents["Source"]["revision_id"])
        s.add(Evidence(id=proof, project_id=pid, analysis_set_id=aid, artifact_id=row.artifact_id,
                       stable_key=proof, evidence_kind="manual", content_sha256=row.content_sha256,
                       excerpt="Same", claim="old"))

    tools = ProjectTools(service)
    incremental = []
    original = WorkspaceProjection._changed_entities

    def observe(self):
        result = original(self)
        incremental.append(result)
        return result

    monkeypatch.setattr(WorkspaceProjection, "_changed_entities", observe)

    def save(n, markdown):
        with service.Session() as s:
            rid = s.get(Selection, (aid, document)).entity_revision_id
            version = s.get(Revision, rid).metadata_json.get("row_version", 1)
        form = DocumentWrite(analysis_set_id=aid, document_id=document, base_revision_id=rid,
                             row_version=version, markdown=markdown)
        result = tools.save_document(owner, pid, form, f"document-{n}")
        assert tools.save_document(owner, pid, form, f"document-{n}") == result
        with service.db() as s:
            view = WorkspaceProjection(service, s, s.get(Analysis, aid), s.get(ProjectHead, pid))
            assert view.changes() == {}
            tree = StateTree(service.objects, s)
            return tree.record(tree.find(pid, view.previous, "evidence", proof))["claim"]

    assert save(1, "# Edit\n\n## Rule\n\nNew\n\n## Note\n\nRefer to [source](source.md).") == "old"
    assert save(2, "# Edit\n\n## Rule\n\nNew") == "old"
    assert len(incremental) == 1 and document in incremental[0] and documents["Source"]["id"] not in incremental[0]
    with service.engine.begin() as connection:
        connection.execute(text("UPDATE evidence SET claim='revised' WHERE id=:proof"), {"proof": proof})
    assert save(3, "# Edit\n\n## Rule\n\nChanged again") == "revised"
    assert len(incremental) == 1


def test_unchanged_selection_rechecks_revision_and_artifact_before_reusing_state(materials):
    from vks_api.models import Artifact, Revision
    from vks_api.versioning.service import VersionService
    from vks_api.versioning.state_tree import StateTree

    from tests.interactive.test_document_navigation import zip_docs

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    pack = test_materials.stage(
        service, owner, manager, pid, aid, "documents",
        zip_docs([("edited.md", "# 可编辑"), ("fixed.md", "# 保留旧原文")]),
        filename="资料.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [pack])
    documents = {item["name"]: item for item in test_materials.selected(service, owner, pid, aid)["documents"]}
    edited, unchanged = documents["可编辑"], documents["保留旧原文"]
    versions = VersionService(service)
    named = versions.save_named(owner, pid, {"name": "原版"}, 0, "original")

    def save(number, previous_revision):
        return versions.save_document(
            owner, pid, edited["id"],
            {
                "analysis_set_id": aid, "base_revision_id": previous_revision,
                "markdown": f"# 可编辑\n\n第 {number} 次更新。",
            },
            str(number), number, f"edit-{number}",
        )

    warmed = save(1, edited["revision_id"])
    with service.db() as s:
        revision = s.get(Revision, unchanged["revision_id"])
        artifact_id = revision.artifact_id
        revision.metadata_json = {**revision.metadata_json, "projection_marker": "revised"}
    revised = save(2, warmed["revision_id"])
    with service.db() as s:
        artifact = s.get(Artifact, artifact_id)
        artifact.metadata_json = {**artifact.metadata_json, "requires_source_read": True}
    reclassified = save(3, revised["revision_id"])
    with service.db() as s:
        tree = StateTree(service.objects, s)
        original_key = tree.find(pid, named["root_hash"], "entities", unchanged["id"])
        changed_key = tree.find(pid, revised["commit"]["root_hash"], "entities", unchanged["id"])
        classified_key = tree.find(pid, reclassified["commit"]["root_hash"], "entities", unchanged["id"])
        artifact_key = tree.find(pid, reclassified["commit"]["root_hash"], "artifacts", artifact_id)
        assert "projection_marker" not in tree.record(original_key)["metadata_json"]
        assert tree.record(changed_key)["metadata_json"]["projection_marker"] == "revised"
        assert tree.record(classified_key)["id"] == unchanged["revision_id"]
        assert classified_key != changed_key
        assert artifact_key in tree._load(classified_key)["dependencies"]
        assert tree.record(artifact_key)["metadata_json"]["requires_source_read"] is True


def test_full_object_volume_rolls_back_version_and_allows_same_request_retry(materials, monkeypatch):
    import errno
    import hashlib

    from sqlalchemy import select
    from vks_api import object_store
    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.models import Artifact
    from vks_api.object_store import ObjectCatalog
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    original = "# 规则\n\n旧正文。"
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", original)
    test_materials.activate(service, owner, manager, pid, aid, [package])
    selected = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    head = versions.context(owner, pid)
    tool = service.create_token(
        owner,
        pid,
        {"name": "存储故障测试", "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"]},
    )["token"]
    markdown = "# 规则\n\n" + "改变后的条款。\n" * 2000
    object_key = hashlib.sha256(markdown.encode()).hexdigest()
    base = f"/api/v5/projects/{pid}"
    location = f"{base}/documents/{selected['id']}/draft"
    headers = {
        "Authorization": f"Bearer {tool}",
        "If-Match": str(head["workspace_generation"]),
        "X-Document-Version": "1",
        "Idempotency-Key": "volume-fault",
    }
    payload = {"analysis_set_id": aid, "base_revision_id": selected["revision_id"], "markdown": markdown}
    replace = object_store.os.replace

    def failing_replace(source, target):
        if target.parent.name == object_key[:2] and target.name.startswith(object_key[2:] + "."):
            raise OSError(errno.ENOSPC, "injected object volume capacity failure")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(object_store.os, "replace", failing_replace)
        rejected = web.put(location, json=payload, headers=headers)
        assert rejected.status_code == 507
        assert rejected.json()["error"]["code"] == "VKS_STORAGE_FULL"

    assert versions.context(owner, pid)["commit_id"] == head["commit_id"]
    assert versions.document(owner, pid, selected["id"], commit_id=head["commit_id"])["markdown"] == original
    with service.db() as s:
        assert s.get(ObjectCatalog, object_key) is None
        assert s.scalar(select(Artifact.id).where(Artifact.object_key == object_key)) is None

    result = data(web.put(location, json=payload, headers=headers))
    assert result["commit"]["parent_id"] == head["commit_id"]
    actual = versions.document(owner, pid, selected["id"], commit_id=result["commit"]["commit_id"])
    assert actual["markdown"] == markdown


def test_legacy_version_restores_into_an_empty_converted_workspace(materials):
    from vks_api.materials import RestoreMaterialVersion, StudioWorkspace
    from vks_api.versioning.service import VersionService

    _web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    markdown = "# 历史手册\n\n旧版精确正文。"
    pack = test_materials.stage(service, owner, manager, pid, aid, "documents", markdown)
    test_materials.activate(service, owner, manager, pid, aid, [pack])
    legacy = manager.checkpoint(owner, pid, aid, "原始 4.1 保存版", "legacy-checkpoint")
    document = test_materials.selected(service, owner, pid, aid)["documents"][0]
    empty = service.create_analysis(owner, pid, {"name": "转换后空工作区"}, "empty")
    service.catalogue_writes = True
    with service.db() as s:
        workspace = s.get(StudioWorkspace, pid)
        workspace.analysis_set_id = empty["id"]
        workspace.row_version += 1
    versions = VersionService(service)
    before = versions.context(owner, pid)
    plan = RestoreMaterialVersion(analysis_set_id=empty["id"], release_id=legacy["id"])
    result = manager.restore(owner, pid, plan, str(empty["selection_version"]), "restore-legacy")
    after = versions.context(owner, pid)
    assert after["commit_id"] != before["commit_id"]
    assert manager.restore(owner, pid, plan, str(empty["selection_version"]), "restore-legacy") == result
    assert versions.document(owner, pid, document["id"], commit_id=after["commit_id"])["markdown"] == markdown
    assert versions.document(owner, pid, document["id"], release_id=legacy["id"])["markdown"] == markdown


def test_document_restore_rejects_changes_to_user_locked_sections(materials):
    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.service import DomainError
    from vks_api.versioning.restore import RestoreService
    from vks_api.versioning.service import VersionService

    _web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    original = "# 手册\n\n## 条款\n\n旧版正文。"
    updated = original.replace("旧版", "新版")
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", original)
    test_materials.activate(service, owner, manager, pid, aid, [package])
    doc = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    before = versions.save_named(owner, pid, {"name": "旧版"}, 0, "historical")
    active = versions.document(owner, pid, doc["id"], commit_id=before["commit_id"])
    chapter = next(row["entity_id"] for row in active["sections"] if row["name"] == "条款")
    newer = versions.save_document(
        owner,
        pid,
        doc["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": doc["revision_id"],
            "markdown": updated,
            "locked_section_ids": [chapter],
        },
        "1",
        1,
        "edit-and-lock",
    )["commit"]
    with pytest.raises(DomainError, match="人工锁定章节") as rejected:
        RestoreService(versions).prepare(
            owner, pid, before["commit_id"], "document", doc["id"], newer["workspace_generation"]
        )
    assert rejected.value.details == {"locked_sections": 1}
    assert versions.context(owner, pid)["commit_id"] == newer["commit_id"]
    assert versions.document(owner, pid, doc["id"], commit_id=newer["commit_id"])["markdown"] == updated


def test_partial_document_restore_checks_current_property_definitions(materials):
    from vks_api.knowledge_properties import PropertySchemaWrite, freeze_property_schema, save_property_schema
    from vks_api.service import DomainError
    from vks_api.versioning.restore import RestoreService
    from vks_api.versioning.service import VersionService

    _web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    markdown = "# 手册\n\n完整条款。"
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", markdown)
    test_materials.activate(service, owner, manager, pid, aid, [package])
    catalog = test_materials.selected(service, owner, pid, aid)
    doc = catalog["documents"][0]
    versions = VersionService(service)
    before = versions.save_named(owner, pid, {"name": "无自定义属性"}, 0, "no-custom-schema")
    with service.db() as s:
        schema = freeze_property_schema(s, pid)
    form = PropertySchemaWrite.model_validate(
        {
            "expected_schema_version": schema["schema_version"],
            "properties": [
                *schema["properties"],
                {
                    "property_id": "fixture_stage",
                    "key": "fixture_stage",
                    "label": "流程状态",
                    "type": "select",
                    "options": [{"option_id": "pending", "label": "待处理"}],
                },
            ],
        }
    )
    save_property_schema(service, owner, pid, form, "custom-schema")
    generation = versions.context(owner, pid)["workspace_generation"]
    with_value = versions.save_document(
        owner,
        pid,
        doc["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": doc["revision_id"],
            "expected_selection_version": int(catalog["selection_version"]),
            "property_patches": [{"property_id": "fixture_stage", "op": "set", "value": "pending"}],
        },
        "1",
        generation,
        "property-value",
    )["commit"]
    restore = RestoreService(versions)
    whole = restore.prepare(owner, pid, before["commit_id"], "project", None, with_value["workspace_generation"])
    restored = restore.apply(owner, pid, whole["plan_id"], whole["fingerprint"], "schema-rollback")
    with pytest.raises(DomainError, match="当前项目定义不兼容") as rejected:
        restore.prepare(owner, pid, with_value["commit_id"], "document", doc["id"], restored["workspace_generation"])
    assert rejected.value.details == {"properties": ["fixture_stage"]}
    assert versions.context(owner, pid)["commit_id"] == restored["commit_id"]


def test_document_restore_revalidates_incoming_links_without_reverting_the_source(materials):
    from vks_api.document_references import DocumentReferenceService
    from vks_api.versioning.restore import RestoreService
    from vks_api.versioning.service import VersionService

    from tests.interactive.test_document_navigation import zip_docs

    _web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    rules = "# 规则\n\n## 明细\n\n旧版内容。"
    guide = "# 指引\n\n先读[旧说明](rules.md#明细)。"
    pack = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        zip_docs([("rules.md", rules), ("guide.md", guide)]),
        filename="引用.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [pack])
    docs = {row["name"]: row for row in test_materials.selected(service, owner, pid, aid)["documents"]}
    versions = VersionService(service)
    before = versions.save_named(owner, pid, {"name": "原规则"}, 0, "baseline")

    def edit(row, value, generation):
        return versions.save_document(
            owner,
            pid,
            row["id"],
            {"analysis_set_id": aid, "base_revision_id": row["revision_id"], "markdown": value},
            "1",
            generation,
            f"edit-{row['id']}",
        )

    rules_new = edit(docs["规则"], rules.replace("旧版", "新版"), 1)
    guide_new = guide + "\n\n再看[新增链接](rules.md#明细)。"
    guide_receipt = edit(docs["指引"], guide_new, rules_new["commit"]["workspace_generation"])
    restore = RestoreService(versions)
    plan = restore.prepare(
        owner,
        pid,
        before["commit_id"],
        "document",
        docs["规则"]["id"],
        guide_receipt["commit"]["workspace_generation"],
    )
    assert plan["affected_references"] == {"revalidate": 2}
    applied = restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "restore-rules")
    result = versions.document(owner, pid, docs["指引"]["id"], commit_id=applied["commit_id"])
    assert result["markdown"] == guide_new and result["entity_revision_id"] == guide_receipt["revision_id"]
    references = DocumentReferenceService(service).query(
        owner,
        pid,
        {"analysis_set_id": aid, "document_id": docs["指引"]["id"], "revision_id": guide_receipt["revision_id"]},
    )["items"]
    assert len(references) == 2
    assert {row["target_document_revision_id"] for row in references} == {docs["规则"]["revision_id"]}


@pytest.mark.parametrize("outcome", ["apply", "stale", "cancel", "corrupt"])
def test_large_restore_uses_durable_job_and_rechecks_head(materials, monkeypatch, outcome):
    from vks_api.versioning import restore as restore_module
    from vks_api.versioning.service import VersionService

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    old_text = "# 规则\n\n原条款。"
    pack = test_materials.stage(service, owner, manager, pid, aid, "documents", old_text)
    test_materials.activate(service, owner, manager, pid, aid, [pack])
    doc = test_materials.selected(service, owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    before = versions.save_named(owner, pid, {"name": "原规则"}, 0, "old")
    newer = versions.save_document(
        owner,
        pid,
        doc["id"],
        {"analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": "# 规则\n\n新条款。"},
        "1",
        1,
        "edit",
    )
    head = newer["commit"]
    token = service.create_token(
        owner,
        pid,
        {
            "name": "大范围恢复测试",
            "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"],
        },
    )["token"]
    headers = {"Authorization": "Bearer " + token}
    base = f"/api/v5/projects/{pid}"
    monkeypatch.setattr(restore_module, "BACKGROUND_RECORDS", 1)
    plan = data(
        web.post(
            base + "/restore-plans",
            headers={**headers, "If-Match": str(head["workspace_generation"])},
            json={"commit_id": before["commit_id"], "scope_kind": "project"},
        )
    )
    install = base + f"/restore-plans/{plan['plan_id']}/apply"
    install_headers = {**headers, "Idempotency-Key": "large-restore"}
    payload = {"fingerprint": plan["fingerprint"]}
    queued = data(web.post(install, headers=install_headers, json=payload))
    assert queued["job_state"] == "queued" and queued["job_id"]
    assert data(web.post(install, headers=install_headers, json=payload)) == queued
    assert versions.context(owner, pid)["commit_id"] == head["commit_id"]
    def concurrent_edit():
        return versions.save_document(
            owner,
            pid,
            doc["id"],
            {
                "analysis_set_id": aid,
                "base_revision_id": newer["revision_id"],
                "markdown": "# 规则\n\n任务排队后的新修改。",
            },
            "2",
            head["workspace_generation"],
            "later-edit",
        )["commit"]

    if outcome in {"stale", "corrupt"}:
        from hashlib import sha256

        original = service.objects.iter_bytes
        content_hash = sha256(old_text.encode()).hexdigest()
        verified = False

        def check_during_verification(key, **options):
            nonlocal head, verified
            if not verified and key == content_hash and options.get("row") is not None:
                verified = True
                assert service.get_job(owner, queued["job_id"], pid)["stage"] == "RESTORE_VERIFY"
                if outcome == "corrupt":
                    raise OSError("fixture object unable to read")
                head = concurrent_edit()
            yield from original(key, **options)

        monkeypatch.setattr(service.objects, "iter_bytes", check_during_verification)
    elif outcome == "cancel":
        service.cancel_job(owner, queued["job_id"])
    service.process_job(queued["job_id"])
    result = service.get_job(owner, queued["job_id"], pid)
    if outcome == "apply":
        assert result["state"] == "succeeded", result
        applied = result["result"]
        assert applied["parent_id"] == head["commit_id"]
        assert versions.document(owner, pid, doc["id"], commit_id=applied["commit_id"])["markdown"] == old_text
        from vks_api.models import Credential

        machine = service.authenticate(token, "token")
        with service.db() as s:
            s.get(Credential, machine.credential_id).scopes = ["knowledge:read"]
        limited = data(web.get(f"/api/v1/jobs/{queued['job_id']}?project_id={pid}", headers=headers))
        assert limited["diagnostics_restricted"] and "result" not in limited
    else:
        assert versions.context(owner, pid)["commit_id"] == head["commit_id"]
        assert result["state"] == ("cancelled" if outcome == "cancel" else "failed")
        if outcome in {"stale", "corrupt"}:
            assert verified
            assert result["error"]["code"] == (
                "VKS_VERSION_CONFLICT" if outcome == "stale" else "VKS_OBJECT_CORRUPT"
            )


def test_background_comparison_reuses_exact_pages_and_rechecks_retention(materials, monkeypatch):
    from vks_api.versioning import comparison_jobs
    from vks_api.versioning.commits import publish
    from vks_api.versioning.models import RetentionRoot
    from vks_api.versioning.state_tree import StateTree

    web, service, owner, _, projects = materials
    pid, aid = projects[0]

    def headers(scopes):
        token = service.create_token(owner, pid, {"name": "-".join(scopes), "scopes": scopes})["token"]
        return {"Authorization": "Bearer " + token}

    allowed = headers(["knowledge:read", "source:read", "trace:read"])
    restricted = headers(["knowledge:read", "source:read"])
    with service.db() as s:
        tree = StateTree(service.objects, s)
        before = tree.put_record("上一版原文")
        after = tree.put_record("当前版原文")
        members = [f"item-{i}" for i in range(235)]
        left = publish(s, service.objects, owner.id, s.get(Analysis, aid), {
            "docs": dict.fromkeys(members, before),
        }, expected=0, kind="import")
        right = publish(s, service.objects, owner.id, s.get(Analysis, aid), {
            "docs": dict.fromkeys(members, after),
        }, expected=1, kind="edit")
    url = f"/api/v5/projects/{pid}/comparisons"
    pair = {"from_commit": left["commit_id"], "to_commit": right["commit_id"]}
    expected = data(web.post(url, headers=allowed, json={**pair, "offset": 90, "limit": 140}))
    monkeypatch.setattr(comparison_jobs, "FOREGROUND_SECONDS", -1)
    identical = data(web.post(url, headers=allowed, json={**pair, "to_commit": left["commit_id"]}))
    assert identical["total"] == 0
    task = data(web.post(url, headers=allowed, json=pair))
    task_url = f"{url}/{task['job_id']}"
    assert data(web.post(url, headers=allowed, json={**pair, "offset": 90})) == task
    assert data(web.get(task_url, headers=allowed))["state"] == "queued"
    service.process_job(task["job_id"])
    assert data(web.get(task_url, headers=allowed, params={"offset": 90, "limit": 140})) == expected
    assert data(web.post(url, headers=allowed, json={**pair, "offset": 90, "limit": 140})) == expected
    assert data(web.get(task_url, headers=restricted), 403)["code"] == "VKS_FORBIDDEN"
    with service.db() as s:
        s.delete(s.get(RetentionRoot, ("commit", left["commit_id"])))
    assert data(web.get(task_url, headers=allowed), 409)["code"] == "VKS_CONTENT_PRUNED"


def test_full_capture_batches_evidence_only_sources_and_checks_dependencies(materials):
    from sqlalchemy import event
    from vks_api.models import Artifact
    from vks_api.object_store import CorruptObject
    from vks_api.versioning.projection import WorkspaceProjection

    _, service, _, _, ((pid, aid), (other, _)) = materials
    with service.Session.begin() as s, service.objects.bound(s):
        analysis = s.get(Analysis, aid)
        payload = service.objects.put(s, b"proof").hash

        def source(project, metadata):
            return Artifact(
                id=uid(), project_id=project, snapshot_id=uid(), relative_path="proof.txt",
                sha256=payload, object_key=payload, kind="document", size_bytes=5, metadata_json=metadata,
            )

        linked = source(pid, {})
        foreign = source(other, {})
        sources = [source(pid, {"original_artifact_id": linked.id}) for _ in range(501)]
        s.add_all([linked, foreign, *sources])
        s.flush()
        proofs = [
            Evidence(
                id=uid(), project_id=pid, analysis_set_id=aid, artifact_id=row.id, stable_key=row.id,
                evidence_kind="manual", content_sha256=payload, excerpt="条款", claim=str(i),
            )
            for i, row in enumerate(sources)
        ]
        s.add_all(proofs)
        s.flush()
        projection = WorkspaceProjection(service, s, analysis, None)
        lookups = []

        def observe(_conn, _cursor, statement, *_):
            if "FROM artifact " in " ".join(statement.split()):
                lookups.append(statement)

        connection = s.connection()
        event.listen(connection, "before_cursor_execute", observe)
        try:
            with projection.tree.batch():
                evidence, _ = projection._evidence(None)
        finally:
            event.remove(connection, "before_cursor_execute", observe)
        assert len(lookups) == 4  # three evidence batches and one shared dependency
        assert not projection.artifact_rows
        assert set(projection.state["artifacts"]) == {linked.id, *(row.id for row in sources)}
        assert set(evidence) == {row.id for row in proofs}
        for proof in (proofs[0], proofs[-1]):
            record = projection.tree.record(evidence[proof.id])
            assert record["artifact_id"] == proof.artifact_id
            assert (record["excerpt"], record["claim"]) == ("条款", proof.inline_claim)

        sources[-1].metadata_json = {"original_artifact_id": foreign.id}
        s.flush()
        with pytest.raises(CorruptObject, match="does not belong"):
            WorkspaceProjection(service, s, analysis, None)._evidence(None)
