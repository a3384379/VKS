"""One-use Studio handoff. Only an origin, source identifier and temporary secret travel in the code."""

import re
import secrets
from hashlib import sha256
from uuid import UUID

import httpx

from packages.analyzers.vks_ingest import MAX_TRANSPORT_BYTES

from .collector_http import collector_proxy
from .windows_files import read_windows_html


def fixed_origin(value):
    # No userinfo, URL paths, credentials, control characters or rotating Quick Tunnels.
    host = value.removeprefix("https://")
    if (
        not value.startswith("https://")
        or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?::[1-9][0-9]{0,4})?", host)
        or host.split(":")[0].endswith(".trycloudflare.com")
        or (":" in host and int(host.split(":")[1]) > 65535)
    ):
        raise ValueError("需要固定 HTTPS 采集域名")
    return value


def parse_code(text):
    version, host, sid, key = text.strip().split("|")
    if version != "VKS1" or not re.fullmatch("[0-9a-f]{48}", key):
        raise ValueError("配对码格式错误")
    return fixed_origin("https://" + host), str(UUID(sid)), key


def redeem(code, path, *, reader=read_windows_html, transport=None, verify=True, proxy_port=None):
    origin, sid, key = parse_code(code)
    if not path.is_absolute() or path.suffix.lower() not in (".html", ".htm"):
        raise ValueError("请选择 HTML 文件")
    import time

    from .resident_watch import stable_read

    raw, _ = stable_read(path, MAX_TRANSPORT_BYTES, time.sleep, reader)
    if b"\0" in raw or not raw.decode("utf-8-sig").strip():
        raise ValueError("文件不可读")
    token = "vks_device_" + secrets.token_hex(32)
    if not verify:
        raise ValueError("必须验证 HTTPS")
    # No file contents or long-lived token are sent in this step.
    with httpx.Client(
        proxy=collector_proxy(origin, proxy_port),
        verify=verify, transport=transport, trust_env=False, follow_redirects=False, timeout=15
    ) as client:
        response = client.post(
            f"{origin}/api/v3/collector/{sid}/pair",
            headers={"Authorization": "Bearer vks_pair_" + key},
            json={"filename": path.name, "size": len(raw), "device_digest": sha256(token.encode()).hexdigest()},
        )
        response.raise_for_status()
        result = response.json()["data"]
    if result["source_id"] != sid or result["kind"] not in ("handbook", "prototype"):
        raise ValueError("配对来源不匹配")
    return {"source_id": sid, "origin": origin, "kind": result["kind"], "token": token, "path": str(path)}
