"""Read-only daily release check. Never restart a service or print credentials."""

import json
import plistlib
import subprocess
from pathlib import Path

import httpx


def verify(root, client):
    release = json.loads((root / "maintenance/current-release.json").read_text())
    build = Path(release["build_path"]).resolve()
    entry = build / "deploy/sites/mac-gateway.mjs"
    process = subprocess.check_output(
        ["ps", "-p", str(int(release["gateway_pid"])), "-o", "command="], text=True
    ).strip()
    if not process.endswith(" " + str(entry)):
        raise RuntimeError("运行中的网关与 Studio 发布目录不一致")
    for name in ("mac-gateway.mjs", "worker.mjs"):
        if (entry.parent / name).read_bytes() != (
            Path(__file__).resolve().parents[1] / "deploy/sites" / name
        ).read_bytes():
            raise RuntimeError(f"网关依赖版本不一致 {name}")

    launch = root / "maintenance" / (release["gateway_label"] + ".plist")
    config = plistlib.loads(launch.read_bytes())
    if config["ProgramArguments"][-1] != str(entry):
        raise RuntimeError("网关重启配置未指向当前发布目录")
    origin = config["EnvironmentVariables"]["VKS_SITES_ORIGINS"].split(",")[0].strip()
    headers = {
        "X-VKS-Sites-Origin": origin,
        "X-VKS-Sites-Gateway": (root / "gateway/site-gateway-token").read_text().strip(),
    }
    base = "http://127.0.0.1:5294"
    ready = client.get(base + "/api/v1/ready", headers=headers)
    if ready.status_code != 200 or any(ready.json().get(k) != release[k] for k in ("instance_id", "launcher_instance")):
        raise RuntimeError("网关未连接当前日常实例")
    project = "00000000-0000-4000-8000-000000000000"
    for route in (
        f"/api/v4/projects/{project}/knowledge/autopilot?analysis_set_id={project}&compact=true&grouped=true",
        f"/api/v5/projects/{project}/history/page?limit=1",
    ):
        if client.get(base + route, headers=headers).status_code != 401:
            raise RuntimeError("维护或版本接口未按预期到达 Studio 登录校验")
    result = client.post(
        base + "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {},
        },
    )
    tools = result.json()["result"]["tools"]
    schema = next(t["inputSchema"] for t in tools if t["name"] == "configure_knowledge_maintenance")
    if not all("project_id" in b["required"] and "project_id" in b["properties"] for b in schema["oneOf"]):
        raise RuntimeError("维护 MCP 参数分支缺少项目身份")


if __name__ == "__main__":
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=10) as http:
        verify(Path("/Volumes/VKS-Daily"), http)
    print("Site 网关、回源实例、匿名访问限制和维护 MCP 契约核对通过")
