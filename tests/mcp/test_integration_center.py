"""Exercise the versioned catalog and exact sync receipts via a real MCP session."""

import asyncio

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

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
            auto = (await audit.get(prefix + "/catalog/tools/choose_vks_library", params={"profile": "all"})).json()["data"]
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
