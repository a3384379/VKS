"""Read-only smoke test for a saved VKS handbook version over the official MCP SDK."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPOSITORY = Path(__file__).resolve().parents[2]
BASELINE = "回归测试基准"


async def read(session, tool, **arguments):
    response = await session.call_tool(tool, arguments)
    if response.isError:
        message = response.content[0].text if response.content else tool
        raise RuntimeError(message)
    payload = response.structuredContent or json.loads(response.content[0].text)
    return payload["data"]


async def verify(api_url, project_key, release_id, token):
    environment = {
        "VKS_API_URL": api_url,
        "VKS_TOKEN": token,
        "PYTHONPATH": os.pathsep.join((str(REPOSITORY / "services/api"), str(REPOSITORY))),
        "PYTHONUTF8": "1",
    }
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "vks_api.mcp_gateway", "--profile", "requirements-readonly"],
        env=environment,
        cwd=str(REPOSITORY),
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        projects = await read(session, "list_projects", limit=100)
        project = next((row for row in projects if row["key"] == project_key), None)
        if not project:
            raise RuntimeError(f"当前 MCP 令牌未列出项目 {project_key}")
        scope = {"project_id": project["id"]}
        if release_id:
            scope["release_id"] = release_id
            context = await read(session, "get_project_context", **scope)
        else:
            context = await read(session, "get_project_context", **scope, release_selector="latest_saved")
            scope["release_id"] = context["release"]["id"]
        page = next((row for row in context["prototype_pages"] if "星桥园区服务台" in row["label"]), None)
        if not page:
            raise RuntimeError("保存版没有可读的星桥服务台原型")
        related = await read(
            session,
            "get_interactive_context",
            **scope,
            package_id=page["package_artifact_id"],
            mode="documents",
            target={
                "route": "/desk.html",
                "frame_path": ["actualPage"],
                "selector": "#amend",
                "label": "收据更正",
            },
        )
        binding = related.get("binding")
        if not binding or "收据更正" not in {row["name"] for row in binding["sections"]}:
            raise RuntimeError("收据更正控件没有读到其保存关联")
        hits = await read(
            session, "search_knowledge", **scope, query=BASELINE, retrieval_mode="keyword", kinds=["section"], limit=10
        )
        hit = next((row for row in hits if row["entity"]["name"] == BASELINE), None)
        if not hit:
            raise RuntimeError("固定检索词未命中准确章节")
        locator = hit.get("locator") or hit["entity"].get("locator")
        if not locator or locator["release_id"] != scope["release_id"]:
            raise RuntimeError("检索结果缺少本保存版本的原文定位")
        section_id = locator["section_revision_id"]
        document = await read(
            session,
            "get_workspace_document",
            **scope,
            document_id=locator["document_id"],
            revision_id=locator["document_revision_id"],
            section_revision_ids=[section_id],
            max_chars=2000,
        )
        text = next((part["content"] for part in document["sections"] if part["section_revision_id"] == section_id), "")
        if "固定检索词为「回归测试基准」" not in text:
            raise RuntimeError("回读的准确章节与手册基准不符")
        print(
            json.dumps(
                {
                    "project": project["name"],
                    "release_id": scope["release_id"],
                    "release_no": context["release"]["release_no"],
                    "prototype_pages": len(context["prototype_pages"]),
                    "binding": "收据更正",
                    "section": BASELINE,
                    "section_revision_id": section_id,
                },
                ensure_ascii=False,
                indent=2,
            )
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default="http://127.0.0.1:8014")
    parser.add_argument("--project-key", default="vks")
    parser.add_argument("--release-id")
    args = parser.parse_args()
    token = os.getenv("VKS_TOKEN")
    if not token:
        parser.error("请通过当前进程环境提供项目只读令牌 VKS_TOKEN")
    asyncio.run(verify(args.api_url, args.project_key, args.release_id, token))
