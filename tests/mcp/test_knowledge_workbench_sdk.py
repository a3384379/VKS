"""New read-only workbench capabilities through the official MCP SDK."""

from uuid import uuid4

import pytest

from tests.documents.test_reference_core import install
from tests.interactive import test_materials
from tests.mcp.test_requirements_readonly import connect
from tests.ui.test_frontend_browser import live_api

materials = test_materials.materials


@pytest.mark.asyncio
async def test_change_set_apply_uses_longer_read_window_and_replays_the_same_request():
    import httpx
    from vks_api.mcp_gateway import APIBridge
    from vks_connect.gateway import GatewayError

    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ReadTimeout("synthetic lost commit receipt", request=request)
        return httpx.Response(200, json={"data": {"state": "applied"}})

    bridge = APIBridge("http://127.0.0.1:8000", "synthetic", transport=httpx.MockTransport(respond))
    project_id, change_set_id = str(uuid4()), str(uuid4())
    args = {
        "project_id": project_id, "operation": "apply", "change_set_id": change_set_id,
        "idempotency_key": "same-receipt-key", "expected_selection_version": 4, "plan_fingerprint": "a" * 64,
    }
    with pytest.raises(GatewayError) as lost:
        await bridge.dispatch("apply_knowledge_changes", args)
    assert lost.value.error["retryable"]
    assert (await bridge.dispatch("apply_knowledge_changes", args))["data"]["state"] == "applied"
    assert requests[0].content == requests[1].content
    assert [item.headers["Idempotency-Key"] for item in requests] == ["same-receipt-key"] * 2
    assert all(item.extensions["timeout"] == {"connect": 30, "read": 90, "write": 30, "pool": 30} for item in requests)
    await bridge.dispatch("get_knowledge_schema", {"project_id": project_id})
    assert requests[-1].extensions["timeout"]["read"] == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_workbench_read_tools_use_the_exact_frozen_scope(materials, transport):
    from vks_api.knowledge_views import ViewWrite, save_view

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.studio_base_url = "http://127.0.0.1:5193/"
    install((service, owner, pid, aid, manager), {
        "a.md": "# Entry\n\nsdkneedle request. [Next](b.md#Middle)\n",
        "b.md": "# Middle\n\nFirst requirement. [More](c.md#End)\n",
        "c.md": "# End\n\nendsentinel Second requirement.\n",
    })
    saved = save_view(service, owner, pid, ViewWrite.model_validate({
        "workspace": {"analysis_set_id": aid}, "name": "SDK fixed entry", "visibility": "project",
        "definition": {"filter": {"field": "title", "op": "eq", "value": "Entry"}},
    }), "sdk-frozen-view")
    selection = {"view_id": saved["view_id"], "view_row_version": saved["row_version"]}
    release = service.save_snapshot(owner, pid, {
        "analysis_set_id": aid, "saved_views": [{"view_id": saved["view_id"], "row_version": saved["row_version"]}],
    }, str(uuid4()))
    token = service.create_token(owner, pid, {"name": "SDK reader", "scopes": ["knowledge:read"]})["token"]
    scope = {"project_id": pid, "release_id": release["id"]}
    with live_api(web.app) as url:
        async with connect(transport, url, token) as sdk:
            await sdk.initialize()
            tools = {tool.name for tool in (await sdk.list_tools()).tools}
            assert {"get_knowledge_schema", "list_knowledge_views", "collect_knowledge_evidence"} <= tools
            assert tools.isdisjoint({"save_knowledge_schema", "apply_knowledge_changes", "run_knowledge_maintenance"})

            async def call(name, args):
                result = await sdk.call_tool(name, args)
                assert not result.isError, result.structuredContent
                return result.structuredContent

            schema = await call("get_knowledge_schema", scope)
            assert schema["data"]["available"]
            views = await call("list_knowledge_views", scope)
            assert views["data"]["items"][0]["name"] == "SDK fixed entry"
            result = await call("search_knowledge", {
                **scope, **selection, "query": "sdkneedle", "reference_depth": 2, "retrieval_mode": "keyword",
            })
            assert result["retrieval"]["reached_depth"] == 2
            assert [row["traversal"]["depth"] for row in result["data"] if "traversal" in row] == [1, 2]
            first = (await call("collect_knowledge_evidence", {
                **scope, **selection, "operation": "collect", "question": "sdkneedle", "page_size": 1,
            }))["data"]
            assert first["scope"]["release_id"] == release["id"] and first["next_cursor"]
            more = (await call("collect_knowledge_evidence", {
                **scope, "operation": "read", "pack_id": first["pack_id"], "cursor": first["next_cursor"],
            }))["data"]
            assert more["items"][0]["traversal"]["depth"] == 1
            exact = more["items"][0]["source"]
            assert "First requirement" in more["items"][0]["quote"]
            hit = next(row for row in result["data"] if row["entity"]["entity_revision_id"] == exact["section_revision_id"])
            assert all(value in hit["studio_url"] for value in (release["id"], exact["section_revision_id"]))
            incoming = await call("search_knowledge", {
                **scope, "query": "endsentinel", "reference_depth": 2,
                "reference_direction": "incoming", "retrieval_mode": "keyword",
            })
            assert incoming["retrieval"]["requested_direction"] == "incoming"
            assert [
                (row["entity"]["name"], [step["direction"] for step in row["traversal"]["steps"]])
                for row in incoming["data"] if row["match_kind"] == "reference"
            ] == [("Middle", ["incoming"]), ("Entry", ["incoming", "incoming"])]
            reverse_pack = await call("collect_knowledge_evidence", {
                **scope, "operation": "collect", "question": "endsentinel", "reference_direction": "incoming",
            })
            assert any("More" in item["quote"] and item["traversal"]["steps"][-1]["direction"] == "incoming"
                       for item in reverse_pack["data"]["items"] if item.get("traversal"))
            wrong = await sdk.call_tool("collect_knowledge_evidence", {
                "project_id": pid, "analysis_set_id": aid, "operation": "collect", "question": "sdkneedle",
            })
            assert wrong.isError


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_full_workbench_apply_replay_and_compensation(materials, transport):
    import sys
    from contextlib import AsyncExitStack
    from pathlib import Path

    import httpx
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client
    from vks_api.mcp_gateway import FULL, APIBridge, create_http_app

    from tests.documents.test_reference_core import documents

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    work = service, owner, pid, aid, manager
    install(work, {
        "a.md": "# Alpha\n\nOld A. [Rule](b.md#Beta)\n",
        "b.md": "# Beta\n\nOld B.\n",
    })
    actual = list(documents(work).values())
    token = service.create_token(owner, pid, {
        "name": "Workbench edit", "scopes": ["knowledge:read", "knowledge:edit"],
    })["token"]
    baseline = {"project_id": pid, "analysis_set_id": aid}
    with live_api(web.app) as url, live_api(create_http_app(APIBridge(url), FULL)) as gateway:
        async with AsyncExitStack() as stack:
            if transport == "stdio":
                root = Path(__file__).resolve().parents[2]
                params = StdioServerParameters(
                    command=sys.executable, args=["-m", "vks_api.mcp_gateway", "--profile", FULL],
                    env={"PYTHONPATH": str(root / "services/api"), "VKS_API_URL": url, "VKS_TOKEN": token},
                )
                receive, send = await stack.enter_async_context(stdio_client(params))
            else:
                client = await stack.enter_async_context(
                    httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False)
                )
                receive, send, _ = await stack.enter_async_context(streamable_http_client(gateway + "/mcp", http_client=client))
            sdk = await stack.enter_async_context(ClientSession(receive, send))
            await sdk.initialize()

            async def call(name, args):
                result = await sdk.call_tool(name, args)
                assert not result.isError, result.structuredContent
                return result.structuredContent["data"]

            definitions = await call("get_knowledge_schema", baseline)
            schema = await call("save_knowledge_schema", {
                "project_id": pid, "expected_schema_version": definitions["schema_version"],
                "idempotency_key": "sdk-schema", "properties": [*definitions["properties"], {
                    "property_id": "sdk_reviewed", "key": "sdk_reviewed", "label": "已核对", "type": "boolean",
                }],
            })
            assert schema["schema_version"] == definitions["schema_version"] + 1
            view = await call("save_knowledge_view", {
                "project_id": pid, "operation": "save", "idempotency_key": "sdk-view",
                "workspace": {"analysis_set_id": aid}, "name": "A only",
                "definition": {"filter": {"field": "title", "op": "eq", "value": "Alpha"}},
            })
            saved_view = await call("list_workspace_documents", {
                **baseline, "view_id": view["view_id"], "view_row_version": view["row_version"],
            })
            assert saved_view["total"] == 1 and saved_view["items"][0]["title"] == "Alpha"
            auto = {"project_id": pid, "analysis_set_id": aid}
            status = await call("configure_knowledge_maintenance", {**auto, "operation": "status"})
            assert not status["enabled"] and not status["recent"]
            started = await call("configure_knowledge_maintenance", {
                **auto, "operation": "check", "expected_version": status["version"], "idempotency_key": "sdk-auto",
            })
            assert not started["enabled"] and started["recent"][0]["job_id"]
            page = await call("configure_knowledge_maintenance", {**auto, "operation": "status", "compact": True})
            assert page["recent"][0]["run_id"] == started["recent"][0]["run_id"]
            grouped = await call("configure_knowledge_maintenance", {**auto, "operation": "status", "grouped": True})
            task_id = grouped["recent"][0]["task"]["id"]
            activities = await call("configure_knowledge_maintenance", {**auto, "operation": "status", "task_id": task_id})
            assert activities["recent"][0]["run_id"] == task_id
            older = await call("configure_knowledge_maintenance", {
                **auto, "operation": "status", "compact": True, "before": page["recent"][0]["run_id"],
            })
            assert older["recent"] == []
            maintenance = await call("configure_knowledge_maintenance", {
                "project_id": pid, "operation": "save", "idempotency_key": "sdk-rule", "name": "SDK maintenance",
                "enabled": True, "scope": {"target_document_ids": [actual[0]["id"]]}, "trigger": "manual",
                "actions": ["collect_evidence"],
            })
            assert (await call("configure_knowledge_maintenance", {
                "project_id": pid, "operation": "get",
            }))[0]["rule_id"] == maintenance["rule_id"]
            assert await call("configure_knowledge_maintenance", {
                "project_id": pid, "operation": "get", "offset": 1, "limit": 1,
            }) == []
            catalog = await call("list_workspace_documents", baseline)
            run = await call("run_knowledge_maintenance", {
                **baseline, "idempotency_key": "sdk-run", "rule_id": maintenance["rule_id"],
                "expected_rule_version": maintenance["row_version"],
                "expected_selection_version": catalog["selection_version"],
            })
            assert run["state"] == "queued"
            disabled = await call("configure_knowledge_maintenance", {
                "project_id": pid, "operation": "disable", "idempotency_key": "sdk-disable",
                "rule_id": maintenance["rule_id"], "row_version": maintenance["row_version"],
            })
            assert disabled["enabled"] is False
            writes = []
            for row in actual:
                head = await call("get_workspace_document", {
                    **baseline, "document_id": row["id"], "revision_id": row["revision_id"],
                })
                writes.append({
                    "document_id": row["id"], "base_revision_id": row["revision_id"],
                    "row_version": head["row_version"], "expected_body_sha256": head["body_sha256"],
                    "markdown": head["markdown"].replace("Old", "New"), "reason": "Exact source verification",
                })
            # With no explicit pack the call must reach the model permission check.
            denied = await sdk.call_tool("prepare_knowledge_changes", {
                **baseline, "idempotency_key": "auto-evidence", "generation": "existing_ai_job",
                "expected_selection_version": catalog["selection_version"],
                "instruction": "依据「Beta」补充说明", "document_ids": [actual[0]["id"]],
            })
            assert denied.isError and "VKS_FORBIDDEN" in str(denied), denied
            plan = await call("prepare_knowledge_changes", {
                **baseline, "idempotency_key": "prepare-group", "mode": "dependency_groups",
                "expected_selection_version": catalog["selection_version"], "writes": writes,
            })
            assert len(plan["dependency_groups"]) == 1
            apply = {
                "project_id": pid, "operation": "apply", "idempotency_key": "apply-group",
                "change_set_id": plan["change_set_id"], "plan_fingerprint": plan["plan_fingerprint"],
                "expected_selection_version": plan["current_selection_version"],
            }
            receipt = await call("apply_knowledge_changes", apply)
            assert receipt["state"] == "applied" and len(receipt["receipts"][0]["new_revision_ids"]) == 2
            assert await call("apply_knowledge_changes", apply) == receipt
            undo = await call("apply_knowledge_changes", {
                **apply, "operation": "revert", "idempotency_key": "prepare-undo",
                "expected_selection_version": receipt["current_selection_version"],
            })
            undone = await call("apply_knowledge_changes", {
                **apply, "idempotency_key": "commit-undo", "change_set_id": undo["change_set_id"],
                "plan_fingerprint": undo["plan_fingerprint"], "expected_selection_version": undo["current_selection_version"],
            })
            assert undone["state"] == "applied"
            latest = await call("list_workspace_documents", baseline)
            for row in latest["documents"]:
                verified = await call("get_workspace_document", {
                    **baseline, "document_id": row["document_id"], "revision_id": row["revision_id"],
                })
                assert "Old" in verified["markdown"] and "New" not in verified["markdown"]


@pytest.mark.asyncio
async def test_cleanup_replay_and_stale_restore_through_sdk(materials):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from vks_api.mcp_gateway import FULL, APIBridge, create_http_app

    from tests.interactive.test_prototype_retirement import migrate

    web, service, owner, _, _ = materials
    pid, aid = migrate(materials, False)
    token = service.create_token(owner, pid, {
        "name": "Cleanup SDK", "scopes": ["knowledge:read", "knowledge:edit", "trace:read", "source:read"],
    })["token"]
    with live_api(web.app) as url, live_api(create_http_app(APIBridge(url), FULL)) as gateway:
        async with (
            httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as client,
            streamable_http_client(gateway + "/mcp", http_client=client) as (receive, send, _),
            ClientSession(receive, send) as sdk,
        ):
            await sdk.initialize()

            async def command(operation, **values):
                result = await sdk.call_tool("configure_knowledge_maintenance", {
                    "project_id": pid, "analysis_set_id": aid, "operation": operation, **values,
                })
                assert not result.isError, result.structuredContent
                return result.structuredContent["data"]

            started = await command("enable", expected_version=0, idempotency_key="start")
            service.process_job(started["recent"][0]["job_id"])
            status = await command("status")
            item = status["recent"][0]
            assert item["cleanup"][0]["reason"] == "removed"
            form = {"run_id": item["run_id"], "expected_version": status["version"],
                    "expected_selection_version": status["selection_version"]}
            stale = await sdk.call_tool("configure_knowledge_maintenance", {
                "project_id": pid, "analysis_set_id": aid, "operation": "restore_cleanup", **form,
                "expected_selection_version": status["selection_version"] - 1, "idempotency_key": "stale",
            })
            assert stale.isError
            restored = await command("restore_cleanup", **form, idempotency_key="restore")
            replay = await command("restore_cleanup", **form, idempotency_key="restore")
            assert restored["recent"][0]["restored_release_id"]
            assert restored["selection_version"] == replay["selection_version"]
