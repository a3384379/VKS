"""Verify the narrow Site authoring interface with the real MCP client SDK."""

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from vks_api.models import Analysis, Evidence, Job, Relation, Release, Selection
from vks_api.object_store import ObjectCatalog

from tests.interactive import test_business_graph_supplements, test_business_graphs
from tests.ui.test_frontend_browser import live_api
from tests.versioning.test_post_merge_audit import inventory

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory

SITE_TOOLS = {
    "configure_knowledge_maintenance",
    "list_projects", "open_workspace", "list_workspace_documents", "get_workspace_document",
    "save_workspace_document", "save_workspace_snapshot", "list_business_graphs", "inspect_business_graph", "get_business_graph_improvement_plan",
    "get_business_graph_authoring", "save_business_graph", "get_business_graph_gap", "submit_business_graph_gap_evidence", "reassess_business_graph_gaps", "import_business_graph_supplements",
    "begin_sync_session", "report_sync_progress", "complete_sync_session", "get_sync_session",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("catalogue", [False, True])
async def test_live_site_mcp_authoring_and_access_fence(pilot, catalogue):
    app = pilot["web"].app
    service, owner, analysis_id = pilot["service"], pilot["owner"], pilot["aid"]
    service.catalogue_writes = catalogue
    project_id, previous_release = pilot["raw"]["project_id"], pilot["scope"]["release_id"]
    graph_key = pilot["raw"]["graph_key"]
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{project_id}.json", {
        "schema_version": 1, "project_id": project_id,
        "menus": [{"graph_key": graph_key, "menu": pilot["raw"]["menu"], "source_release_id": previous_release}],
    })
    grant = service.create_token(owner, project_id, {
        "name": "Site author", "scopes": ["knowledge:read", "knowledge:edit", "source:import", "source:read", "trace:read"],
    })
    authorization = {"Authorization": "Bearer " + grant["token"]}
    probe = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "list_projects", "arguments": {}},
    }

    with live_api(app) as url:
        endpoint = url + "/api/v3/site-mcp"
        async with httpx.AsyncClient(trust_env=False) as bare:
            discovery = await bare.post(endpoint, json={
                "jsonrpc": "2.0", "id": 0, "method": "server/discover",
            })
            assert discovery.status_code == 200
            assert discovery.json()["result"] == {"supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}}
            assert (await bare.post(endpoint, json=probe)).status_code == 401
            assert (await bare.post(endpoint, json=probe, headers={"Authorization": "Bearer invalid"})).status_code == 401

        async with (
            httpx.AsyncClient(headers=authorization, trust_env=False) as client,
            streamable_http_client(endpoint, http_client=client) as (read, write, _),
            ClientSession(read, write) as sdk,
        ):
            initialize = await sdk.initialize()
            assert initialize.serverInfo.name == "vks-site-authoring"
            exposed = {tool.name: tool.inputSchema for tool in (await sdk.list_tools()).tools}
            assert set(exposed) == SITE_TOOLS
            branches = exposed["configure_knowledge_maintenance"]["oneOf"]
            for branch in branches:
                assert "project_id" in branch["required"]
                assert branch["properties"]["project_id"]["format"] == "uuid"
                if "idempotency_key" in branch["required"]:
                    assert "idempotency_key" in branch["properties"]
            # Simulate a host that only forwards fields visible on the selected branch.
            fields = next(b["properties"] for b in branches if b["properties"]["operation"].get("const") == "status")
            args = dict(project_id=project_id, analysis_set_id=analysis_id, operation="status", compact=True, grouped=True)
            reply = await sdk.call_tool("configure_knowledge_maintenance", {k: v for k, v in args.items() if k in fields})
            assert not reply.isError and reply.structuredContent["data"]["recent"] == []
            with pytest.raises(McpError):
                await sdk.call_tool("configure_knowledge_maintenance", {k: v for k, v in args.items() if k != "project_id"})
            projects = await sdk.call_tool("list_projects", {})
            assert not projects.isError and [row["id"] for row in projects.structuredContent["data"]] == [project_id]
            with pytest.raises(McpError) as unsupported:
                await sdk.call_tool("export_knowledge", {"project_id": project_id})
            assert unsupported.value.error.code == -32602

            async def call(tool_name, **args):
                reply = await sdk.call_tool(tool_name, {"project_id": project_id, **args})
                assert not reply.isError, reply.structuredContent
                return reply.structuredContent["data"]

            current = await call("open_workspace")
            assert current["analysis_set_id"] == analysis_id and current["editable"]
            status = await call("configure_knowledge_maintenance", operation="status", analysis_set_id=analysis_id)
            assert status["version"] == 0 and not status["enabled"]
            catalog = await call("list_business_graphs", analysis_set_id=analysis_id)
            assert next(row for row in catalog["modules"] if row["graph_key"] == graph_key)["release_id"] == previous_release
            report = await call("inspect_business_graph", analysis_set_id=analysis_id, graph_key=graph_key)
            assert report["module_count"] == 1 and report["modules"][0]["graph_key"] == graph_key
            plan = await call("get_business_graph_improvement_plan", release_id=previous_release, graph_key=graph_key)
            assert plan["instructions"] and plan["modules"][0]["fingerprint"]
            previous = await call("get_business_graph_authoring", release_id=previous_release, graph_key=graph_key)
            documents = await call("list_workspace_documents", analysis_set_id=analysis_id, query="public.md")
            document, = documents["documents"]
            document_id, revision_id = document["document_id"], document["revision_id"]
            original = await call(
                "get_workspace_document", analysis_set_id=analysis_id,
                document_id=document_id, revision_id=revision_id,
            )
            source = "Site MCP exact evidence from the updated Markdown."
            write_args = {
                "analysis_set_id": analysis_id, "document_id": document_id,
                "base_revision_id": revision_id, "row_version": document["row_version"], "idempotency_key": "site-document",
                "markdown": original["markdown"] + "\n\n## Site MCP rule\n\n" + source + "\n",
            }
            updated = await call("save_workspace_document", **write_args)
            # Simulate a lost response after commit. The retried request still
            # has its original (now stale) row version and must reuse the receipt.
            assert await call("save_workspace_document", **write_args) == updated
            saved_revision = updated["entity_revision_id"]
            latest = await call("list_workspace_documents", analysis_set_id=analysis_id, query="public.md")
            tables = (Analysis, Selection, Relation, Evidence, ObjectCatalog)
            before = inventory(service, *tables)
            save_args = {
                "analysis_set_id": analysis_id, "name": "Site MCP publication",
                "expected_selection_version": latest["selection_version"],
                "expected_documents": [{"document_id": document_id, "revision_id": saved_revision}],
            }
            if catalogue:
                blocked = await sdk.call_tool("save_workspace_snapshot", {
                    "project_id": project_id, **save_args, "idempotency_key": "site-snapshot",
                })
                assert blocked.isError and blocked.structuredContent["error"]["code"] == "VKS_STATE_CONFLICT"
                details = blocked.structuredContent["error"]["details"]
                assert details["reason"] == "graph_update_pending" and details["snapshot_saved"] is False
                service.process_job(details["job_id"])
                with service.Session() as session:
                    assert session.get(Job, details["job_id"]).state == "succeeded"
                refreshed = await call("list_workspace_documents", analysis_set_id=analysis_id, query="public.md")
                assert refreshed["selection_version"] == save_args["expected_selection_version"]
                assert refreshed["documents"][0]["revision_id"] == saved_revision
                before = inventory(service, *tables)
            snapshot = await call("save_workspace_snapshot", **save_args, idempotency_key="site-snapshot")
            assert await call("save_workspace_snapshot", **save_args, idempotency_key="site-snapshot") == snapshot
            if catalogue:
                pins = [snapshot]
                for index in (2, 3):
                    pins.append(await call("save_workspace_snapshot", **save_args, idempotency_key=f"site-snapshot-{index}"))
                assert inventory(service, *tables) == before
                with service.db() as session:
                    rows = [session.get(Release, pin["id"]) for pin in pins]
                    assert len({row.id for row in rows}) == 3
                    assert len({row.commit_id for row in rows}) == 1
                    assert all(row.storage_format == "state_root" for row in rows)
                snapshot = pins[-1]
            saved = await call(
                "get_workspace_document", release_id=snapshot["id"], document_id=document_id, revision_id=saved_revision,
            )
            assert source in saved["markdown"]
            section = next(item for item in saved["sections"] if item["name"] == "Site MCP rule")
            context = await call("get_business_graph_authoring", graph_key=graph_key, release_id=snapshot["id"])
            assert context["graph"] is None
            assert context["manifest_sha256"] == snapshot["manifest_sha256"]
            old_graph = previous["graph"]
            new_graph = {
                **old_graph, "release_id": snapshot["id"], "manifest_sha256": context["manifest_sha256"],
                "menu": context["menu"], "title": "Site MCP graph",
                "evidence": [
                    {**item, "document_revision_id": saved_revision, "section_revision_id": section["entity_revision_id"],
                     "content_sha256": section["content_sha256"]} if item["key"] == "public" else item
                    for item in old_graph["evidence"]
                ],
            }
            stored = await call(
                "save_business_graph", graph_key=graph_key, release_id=snapshot["id"],
                base_graph_version=context["graph_version"], graph=new_graph,
            )
            assert stored["graph"]["evidence"][0]["section_revision_id"] == section["entity_revision_id"]
            assert (await call("open_workspace"))["editable"]
            current_graphs = await call("list_business_graphs", analysis_set_id=analysis_id)
            assert next(row for row in current_graphs["modules"] if row["graph_key"] == graph_key)["release_id"] == snapshot["id"]
            assert await call("get_business_graph_authoring", graph_key=graph_key, release_id=previous_release) == previous

            graph_release = snapshot["id"] if catalogue else previous_release
            saved_catalog = await call("list_business_graphs", release_id=graph_release)
            graph_item = next(row for row in saved_catalog["modules"] if row["graph_key"] == graph_key)
            pending = next(row for row in graph_item["gaps"] if row["question"] == "Visible question")
            markdown = test_business_graph_supplements.manifest(
                graph_key, graph_release, graph_item["release_no"], graph_item["menu"]["page_ref"],
            ) + test_business_graph_supplements.gap(pending["key"], "已核实")
            markdown += "\n### 合成的测试正文\n\n" + "请核对合成记录。" * 5000 + "\n"
            current = await call("open_workspace")
            import_args = {
                "analysis_set_id": analysis_id,
                "idempotency_key": "site-inline-graph-supplement",
                "expected_selection_version": current["selection_version"],
                "documents": [{"filename": "example.md", "markdown": markdown}],
            }
            imported = await call("import_business_graph_supplements", **import_args)
            assert imported == await call("import_business_graph_supplements", **import_args)
            assert imported["linked_files"] == imported["linked_gaps"] == 1 and not imported["unmatched"]
            link, = imported["links"]
            assert (link["gap_key"], link["status"]) == (pending["key"], "待补资料")
            refreshed = await call("list_business_graphs", release_id=graph_release)
            assert refreshed["closed_gap_count"] == saved_catalog["closed_gap_count"]
            assert refreshed["gap_count"] == saved_catalog["gap_count"]
            inline_document = await call(
                "get_workspace_document", release_id=imported["source_release_id"],
                document_id=link["document_id"], revision_id=link["document_revision_id"],
            )
            assert inline_document["markdown"] == markdown

        reader = service.create_token(owner, project_id, {"name": "Site reader", "scopes": ["knowledge:read"]})
        limited_writer = service.create_token(owner, project_id, {
            "name": "Limited Site writer", "scopes": ["knowledge:read", "knowledge:edit", "source:import", "source:read"],
        })
        write_probe = {
            **probe,
            "params": {
                "name": "save_workspace_document",
                "arguments": {
                    "project_id": project_id,
                    "analysis_set_id": analysis_id,
                    "document_id": document_id,
                    "base_revision_id": saved_revision,
                    "row_version": updated["row_version"],
                    "markdown": "Reject write from read-only grant.",
                    "idempotency_key": "site-forbidden-update",
                },
            },
        }
        service.revoke_token(owner, project_id, grant["id"])
        async with httpx.AsyncClient(trust_env=False) as bare:
            denied = await bare.post(endpoint, json=write_probe, headers={"Authorization": "Bearer " + reader["token"]})
            assert denied.status_code == 200
            result = denied.json()["result"]
            assert result["isError"] and result["structuredContent"]["error"]["code"] == "VKS_FORBIDDEN"
            inline_probe = {
                **probe, "params": {
                    "name": "import_business_graph_supplements", "arguments": {"project_id": project_id, **import_args},
                },
            }
            for credential in (reader, limited_writer):
                inline_denied = await bare.post(endpoint, json=inline_probe, headers={"Authorization": "Bearer " + credential["token"]})
                assert inline_denied.status_code == 200
                denied_inline_result = inline_denied.json()["result"]
                assert denied_inline_result["isError"] and denied_inline_result["structuredContent"]["error"]["code"] == "VKS_FORBIDDEN"
            assert (await bare.post(endpoint, json=probe, headers=authorization)).status_code == 401


@pytest.mark.asyncio
async def test_snapshot_large_workspace_and_transport_validation(materials):
    from uuid import uuid4

    from tests.interactive import test_materials
    from tests.interactive.test_document_navigation import zip_docs

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    service.catalogue_writes = True
    files = [(f"rule-{i}.md", f"# 业务规则 {i}\n\n章节正文 {i}") for i in range(255)]
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", zip_docs(files), filename="rules.zip")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    current = test_materials.selected(service, owner, pid, aid)
    pins = [{"document_id": d["id"], "revision_id": d["revision_id"]} for d in current["documents"]]
    assert len(pins) == len(files)
    grant = service.create_token(owner, pid, {
        "name": "Snapshot", "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"],
    })
    args = {"project_id": pid, "analysis_set_id": aid, "name": "账单中心快照", "expected_documents": pins,
            "expected_selection_version": current["selection_version"], "idempotency_key": str(uuid4())}
    with live_api(web.app) as base:
        async with (
            httpx.AsyncClient(headers={"Authorization": "Bearer " + grant["token"]}, trust_env=False) as client,
            streamable_http_client(base + "/api/v3/site-mcp", http_client=client) as (read, write, _),
            ClientSession(read, write) as sdk,
        ):
            await sdk.initialize()
            before = inventory(service, Release)
            for invalid in ("中文编号", "bad\nkey", " leading", "trailing "):
                result = await sdk.call_tool("save_workspace_snapshot", {**args, "idempotency_key": invalid})
                assert result.isError and result.structuredContent["error"]["code"] == "VKS_INVALID_INPUT"
                assert "ASCII" in result.structuredContent["error"]["message"]
            stale = pins[:-1] + [dict(pins[-1], revision_id=str(uuid4()))]
            result = await sdk.call_tool("save_workspace_snapshot", {
                **args, "idempotency_key": str(uuid4()), "expected_documents": stale,
            })
            assert result.isError and result.structuredContent["error"]["code"] == "VKS_VERSION_CONFLICT"
            assert inventory(service, Release) == before
            result = await sdk.call_tool("save_workspace_snapshot", args)
            assert not result.isError, result.structuredContent
            repeated = await sdk.call_tool("save_workspace_snapshot", args)
            assert repeated.structuredContent["data"] == result.structuredContent["data"]
            assert inventory(service, Release) == (before[0] + 1,)


@pytest.mark.asyncio
async def test_bridge_rejects_invalid_header_before_network():
    from vks_api.mcp_gateway import APIBridge, GatewayError

    keys = []

    def receive(request):
        keys.append(request.headers["Idempotency-Key"])
        return httpx.Response(200, json={"data": {}})

    bridge = APIBridge("http://127.0.0.1", "test", transport=httpx.MockTransport(receive))
    for key in ("业务资料", "id\r\nvalue", "prefix\x7f", " key", "key ", "", "key\tvalue"):
        with pytest.raises(GatewayError) as err:
            await bridge.request("POST", "/save", key=key)
        assert err.value.error["code"] == "VKS_INVALID_INPUT"
    await bridge.request("POST", "/save", key="existing key")
    assert keys == ["existing key"]
