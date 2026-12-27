"""Exercise the versioned catalog and exact sync receipts via a real MCP session."""

import asyncio

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select

from vks_api.models import Job

from tests.interactive import test_business_graphs
from tests.ui.test_frontend_browser import live_api

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory


@pytest.mark.asyncio
async def test_site_catalog_and_sync_receipt_isolation(pilot):
    service, owner, aid = pilot["service"], pilot["owner"], pilot["aid"]
    pid = pilot["raw"]["project_id"]
    previous_release = pilot["scope"]["release_id"]
    graph_key = pilot["raw"]["graph_key"]
    service.catalogue_writes = True
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": graph_key, "menu": pilot["raw"]["menu"], "source_release_id": previous_release}],
    })
    prefix = f"/api/v5/projects/{pid}/integrations"
    owner_token = service.create_token(owner, pid, {
        "name": "audit fixture", "scopes": ["knowledge:read", "knowledge:edit", "audit:read", "source:read", "trace:read"],
    })
    headers = {"Authorization": "Bearer " + owner_token["token"]}
    web = pilot["web"]
    # Test fixture login uses the same isolated Studio owner on the management route.
    login = web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token})
    assert login.status_code == 200, login.text
    csrf = {"X-CSRF-Token": login.json()["data"]["csrf_token"]}
    scopes = ["knowledge:read", "knowledge:edit", "source:read", "trace:read"]
    automatic = service.create_token(owner, pid, {"name": "Windows fixture", "scopes": scopes})
    registered = web.post(prefix + "/clients", headers=csrf, json={
        "label": "Mac fixture",
        "issue_token": {"name": "Mac fixture", "scopes": scopes},
    })
    assert registered.status_code == 201, registered.text
    credentials = [automatic, registered.json()["data"]]

    with live_api(web.app) as base:
        async with (
            httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as audit,
            httpx.AsyncClient(headers={"Authorization": "Bearer " + credentials[0]["token"]}, trust_env=False) as wire,
            streamable_http_client(base + "/api/v3/site-mcp", http_client=wire) as (read, write, _),
            ClientSession(read, write) as sdk,
        ):
            await sdk.initialize()
            actual = {tool.name: tool for tool in (await sdk.list_tools()).tools}
            directory = (await audit.get(prefix + "/catalog", params={"profile": "site"})).json()["data"]
            assert set(actual) == {row["name"] for row in directory["tools"]}
            assert "input_schema" not in directory["tools"][0]
            combined = (await audit.get(prefix + "/catalog", params={"profile": "all", "limit": 100})).json()["data"]
            all_names = [tool["name"] for tool in combined["tools"]]
            assert len(all_names) == len(set(all_names)) == combined["total"]
            assert set(actual) <= set(all_names)
            documents = next(tool for tool in combined["tools"] if tool["name"] == "get_workspace_document")
            assert {"full", "requirements-readonly", "site"} <= set(documents["entries"])
            auto = (await audit.get(prefix + "/catalog/tools/vkl_choose_library", params={"profile": "all"})).json()["data"]
            assert auto["manifest"]["profile"] == "offline"

            details = (await audit.get(prefix + "/catalog/tools/save_workspace_document", params={"profile": "site"})).json()
            assert details["data"]["input_schema"] == actual["save_workspace_document"].inputSchema
            readonly = (await audit.get(prefix + "/catalog/tools/get_workspace_document",
                                        params={"profile": "requirements-readonly"})).json()["data"]
            assert {"release_id", "max_chars"} <= set(readonly["input_schema"]["required"])

            async def call(tool_name, **params):
                result = await sdk.call_tool(tool_name, {"project_id": pid, **params})
                assert not result.isError, result.structuredContent
                return result.structuredContent["data"]

            session = await call("begin_sync_session", title="开票资料同步", idempotency_key="billing-sync")
            sid = session["id"]
            assert session["client_label"] == "Windows fixture"
            clients = (await audit.get(prefix + "/clients")).json()["data"]
            [client] = [row for row in clients if row["label"] == "Windows fixture"]
            assert client["id"] == session["client_id"]
            assert (await call("begin_sync_session", title="开票资料同步", idempotency_key="billing-sync"))["id"] == sid
            report = {"sync_session_id": sid, "event_key": "prepare", "phase": "对照原文", "done": 1, "total": 2}
            assert await call("report_sync_progress", **report) == await call("report_sync_progress", **report)
            documents = await call("list_workspace_documents", analysis_set_id=aid, query="public.md")
            document, = documents["documents"]
            source = await call("get_workspace_document", analysis_set_id=aid, document_id=document["document_id"],
                                revision_id=document["revision_id"])
            body = {
                "analysis_set_id": aid, "document_id": document["document_id"],
                "base_revision_id": document["revision_id"], "row_version": document["row_version"],
                "markdown": source["markdown"] + "\n\n## 合成开票规则\n\n下载按记录标识定位。\n",
            }
            denied = await audit.post(prefix + f"/sync-sessions/{sid}/events", json={"event_key": "spoof", "phase": "spoof"})
            assert denied.status_code == 403
            foreign_headers = {"Authorization": "Bearer " + credentials[1]["token"], "X-VKS-Sync-Session": sid,
                               "Idempotency-Key": "foreign"}
            cross = await audit.post(f"/api/v3/projects/{pid}/interactive/tools/document/save", json=body, headers=foreign_headers)
            assert cross.status_code == 404, cross.text
            first = await sdk.call_tool("save_workspace_document", {
                **body, "project_id": pid, "idempotency_key": "billing-document",
            }, meta={"vks/sync_id": sid})
            assert not first.isError, first.structuredContent
            updated = first.structuredContent["data"]
            replay = await call("save_workspace_document", sync_session_id=sid, idempotency_key="billing-document", **body)
            assert replay["entity_revision_id"] == updated["entity_revision_id"]
            with service.Session() as session:
                [background] = session.scalars(select(Job).where(
                    Job.project_id == pid, Job.kind == "graph_evolution_scan",
                    Job.input_json["auto_graph"]["source"].as_string() == "documents",
                )).all()
                assert background.state == "queued"
                assert background.input_json["auto_graph"]["revision_ids"] == [updated["entity_revision_id"]]
                assert "_integration_sync_id" not in background.input_json
            pending = await call("get_sync_session", sync_session_id=sid)
            [scan] = [row for row in pending["changes"] if row["kind"] == "graph_scan"]
            assert (scan["role"], scan["job_state"], scan["target_id"]) == ("scheduled", "queued", background.id)
            service.process_job(background.id)
            latest = await call("list_workspace_documents", analysis_set_id=aid, query="public.md")
            snapshot = await call("save_workspace_snapshot", sync_session_id=sid, analysis_set_id=aid,
                                  name="开票资料固定版", idempotency_key="billing-version",
                                  expected_selection_version=latest["selection_version"], expected_documents=[{
                                      "document_id": document["document_id"], "revision_id": updated["entity_revision_id"],
                                  }])
            fixed = await call("get_workspace_document", release_id=snapshot["id"], document_id=document["document_id"],
                               revision_id=updated["entity_revision_id"])
            assert "下载按记录标识定位。" in fixed["markdown"]
            section = next(row for row in fixed["sections"] if row["name"] == "合成开票规则")
            graph = await call("get_business_graph_authoring", graph_key=graph_key, release_id=snapshot["id"])
            proposal = {
                **pilot["raw"], "release_id": snapshot["id"], "manifest_sha256": graph["manifest_sha256"],
                "menu": graph["menu"], "title": "开票验证图谱",
                "evidence": [
                    {**item, "document_revision_id": updated["entity_revision_id"],
                     "section_revision_id": section["entity_revision_id"], "content_sha256": section["content_sha256"]}
                    if item["key"] == "public" else item for item in pilot["raw"]["evidence"]
                ],
            }
            saved_graph = await call("save_business_graph", graph_key=graph_key, release_id=snapshot["id"],
                                     base_graph_version=graph["graph_version"], graph=proposal, sync_session_id=sid)
            assert saved_graph["graph"]["evidence"][0]["section_revision_id"] == section["entity_revision_id"]
            finished = await call("complete_sync_session", sync_session_id=sid, completion_key="billing-complete")
            assert finished["state"] == "completed"
            again = await call("complete_sync_session", sync_session_id=sid, completion_key="billing-complete")
            assert again == finished
            sync = (await audit.get(prefix + f"/sync-sessions/{sid}")).json()["data"]
            [scan] = [row for row in sync["changes"] if row["kind"] == "graph_scan"]
            assert (scan["role"], scan["job_state"], scan["target_id"]) == ("scheduled", "succeeded", background.id)
            [receipt] = [row for row in sync["changes"] if row["kind"] == "document" and row["role"] == "created"]
            assert receipt["target_id"] == updated["entity_revision_id"]
            assert any(row["role"] == "replayed" and row["target_id"] == receipt["target_id"] for row in sync["changes"])
            assert len(sync["events"]) == 1
            [release_receipt] = [row for row in sync["changes"] if row["kind"] == "release"]
            assert (release_receipt["role"], release_receipt["target_id"]) == ("named", snapshot["id"])
            [graph_receipt] = [row for row in sync["changes"] if row["kind"] == "graph"]
            assert graph_receipt["stable_id"] == graph_key and graph_receipt["scope_id"] == snapshot["id"]
            assert graph_receipt["digest"]
            assert any(row["kind"] == "commit" and row["role"] == "created" for row in sync["changes"])
            overview_path = f"/api/v3/projects/{pid}/business-graphs/gaps/overview"
            construction = await audit.get(overview_path, params={"release_id": snapshot["id"], "construction": "true"})
            assert construction.is_success, construction.text
            [built] = [row for row in construction.json()["data"]["modules"] if row["graph_key"] == graph_key]
            assert built["has_graph"] and built["dependency_status"] == "current"

            other_headers = {"Authorization": "Bearer " + credentials[1]["token"], "Idempotency-Key": "mac-sync"}
            other = await audit.post(prefix + "/sync-sessions", headers=other_headers, json={"title": "独立更新同一文档"})
            assert other.status_code == 201, other.text
            second_id = other.json()["data"]["id"]
            second_write = await audit.post(f"/api/v3/projects/{pid}/interactive/tools/document/save",
                headers={**other_headers, "Idempotency-Key": "mac-document", "X-VKS-Sync-Session": second_id},
                json={**body, "base_revision_id": updated["entity_revision_id"], "row_version": updated["row_version"],
                      "markdown": fixed["markdown"] + "\n\n另一接入的独立变更。\n"})
            assert second_write.is_success, second_write.text
            second_rev = second_write.json()["data"]["entity_revision_id"]
            other_links = (await audit.get(prefix + f"/sync-sessions/{second_id}")).json()["data"]["changes"]
            assert second_rev in {row["target_id"] for row in other_links}
            first_links = (await audit.get(prefix + f"/sync-sessions/{sid}")).json()["data"]["changes"]
            assert first_links == sync["changes"] and second_rev not in {row["target_id"] for row in first_links}
            original_path = prefix + f"/sync-sessions/{sid}/document-revisions/" + receipt["target_id"]
            original = await audit.get(original_path)
            assert original.is_success, original.text
            assert original.json()["data"]["markdown"] == fixed["markdown"]
            other_original = await audit.get(prefix + f"/sync-sessions/{sid}/document-revisions/" + second_rev)
            assert other_original.status_code == 404
            current_graph = await call("get_business_graph_authoring", graph_key=graph_key, release_id=snapshot["id"])
            await call("save_business_graph", graph_key=graph_key, release_id=snapshot["id"],
                       base_graph_version=current_graph["graph_version"],
                       graph={**proposal, "title": "后续改版图谱"})
            exact_path = f"/api/v3/projects/{pid}/business-graphs/{graph_key}"
            exact_scope = {"release_id": snapshot["id"], "revision_id": graph_receipt["target_id"]}
            old_graph = await audit.get(exact_path, params=exact_scope)
            assert old_graph.is_success, old_graph.text
            assert old_graph.json()["data"]["title"] == "开票验证图谱"
            scene_key = old_graph.json()["data"]["default_scenario_key"]
            exact_scene = await audit.get(f"{exact_path}/scenarios/{scene_key}", params=exact_scope)
            assert exact_scene.is_success, exact_scene.text
            mismatch = await audit.get(exact_path, params={**exact_scope, "release_id": other.json()["data"]["id"]})
            assert mismatch.status_code == 404
            construction = await audit.get(overview_path, params={"analysis_set_id": aid, "construction": "true"})
            assert construction.is_success, construction.text
            [built] = [row for row in construction.json()["data"]["modules"] if row["graph_key"] == graph_key]
            assert built["has_graph"] and built["dependency_status"] == "changed"
            print("release", snapshot["id"], "graph", graph_receipt["stable_id"], "digest", graph_receipt["digest"])
            denial = await sdk.call_tool("save_workspace_document", {
                **body, "project_id": pid, "sync_session_id": sid, "idempotency_key": "sealed-write",
            })
            assert denial.isError and denial.structuredContent["error"]["code"] == "VKS_STATE_CONFLICT"
            for _ in range(40):
                recorded = await audit.get(prefix + "/requests/" + receipt["call_id"])
                if recorded.is_success:
                    break
                await asyncio.sleep(0.05)
            assert recorded.is_success, recorded.text
            request = recorded.json()["data"]
            assert request["operation"] == "save_workspace_document"
            assert request["origin"] == "site" and request["client_id"] == client["id"]
            [child] = request["children"]
            assert child["id"] == receipt["request_id"] and child["parent_id"] == receipt["call_id"]
            assert updated["markdown"] not in recorded.text
            for _ in range(40):
                rows = (await audit.get(prefix + "/requests", params={"tool": "save_workspace_document"})).json()["data"]
                if len(rows) == 3:
                    break
                await asyncio.sleep(0.05)
            assert len(rows) == 3 and {row["origin"] for row in rows} == {"site"}
            assert any(row["state"] == "failed" and row["http_status"] == 200 for row in rows)
            associated = await audit.get(prefix + "/requests", params={"sync_id": sid})
            assert associated.is_success
            assert receipt["call_id"] in {row["id"] for row in associated.json()["data"]}
            by_child = await audit.get(prefix + "/requests", params={"request_id": receipt["request_id"]})
            assert by_child.is_success
            partial_search = await audit.get(prefix + "/requests", params={"search": "workspace_doc"})
            assert any(row["id"] == receipt["call_id"] for row in partial_search.json()["data"])
            assert [row["id"] for row in by_child.json()["data"]] == [receipt["call_id"]]
            print("sync", sid, "call", receipt["call_id"], "request", receipt["request_id"], "revision", receipt["target_id"])

            from datetime import timedelta

            from vks_api.integration_models import SyncSession
            from vks_api.integration_requests import iso_before

            with service.db() as db:
                db.get(SyncSession, second_id).last_activity_at = iso_before(timedelta(hours=1))
            expired = (await audit.get(prefix + f"/sync-sessions/{second_id}")).json()["data"]
            assert expired["state"] == "interrupted"
            rotated = web.patch(prefix + "/clients/" + credentials[1]["id"],
                                headers={**csrf, "If-Match": str(credentials[1]["row_version"])},
                                json={"rotate_token": {"name": "Mac rotated", "scopes": ["knowledge:read", "knowledge:edit"]}})
            assert rotated.status_code == 200, rotated.text
            new_headers = {"Authorization": "Bearer " + rotated.json()["data"]["token"]}
            resume_path = prefix + f"/sync-sessions/{second_id}/resume"
            unchanged = await audit.post(resume_path, headers=new_headers, json={"row_version": expired["row_version"]})
            assert unchanged.status_code == 404
            resumed = await audit.post(resume_path, headers=new_headers,
                                       json={"row_version": expired["row_version"], "takeover": True})
            assert resumed.status_code == 200 and resumed.json()["data"]["state"] == "active"
            observed = await call("get_sync_session", sync_session_id=sid)
            assert observed["state"] == "completed"
            [updated_scan] = [row for row in observed["changes"] if row["kind"] == "graph_scan"]
            assert updated_scan["target_id"] == background.id and updated_scan["job_state"] == "succeeded"


@pytest.mark.asyncio
async def test_hosted_sdk_pairs_only_verified_calls_with_rest_requests(pilot, monkeypatch):
    from vks_api.mcp_gateway import REQUIREMENTS_READONLY, APIBridge, create_http_app

    monkeypatch.setenv("VKS_MCP_OBSERVATION_KEY", "isolated SDK test pairing key, no access to elsewhere")
    service, owner = pilot["service"], pilot["owner"]
    pid = pilot["raw"]["project_id"]
    release = pilot["scope"]["release_id"]
    prefix = f"/api/v5/projects/{pid}/integrations"
    bearer = service.create_token(owner, pid, {
        "name": "read-only gateway fixture", "scopes": ["knowledge:read", "audit:read", "source:read", "trace:read"],
    })
    headers = {"Authorization": "Bearer " + bearer["token"]}
    with live_api(pilot["web"].app) as base:
        gateway = create_http_app(APIBridge(base), REQUIREMENTS_READONLY)
        with live_api(gateway) as mcp_base:
            async with (
                httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as audit,
                httpx.AsyncClient(headers=headers, trust_env=False) as connection,
                streamable_http_client(mcp_base + "/mcp", http_client=connection) as (read, write, _),
                ClientSession(read, write) as sdk,
            ):
                await sdk.initialize()
                tools = {row.name: row for row in (await sdk.list_tools()).tools}
                catalog = (await audit.get(prefix + "/catalog", params={"profile": "requirements-readonly"})).json()["data"]
                assert len(tools) == 21 == catalog["manifest"]["tool_count"]
                assert set(tools) == {row["name"] for row in catalog["tools"]}
                tool = (await audit.get(prefix + "/catalog/tools/get_workspace_document",
                                        params={"profile": "requirements-readonly"})).json()["data"]
                assert tool["input_schema"] == tools["get_workspace_document"].inputSchema
                assert tool["output_schema"] == tools["get_workspace_document"].outputSchema
                ready = await sdk.call_tool("get_project_context", {"project_id": pid, "release_id": release})
                assert not ready.isError, ready.structuredContent
                rejected = await sdk.call_tool("get_workspace_document", {"project_id": pid, "release_id": release})
                assert rejected.isError
                spoof = await audit.post(prefix + "/internal-calls", headers={"X-VKS-Gateway-Call": "spoof"},
                                         json={"outcome": "succeeded"})
                assert spoof.status_code == 404
                for _ in range(40):
                    result = (await audit.get(prefix + "/requests")).json()["data"]
                    if len(result) == 2:
                        break
                    await asyncio.sleep(0.05)
                assert {(row["operation"], row["state"], row["origin"]) for row in result} == {
                    ("get_project_context", "succeeded", "gateway"),
                    ("get_workspace_document", "failed", "gateway"),
                }
                head = next(row for row in result if row["state"] == "succeeded")
                detail = (await audit.get(prefix + "/requests/" + head["id"])).json()["data"]
                assert detail["children"] and {child["origin"] for child in detail["children"]} == {"gateway_child"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("profile", "collect"), [("site", False), ("full", True)])
async def test_sync_write_outcomes_and_request_links(pilot, monkeypatch, profile, collect):
    from contextlib import ExitStack

    from vks_api.mcp_gateway import APIBridge, create_http_app

    monkeypatch.setenv("VKS_MCP_OBSERVATION_KEY", "isolated SDK test pairing key for sync writes")
    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    service.catalogue_writes = True
    web.app.state.integration_requests.enabled = collect
    pid, aid = pilot["raw"]["project_id"], pilot["aid"]
    prefix = f"/api/v5/projects/{pid}/integrations"
    headers = {"Authorization": "Bearer " + service.create_token(owner, pid, {
        "name": "sync fixture", "scopes": ["knowledge:read", "knowledge:edit", "audit:read", "source:read", "trace:read"],
    })["token"]}

    with ExitStack() as stack:
        base = stack.enter_context(live_api(web.app))
        endpoint = base + "/api/v3/site-mcp"
        if profile == "full":
            endpoint = stack.enter_context(live_api(create_http_app(APIBridge(base)))) + "/mcp"
        async with (
            httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as api,
            httpx.AsyncClient(headers=headers, trust_env=False) as wire,
            streamable_http_client(endpoint, http_client=wire) as (read, write, _),
            ClientSession(read, write) as sdk,
        ):
            await sdk.initialize()

            async def call(name, *, meta=None, error=None, **params):
                result = await sdk.call_tool(name, {"project_id": pid, **params}, meta=meta)
                if error:
                    assert result.isError and result.structuredContent["error"]["code"] == error
                    return
                assert not result.isError, result.structuredContent
                return result.structuredContent["data"]

            async def begin(key):
                return (await call("begin_sync_session", title=key, idempotency_key=key))["id"]

            async def close(sid, expected):
                result = await call("complete_sync_session", sync_session_id=sid, completion_key="close")
                assert result["state"] == expected
                detail = await call("get_sync_session", sync_session_id=sid, events_offset=None, changes_offset=0, failures_offset=0)
                assert detail["state"] == expected and detail["closed_at"]
                return detail

            [document] = (await call("list_workspace_documents", analysis_set_id=aid, query="public.md"))["documents"]
            source = await call("get_workspace_document", analysis_set_id=aid, document_id=document["document_id"],
                                revision_id=document["revision_id"])
            original = {
                "analysis_set_id": aid, "document_id": document["document_id"],
                "base_revision_id": document["revision_id"], "row_version": document["row_version"],
                "markdown": source["markdown"] + "\n\nFirst write.\n",
            }
            primary = await begin("mixed")
            saved = await call("save_workspace_document", sync_session_id=primary, idempotency_key="mixed-first", **original)
            replay = await call("save_workspace_document", sync_session_id=primary, idempotency_key="mixed-first", **original)
            assert replay["entity_revision_id"] == saved["entity_revision_id"]
            await call("save_workspace_document", sync_session_id=primary, idempotency_key="mixed-conflict",
                       error="VKS_VERSION_CONFLICT", **original)
            detail = await close(primary, "partial")
            [failure] = detail["failures"]
            assert (failure["action"], failure["error_code"], failure["target_ids"]) == (
                "document", "VKS_VERSION_CONFLICT", [aid, document["document_id"]],
            )
            assert failure["updated_at"]
            [receipt] = [row for row in detail["changes"] if row["kind"] == "document" and row["role"] == "created"]
            assert receipt["target_id"] == saved["entity_revision_id"]

            if collect:
                for _ in range(50):
                    listing = await api.get(prefix + "/requests", params={"sync_id": primary, "tool": "save_workspace_document"})
                    if len(listing.json()["data"]) == 3:
                        break
                    await asyncio.sleep(0.05)
                assert len(listing.json()["data"]) == 3, listing.text
                assert receipt["call_id"] in {row["id"] for row in listing.json()["data"]}
                by_child = await api.get(prefix + "/requests", params={"request_id": receipt["request_id"]})
                assert [row["id"] for row in by_child.json()["data"]] == [receipt["call_id"]]

            replayed_sync = await begin("new session same business key")
            replay = await call("save_workspace_document", sync_session_id=replayed_sync, idempotency_key="mixed-first", **original)
            assert replay["entity_revision_id"] == saved["entity_revision_id"]
            [previous] = [row for row in (await close(replayed_sync, "no_changes"))["changes"] if row["kind"] == "document"]
            assert previous["role"] == "replayed" and previous["original_sync_id"] == primary

            failed = await begin("only failed")
            await call("save_workspace_document", sync_session_id=failed, idempotency_key="only-conflict",
                       error="VKS_VERSION_CONFLICT", **original)
            await close(failed, "failed")

            retried = await begin("linked retry")
            retry_context = ({"meta": {"vks/sync_id": retried, "vks/operation_id": "save-rule"}} if profile == "site"
                             else {"sync_session_id": retried, "sync_operation_id": "save-rule"})
            await call("save_workspace_document", idempotency_key="retry-conflict",
                       error="VKS_VERSION_CONFLICT", **retry_context, **original)
            fresh = {**original, "base_revision_id": saved["entity_revision_id"], "row_version": saved["row_version"],
                     "markdown": original["markdown"] + "\nRetried write.\n"}
            updated = await call("save_workspace_document", idempotency_key="retry-resolved", **retry_context, **fresh)
            assert (await close(retried, "completed"))["failures"] == []

            optional = await begin("optional and no-op")
            await call("save_workspace_document", meta={"vks/sync_id": optional, "vks/optional": True},
                       idempotency_key="optional-conflict", error="VKS_VERSION_CONFLICT", **original)
            no_change = {**fresh, "base_revision_id": updated["entity_revision_id"], "row_version": updated["row_version"],
                         "markdown": updated["markdown"]}
            await call("save_workspace_document", sync_session_id=optional, idempotency_key="noop", **no_change)
            await close(optional, "no_changes")


def test_sync_closing_reconciles_and_persists_without_second_completion(pilot):
    from vks_api.integration_models import SyncSession
    from vks_api.integration_requests import REQUEST, RequestContext
    from vks_api.models import Job, uid

    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    pid = pilot["raw"]["project_id"]
    credential = service.create_token(owner, pid, {
        "name": "closing fixture", "scopes": ["knowledge:read", "knowledge:edit", "audit:read"],
    })
    headers = {"Authorization": "Bearer " + credential["token"]}
    path = f"/api/v5/projects/{pid}/integrations/sync-sessions"
    sid = web.post(path, headers={**headers, "Idempotency-Key": "closing"}, json={"title": "closing"}).json()["data"]["id"]
    actor = service.authenticate(credential["token"])
    context_token = REQUEST.set(RequestContext(id=uid(), actor=actor, project=pid, sync=sid))
    try:
        with service.db() as db:
            job_id = service._new_job(db, actor, pid, "graph_generation_preview", {}).id
    finally:
        REQUEST.reset(context_token)
    completion = web.post(f"{path}/{sid}/complete", headers=headers, json={"completion_key": "only once"})
    assert completion.status_code == 202 and completion.json()["data"]["state"] == "closing"
    with service.db() as db:
        db.get(Job, job_id).state = "succeeded"
    detail = web.get(f"{path}/{sid}", headers=headers).json()["data"]
    assert detail["state"] == "no_changes" and detail["closed_at"]
    with service.db() as db:
        stored = db.get(SyncSession, sid)
        assert (stored.state, stored.closed_at) == ("no_changes", detail["closed_at"])


def test_project_task_auditor_reads_linked_summary_only(pilot):
    from vks_api.integration_requests import REQUEST, RequestContext
    from vks_api.models import uid

    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    pid = pilot["raw"]["project_id"]

    def token(name, scopes):
        return service.create_token(owner, pid, {"name": name, "scopes": scopes})["token"]

    author_token = token("external author", ["knowledge:read", "knowledge:edit"])
    auditor = {"Authorization": "Bearer " + token("audit reader", ["knowledge:read", "audit:read"])}
    viewer = {"Authorization": "Bearer " + token("viewer", ["knowledge:read"])}
    headers = {"Authorization": "Bearer " + author_token, "Idempotency-Key": "new"}
    syncs = f"/api/v5/projects/{pid}/integrations/sync-sessions"
    sid = web.post(syncs, headers=headers, json={"title": "External run"}).json()["data"]["id"]
    context_token = REQUEST.set(RequestContext(id=uid(), actor=service.authenticate(author_token), project=pid, sync=sid))
    try:
        with service.db() as db:
            actor = REQUEST.get().actor
            job = service._new_job(db, actor, pid, "graph_generation_preview", {
                "graph_key": "private-graph", "source_release_id": str(pilot["scope"]["release_id"]),
                "form": {"instruction": "sensitive instruction"},
            })
            jid = job.id
    finally:
        REQUEST.reset(context_token)
    task_path = f"/api/v5/projects/{pid}/tasks"
    assert web.get(task_path, headers=auditor).json()["data"] == []
    listed = web.get(task_path, headers=auditor, params={"visibility": "project"})
    [summary] = listed.json()["data"]
    assert summary["id"] == jid and summary["diagnostics_restricted"]
    assert not summary["can_cancel"] and not summary["can_retry"]
    assert "private-graph" not in listed.text
    assert web.get(task_path, headers=viewer, params={"visibility": "project"}).status_code == 403
    [change] = web.get(f"{syncs}/{sid}", headers=auditor).json()["data"]["changes"]
    assert change["kind"] == "job" and change["target_id"] == jid
    path = f"/api/v1/jobs/{jid}"
    detail = web.get(path, headers=auditor, params={"project_id": pid, "summary": True})
    assert detail.json()["data"] == summary and "sensitive instruction" not in detail.text
    assert web.get(path, headers=auditor).status_code == 404
    assert web.post(path + "/cancel", headers=auditor).status_code == 403
    assert web.post(path + "/retry", headers=auditor).status_code == 403


@pytest.mark.parametrize("parent_first", [False, True])
def test_gateway_call_observations_reconcile_once_and_overview_drilldown_matches(pilot, parent_first):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func, select

    from vks_api.integration_models import AccessHour, AccessRequest
    from vks_api.integration_requests import persist_observations
    from vks_api.models import uid

    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    pid = pilot["raw"]["project_id"]
    credential = service.create_token(owner, pid, {
        "name": "observations fixture", "scopes": ["knowledge:read", "knowledge:edit", "audit:read"],
    })
    headers = {"Authorization": "Bearer " + credential["token"]}
    prefix = f"/api/v5/projects/{pid}/integrations"
    sync = web.post(prefix + "/sync-sessions", headers={**headers, "Idempotency-Key": "late-observation"},
                    json={"title": "late observation"}).json()["data"]
    sid = sync["id"]
    other_token = service.create_token(owner, pid, {
        "name": "other fixture", "scopes": ["knowledge:read", "knowledge:edit"],
    })["token"]
    other = web.post(prefix + "/sync-sessions", headers={
        "Authorization": "Bearer " + other_token, "Idempotency-Key": "other-observation",
    }, json={"title": "other observation"}).json()["data"]
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)

    def stamp(delta):
        return (hour + delta).isoformat().replace("+00:00", "Z")

    recent = stamp(timedelta(hours=-23))
    common = {
        "project_id": pid, "client_id": sync["client_id"],
        "operation": "save_workspace_document", "created_at": recent, "duration_ms": 10,
        "http_status": 412, "state": "failed", "error_code": "VKS_VERSION_CONFLICT",
    }
    root_id = uid()
    parent = {**common, "id": root_id, "origin": "gateway", "parent_id": None}
    child = {**common, "id": uid(), "origin": "gateway_child", "parent_id": root_id, "sync_id": sid}
    old = {**parent, "id": uid(), "created_at": stamp(timedelta(hours=-24, minutes=59))}
    for row in ([parent, child] if parent_first else [child, parent]):
        with service.db() as db:
            persist_observations(db, [row])
    with service.db() as db:
        persist_observations(db, [parent, child, old])
        assert db.get(AccessRequest, root_id).sync_id == sid
        assert db.scalar(select(func.sum(AccessHour.attempts)).where(AccessHour.project_id == pid)) == 2
    def matching_requests(**params):
        result = web.get(prefix + "/requests", headers=headers, params=params)
        assert result.is_success, result.text
        return result.json()["data"]

    matched = matching_requests(sync_id=sid)
    assert [row["id"] for row in matched] == [root_id]
    assert matching_requests(sync_id=sid, client=sync["client_id"]) == matched
    assert matching_requests(sync_id=sid, client=other["client_id"]) == []
    with service.db() as db:
        db.get(AccessRequest, root_id).sync_id = None  # A retained pre-upgrade parent.
    assert matching_requests(sync_id=sid, client=sync["client_id"]) == matched
    assert matching_requests(sync_id=sid, client=other["client_id"]) == []
    overview = web.get(prefix + "/overview", headers=headers).json()["data"]
    assert sum(row["count"] for row in overview["bins"] if row["state"] == "failed") == 1
    narrowed = web.get(prefix + "/requests", headers=headers, params={**overview["request_window"], "state": "failed"})
    assert [row["id"] for row in narrowed.json()["data"]] == [root_id]


def test_request_cleanup_consumes_retained_batches_and_preserves_recent_data(pilot):
    from datetime import timedelta

    from sqlalchemy import func, select

    from vks_api.integration_models import AccessHour, AccessRequest
    from vks_api.integration_requests import iso_before
    from vks_api.models import now, uid

    web, service, pid = pilot["web"], pilot["service"], pilot["raw"]["project_id"]
    collector = web.app.state.integration_requests
    old = iso_before(timedelta(days=collector.request_days + 1))
    fresh = uid()
    with service.db() as db:
        db.execute(AccessRequest.__table__.insert(), [
            {"id": ident, "project_id": pid, "created_at": created, "origin": "rest", "operation": "GET",
             "duration_ms": 0, "state": "succeeded"}
            for ident, created in [(uid(), old) for _ in range(1250)] + [(fresh, now())]
        ])
        db.add(AccessHour(project_id=pid, origin="rest", state="succeeded", attempts=1,
                          hour=iso_before(timedelta(days=collector.hour_days + 1))[:13]))
    collector.cleanup(service.db, budget=3)
    with service.db() as db:
        assert list(db.scalars(select(AccessRequest.id))) == [fresh]
        assert db.scalar(select(func.count()).select_from(AccessHour)) == 0


def test_request_children_and_receipts_have_independent_cursors(pilot):
    from vks_api.integration_models import AccessRequest, OperationLink
    from vks_api.integration_requests import REQUEST, RequestContext
    from vks_api.models import uid

    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    pid = pilot["raw"]["project_id"]
    token = service.create_token(owner, pid, {
        "name": "request pages", "scopes": ["knowledge:read", "knowledge:edit", "audit:read"],
    })["token"]
    headers = {"Authorization": "Bearer " + token}
    prefix = f"/api/v5/projects/{pid}/integrations"
    sync = web.post(prefix + "/sync-sessions", headers={**headers, "Idempotency-Key": "request-pages"},
                    json={"title": "request pages"}).json()["data"]
    parent, stamp = uid(), "2026-12-05T01:02:03.000000Z"
    child_ids = sorted(uid() for _ in range(33))
    actor = service.authenticate(token, "token")
    context = RequestContext(id=parent, actor=actor, project=pid, sync=sync["id"])
    reset = REQUEST.set(context)
    try:
        with service.db() as db:
            db.add(AccessRequest(id=parent, project_id=pid, created_at=stamp,
                                 origin="gateway", operation="save_workspace_document",
                                 duration_ms=1, state="succeeded", http_status=200))
            for index, child in enumerate(child_ids):
                db.add(AccessRequest(
                    id=child, project_id=pid, created_at=stamp, parent_id=parent,
                    sync_id=sync["id"] if index == 32 else None, origin="gateway_child",
                    operation="document.save", duration_ms=1, state="succeeded", http_status=200,
                ))
            for _ in range(31):
                service._new_job(db, actor, pid, "document_reference_rebuild", {})
    finally:
        REQUEST.reset(reset)

    with service.db() as db:
        from sqlalchemy import select

        grants = list(db.scalars(select(OperationLink).where(OperationLink.call_id == parent)))
        assert len(grants) == 31
        expected = [row.target_id for row in sorted(grants, key=lambda row: (row.created_at, row.id))]
    url = prefix + "/requests/" + parent
    first = web.get(url, headers=headers)
    assert first.is_success, first.text
    page = first.json()["data"]
    assert page["sync_id"] == sync["id"]
    assert [row["id"] for row in page["children"]] == child_ids[:32]
    assert [row["target_id"] for row in page["changes"]] == expected[:30]
    next_child = web.get(url, headers=headers, params={"children_cursor": page["children_next_cursor"]}).json()["data"]
    next_change = web.get(url, headers=headers, params={"changes_cursor": page["changes_next_cursor"]}).json()["data"]
    assert [row["id"] for row in next_child["children"]] == child_ids[32:]
    assert [row["target_id"] for row in next_change["changes"]] == expected[30:]
    assert next_child["children_next_cursor"] is None and next_change["changes_next_cursor"] is None
    assert next_child["changes"] == page["changes"] and next_change["children"] == page["children"]
    wrong = web.get(url, headers=headers, params={"children_cursor": page["changes_next_cursor"]})
    assert wrong.status_code == 422


def test_sync_request_pages_merge_current_and_historical_parents(pilot):
    from vks_api.integration_models import AccessRequest
    from vks_api.models import uid

    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    pid = pilot["raw"]["project_id"]
    token = service.create_token(owner, pid, {
        "name": "same timestamp", "scopes": ["knowledge:read", "knowledge:edit", "audit:read"],
    })["token"]
    headers = {"Authorization": "Bearer " + token}
    prefix = f"/api/v5/projects/{pid}/integrations"
    sync = web.post(prefix + "/sync-sessions", headers={**headers, "Idempotency-Key": "same-time"},
                    json={"title": "same time"}).json()["data"]
    parents = sorted((uid() for _ in range(9)), reverse=True)
    common = dict(project_id=pid, created_at="2026-12-05T01:02:03.000000Z", operation="graph",
                  client_id=sync["client_id"], duration_ms=1, state="succeeded", http_status=200)
    with service.db() as db:
        for index, parent in enumerate(parents):
            db.add(AccessRequest(id=parent, origin="gateway", sync_id=sync["id"] if index % 2 else None, **common))
            for _ in range(2):
                db.add(AccessRequest(id=uid(), origin="gateway_child", sync_id=sync["id"], parent_id=parent, **common))
    received, cursor = [], ""
    for _ in range(5):
        page = web.get(prefix + "/requests", headers=headers, params={
            "sync_id": sync["id"], "client": sync["client_id"], "tool": "graph", "limit": 2, "cursor": cursor,
        })
        assert page.is_success, page.text
        page = page.json()
        assert all(item["sync_id"] == sync["id"] for item in page["data"])
        received.extend(item["id"] for item in page["data"])
        cursor = page["meta"].get("next_cursor", "")
    assert received == parents and not cursor


def test_check_labels_are_explicit_reversible_and_applied_before_pagination(materials):
    from vks_api.integration_models import AccessHour
    from vks_api.integration_requests import persist_observations
    from vks_api.models import Audit, now, uid

    web, service, _, _, projects = materials
    pid, other = projects[0][0], projects[1][0]
    prefix = f"/api/v5/projects/{pid}/integrations"
    url = prefix + "/requests"
    login = web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token})
    csrf = {"X-CSRF-Token": login.json()["data"]["csrf_token"]}
    client = web.post(prefix + "/clients", headers=csrf, json={
        "label": "共用客户端 · 部署验证", "issue_token": {"name": "shared", "scopes": ["knowledge:read", "audit:read"]},
    }).json()["data"]
    credential = {"Authorization": "Bearer " + client["token"]}
    # A shared credential, a suggestive label and a caller-supplied hint cannot hide a real read.
    common = {
        "project_id": pid, "client_id": client["id"], "origin": "site", "operation": "list_workspace_documents",
        "parent_id": None, "state": "succeeded", "http_status": 200, "duration_ms": 293, "created_at": now(),
    }
    regular, probe, child, write, unknown = (uid() for _ in range(5))
    with service.db() as db:
        persist_observations(db, [
            dict(common, id=regular, check_kind="health"), dict(common, id=probe),
            dict(common, id=child, parent_id=probe, origin="site_child", operation="GET /api/v5/projects/{pid}/documents"),
            dict(common, id=write, operation="save_workspace_document"),
            dict(common, id=unknown, operation="legacy_tool"),
        ])

    def ids(**filters):
        response = web.get(url, params=filters)
        assert response.is_success, response.text
        return {row["id"] for row in response.json()["data"]}

    def totals():
        overview = web.get(prefix + "/overview").json()["data"]
        return sum(row["count"] for row in overview["bins"]), overview["check_count"]

    # Reading the Studio list through its session must not create a request.
    assert ids(purpose="all") == {regular, probe, write, unknown}
    path = f"{url}/{probe}"
    body = {"previous": None, "check_kind": "deployment"}
    before = web.get(path).json()["data"]
    assert before["can_classify"] and [row["id"] for row in before["children"]] == [child]
    assert ids(access="read", origin="mcp") == {regular, probe}
    assert totals() == (4, 0)
    assert not web.get(path, headers=credential).json()["data"]["can_classify"]
    assert web.patch(path, headers=credential, json=body).status_code == 403
    assert web.patch(prefix + "/clients/" + client["id"], headers={**credential, "If-Match": "1"},
                     json={"check_kind": "health"}).status_code == 403
    assert web.patch(path.replace(pid, other), headers=csrf, json=body).status_code == 404
    for rid in (child, write, unknown):
        assert not web.get(f"{url}/{rid}").json()["data"]["can_classify"]
        assert web.patch(f"{url}/{rid}", headers=csrf, json=body).status_code == 422
    assert web.patch(path, headers=csrf, json=body).is_success
    assert web.patch(path, headers=csrf, json=body).status_code == 409
    assert web.get(path).json()["data"] == {**before, "check_kind": "deployment"}
    assert ids() == {regular, write, unknown}
    assert ids(purpose="checks", origin="site", access="read") == {probe}
    assert ids(purpose="deployment", origin="rest") == set()
    assert ids(access="unknown") == {unknown}
    assert ids(access="write") == {write}
    assert totals() == (3, 1)
    query = {"purpose": "all", "origin": "mcp", "access": "read", "limit": 1}
    page = web.get(url, params=query).json()
    query["cursor"] = page["meta"]["next_cursor"]
    assert ids(**query) == {regular, probe} - {page["data"][0]["id"]}
    for change in ({"purpose": "regular"}, {"origin": "site"}, {"access": "write"}):
        assert web.get(url, params={**query, **change}).status_code == 422

    assert web.patch(path, headers=csrf, json={"previous": "deployment", "check_kind": None}).is_success
    assert web.get(path).json()["data"] == before
    assert totals() == (4, 0)
    with service.db() as db:
        assert db.scalar(select(AccessHour.attempts).where(AccessHour.project_id == pid)) == 4
        events = db.scalars(
            select(Audit).where(Audit.action == "integration.request.classify", Audit.resource_id == probe)
            .order_by(Audit.created_at)
        )
        assert [event.metadata_json["check_kind"] for event in events] == ["deployment", None]


def test_client_check_default_only_classifies_new_standalone_reads(materials):
    from vks_api.integration_models import AccessRequest
    from vks_api.integration_requests import persist_observations
    from vks_api.models import now, uid

    web, service, owner, _, projects = materials
    pid = projects[0][0]
    prefix = f"/api/v5/projects/{pid}/integrations"
    token = service.create_token(owner, pid, {"name": "probe", "scopes": ["knowledge:read", "knowledge:edit"]})
    sync = web.post(prefix + "/sync-sessions", json={"title": "probe"}, headers={
        "Authorization": "Bearer " + token["token"], "Idempotency-Key": "probe-sync",
    }).json()["data"]
    login = web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token})
    csrf = {"X-CSRF-Token": login.json()["data"]["csrf_token"]}
    cid = sync["client_id"]
    client = next(row for row in web.get(prefix + "/clients").json()["data"] if row["id"] == cid)
    common = {
        "project_id": pid, "client_id": cid, "origin": "gateway", "operation": "list_business_graphs",
        "parent_id": None, "state": "succeeded", "http_status": 200, "duration_ms": 12,
    }
    old, probe, query, write, linked, late, child = (uid() for _ in range(7))
    with service.db() as db:
        persist_observations(db, [dict(common, id=old, created_at=now())])

    endpoint = f"{prefix}/clients/{cid}"
    update = web.patch(endpoint, headers={**csrf, "If-Match": str(client["row_version"])}, json={"check_kind": "health"})
    assert update.is_success and update.json()["data"]["check_kind"] == "health"
    common["created_at"] = now()
    with service.db() as db:
        persist_observations(db, [
            dict(common, id=probe), dict(common, id=late),
            dict(common, id=query, origin="rest", operation="POST /api/v1/projects/{pid}/search"),
            dict(common, id=write, origin="rest", operation="PATCH /api/v5/projects/{pid}/documents"),
            dict(common, id=linked, sync_id=sync["id"]),
        ])
        assert db.get(AccessRequest, late).check_kind == "health"
    with service.db() as db:
        persist_observations(db, [dict(common, id=child, origin="gateway_child", parent_id=late, sync_id=sync["id"])])
    url = prefix + "/requests"
    assert {row["id"] for row in web.get(url).json()["data"]} == {old, write, linked, late}
    checks = web.get(url, params={"purpose": "health", "access": "read"}).json()["data"]
    assert {row["id"] for row in checks} == {probe, query}
    with service.db() as db:
        assert db.get(AccessRequest, child).check_kind is None
        db.get(AccessRequest, late).sync_id = None  # Legacy gateway parents have the sync only on the child.
    for rid in (linked, late):
        assert not web.get(f"{url}/{rid}").json()["data"]["can_classify"]
        rejected = web.patch(f"{url}/{rid}", headers=csrf, json={"check_kind": "deployment", "previous": None})
        assert rejected.status_code == 422


def test_busy_request_log_retries_in_new_transaction(monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    from sqlalchemy.exc import OperationalError
    from vks_api import integration_requests as requests

    collector = requests.RequestCollector(None)
    attempts = []
    recorded = []

    @contextmanager
    def transaction():
        attempts.append(1)
        if len(attempts) < 3:
            cause = sqlite3.OperationalError("busy")
            cause.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise OperationalError("BEGIN IMMEDIATE", {}, cause)
        yield None

    monkeypatch.setattr(requests, "persist_observations", lambda s, rows: recorded.extend(rows))
    collector._persist(transaction, [{"id": "example"}])
    assert len(attempts) == 3 and recorded == [{"id": "example"}]


def test_later_graph_success_is_scoped_by_client_and_time(pilot):
    from vks_api.integration_clients import later_graph_saves
    from vks_api.integration_models import AccessRequest, ExternalClient
    from vks_api.models import uid

    pid = pilot["raw"]["project_id"]
    with pilot["service"].db() as s:
        clients = [ExternalClient(id=uid(), project_id=pid, label=name, created_by=pilot["owner"].id)
                   for name in ("one", "two")]
        s.add_all(clients)
        s.flush()
        def add(time, state, client=0):
            row = AccessRequest(id=uid(), project_id=pid, origin="site", operation="save_business_graph",
                                client_id=clients[client].id, state=state, duration_ms=30,
                                created_at=f"2026-12-13T07:{time}:00Z")
            s.add(row)
            s.flush()
            return row

        failed = add("01", "failed")
        add("02", "succeeded", 1)
        add("40", "succeeded")
        assert not later_graph_saves(s, [failed])
        next_call = add("03", "succeeded")
        assert later_graph_saves(s, [failed]) == {failed.id: next_call.created_at}
