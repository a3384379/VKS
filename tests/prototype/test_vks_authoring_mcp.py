"""Codex can update Markdown and cite its exact saved revision in a graph."""

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import func, select
from vks_api.mcp_gateway import APIBridge, create_http_app
from vks_api.models import Analysis, Release
from vks_api.service import DomainError

from tests.interactive import test_business_graphs
from tests.prototype import test_v3_workflow

workspace = test_v3_workflow.workspace
pilot = test_business_graphs.pilot
materials = test_business_graphs.materials
use_test_data_directory = test_business_graphs.use_test_data_directory


def counts(service, project_id):
    with service.db() as db:
        return tuple(
            db.scalar(select(func.count()).select_from(model).where(model.project_id == project_id))
            for model in (Analysis, Release)
        )


def test_guarded_checkpoint_rolls_back_its_copy_if_snapshot_fails(workspace, monkeypatch):
    _, web, service, _owner, project_id, analysis_id, _, grant = workspace
    headers = {"Authorization": "Bearer " + grant["token"]}
    path = f"/api/v3/projects/{project_id}/interactive/tools/documents"
    page = web.get(path, params={"analysis_set_id": analysis_id}, headers=headers)
    assert page.status_code == 200, page.text
    data = page.json()["data"]
    document = data["documents"][0]
    before = counts(service, project_id)

    def reject(*args, **kwargs):
        assert kwargs["session"] is not None
        assert kwargs["session"].scalar(select(func.count()).select_from(Analysis)) == before[0] + 1
        raise DomainError("VKS_STATE_CONFLICT", "Test snapshot failure", 409)

    monkeypatch.setattr(service, "save_snapshot", reject)
    result = web.post(
        f"/api/v3/projects/{project_id}/materials/versions",
        json={
            "analysis_set_id": analysis_id,
            "name": "Test atomic checkpoint",
            "expected_selection_version": data["selection_version"],
            "expected_documents": [{"document_id": document["document_id"], "revision_id": document["revision_id"]}],
        },
        headers={**headers, "Idempotency-Key": "snapshot-rollback"},
    )
    assert result.status_code == 409, result.text
    assert counts(service, project_id) == before


@pytest.mark.asyncio
async def test_streamable_http_sdk_updates_markdown_and_graph(pilot):
    app, service, owner, analysis_id = pilot["web"].app, pilot["service"], pilot["owner"], pilot["aid"]
    project_id, graph_key, original_release = pilot["raw"]["project_id"], "example", pilot["scope"]["release_id"]
    test_business_graphs.private_json(
        pilot["path"].parent / "projects" / f"{project_id}.json",
        {
            "schema_version": 1,
            "project_id": project_id,
            "menus": [{"graph_key": graph_key, "menu": pilot["raw"]["menu"], "source_release_id": original_release}],
        },
    )
    grant = service.create_token(
        owner,
        project_id,
        {
            "name": "MCP author",
            "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"],
        },
    )
    original_graph_bytes = pilot["path"].read_bytes()
    gateway = create_http_app(APIBridge("http://testserver", transport=httpx.ASGITransport(app=app)))
    async with (
        gateway.router.lifespan_context(gateway),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway), headers={"Authorization": "Bearer " + grant["token"]}
        ) as client,
        streamable_http_client("http://localhost:8788/mcp", http_client=client) as (read, write, _),
        ClientSession(read, write) as sdk,
    ):
        await sdk.initialize()

        async def call(tool_name, error=None, **args):
            result = await sdk.call_tool(tool_name, {"project_id": project_id, **args})
            if error:
                assert result.isError
                assert result.structuredContent["error"]["code"] == error
            else:
                assert not result.isError, result.structuredContent
                return result.structuredContent["data"]

        current = await call("open_workspace")
        assert current["editable"] and current["analysis_set_id"] == analysis_id
        original_context = await call("get_business_graph_authoring", graph_key=graph_key, release_id=original_release)
        listed = await call("list_business_graphs", analysis_set_id=analysis_id)
        assert next(row for row in listed["modules"] if row["graph_key"] == graph_key)["release_id"] == original_release
        documents = await call("list_workspace_documents", analysis_set_id=analysis_id, limit=1)
        assert len(documents["documents"]) == 1 and documents["next_offset"] == 1
        assert len((await call("list_workspace_documents", analysis_set_id=analysis_id, offset=1))["documents"]) == 1
        selected = await call(
            "list_workspace_documents",
            analysis_set_id=analysis_id,
            query="PUBLIC.MD",
            limit=1,
        )
        document = selected["documents"][0]
        assert selected["next_offset"] is None
        document_id, old_revision_id = document["document_id"], document["revision_id"]
        original = await call(
            "get_workspace_document",
            analysis_set_id=analysis_id,
            document_id=document_id,
            revision_id=old_revision_id,
        )
        assert document["row_version"] == original["row_version"]
        update = {
            "analysis_set_id": analysis_id,
            "document_id": document_id,
            "base_revision_id": old_revision_id,
            "row_version": original["row_version"],
            "markdown": original["markdown"] + "\n\n## MCP 补充规则\n\n检查原证据后再执行。\n",
            "idempotency_key": "sdk-writes-markdown",
        }
        written = await call("save_workspace_document", **update)
        assert written == await call("save_workspace_document", **update)
        revision_id = written["entity_revision_id"]
        assert revision_id != old_revision_id
        assert any(section["name"] == "MCP 补充规则" for section in written["sections"])

        latest = await call("list_workspace_documents", analysis_set_id=analysis_id, query=document["path"], limit=1)
        assert latest["documents"][0]["revision_id"] == revision_id
        before = counts(service, project_id)
        freeze = {
            "analysis_set_id": analysis_id,
            "name": "MCP Markdown 更新",
            "expected_selection_version": latest["selection_version"],
            "expected_documents": [{"document_id": document_id, "revision_id": revision_id}],
            "idempotency_key": "sdk-checkpoint",
        }
        await call(
            "save_workspace_snapshot",
            error="VKS_VERSION_CONFLICT",
            **{**freeze, "expected_documents": [{"document_id": document_id, "revision_id": old_revision_id}]},
        )
        await call(
            "save_workspace_snapshot",
            error="VKS_VERSION_CONFLICT",
            **{**freeze, "expected_selection_version": latest["selection_version"] + 1},
        )
        assert counts(service, project_id) == before
        snapshot = await call("save_workspace_snapshot", **freeze)
        assert snapshot == await call("save_workspace_snapshot", **freeze)
        assert counts(service, project_id) == (before[0] + 1, before[1] + 1)
        saved = await call(
            "get_workspace_document",
            release_id=snapshot["id"],
            document_id=document_id,
            revision_id=revision_id,
        )
        assert saved["markdown"] == update["markdown"]
        assert (await call("open_workspace"))["editable"]
        assert service.get_document(owner, document_id, old_revision_id)["markdown"] == original["markdown"]

        target = await call("get_business_graph_authoring", graph_key=graph_key, release_id=snapshot["id"])
        assert target["graph"] is None
        new_section = next(section for section in saved["sections"] if section["name"] == "MCP 补充规则")
        draft = {
            **original_context["graph"],
            "release_id": snapshot["id"],
            "manifest_sha256": target["manifest_sha256"],
            "menu": target["menu"],
            "title": "MCP 补充收费图谱",
            "evidence": [
                {
                    **item,
                    "document_revision_id": revision_id,
                    "section_revision_id": new_section["entity_revision_id"],
                    "content_sha256": new_section["content_sha256"],
                }
                if item["key"] == "public"
                else item
                for item in original_context["graph"]["evidence"]
            ],
        }
        graph_args = {
            "graph_key": graph_key,
            "release_id": snapshot["id"],
            "base_graph_version": target["graph_version"],
            "graph": draft,
        }
        result = await call("save_business_graph", **graph_args)
        assert result == await call("save_business_graph", **graph_args)
        assert result["graph"]["evidence"][0]["section_revision_id"] == new_section["entity_revision_id"]
        listed = await call("list_business_graphs", analysis_set_id=analysis_id)
        assert next(row for row in listed["modules"] if row["graph_key"] == graph_key)["release_id"] == snapshot["id"]
        old = await call("get_business_graph_authoring", graph_key=graph_key, release_id=original_release)
        assert old == original_context and pilot["path"].read_bytes() == original_graph_bytes
