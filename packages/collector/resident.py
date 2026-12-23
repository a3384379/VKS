"""One delegated source, no browser session or Studio account credentials."""

import json
import secrets
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from .collector_http import collector_proxy
from .sync import atomic_private


class ResidentClient:
    """Call heartbeat every 30 seconds, including during uploads, with one client per process.

    Use commit() and recover() with a private state directory for durable replay.
    The caller owns scheduling and credential storage.
    """

    def __init__(self, origin, source_id, token, *, verify=True, transport=None, proxy_port=None):
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or not verify
        ):
            raise ValueError("请使用可信的固定 HTTPS 采集地址")
        self.binding = sha256(f"{UUID(source_id)}/{token}".encode()).hexdigest()
        self.executor = secrets.token_hex(16)
        self.lease = ""
        self._origin = origin
        self._proxy = collector_proxy(origin, proxy_port)
        self._options = dict(
            base_url=f"{origin.rstrip('/')}/api/v3/collector/{UUID(source_id)}/",
            headers={"Authorization": "Bearer " + token},
            follow_redirects=False,
            trust_env=False,
            verify=verify,
            transport=transport,
            timeout=httpx.Timeout(90, connect=10),
        )

        self.http = httpx.Client(proxy=self._proxy, **self._options)

    def set_proxy_port(self, port):
        # Only between ticks, after the upload and its renewal thread have finished.
        proxy = collector_proxy(self._origin, port)
        if proxy != self._proxy:
            previous = self.http
            self.http = httpx.Client(proxy=proxy, **self._options)
            self._proxy = proxy
            previous.close()

    def close(self):
        self.http.close()

    def heartbeat(self, next_check=""):
        response = self.http.post("heartbeat", json={"executor": self.executor, "next_check": next_check})
        response.raise_for_status()
        status = response.json()["data"]
        self.lease = status.get("lease", "")
        return status

    def _post(self, action, **kwargs):
        if not self.lease:
            raise RuntimeError("请先取得采集执行权")
        headers = {"X-VKS-Lease": self.lease, **kwargs.pop("headers", {})}
        response = self.http.post(action, headers=headers, **kwargs)
        response.raise_for_status()
        return response.json()["data"]

    def preview(self, manifest):
        return self._post("preview", json=manifest)

    def upload(self, digest, content):
        return self._post(
            "upload", content=content, headers={"X-VKS-Digest": digest, "Content-Type": "application/octet-stream"}
        )["artifact_id"]

    def apply(self, body, key):
        return self._post("apply", json=body, headers={"Idempotency-Key": key})

    def commit(self, directory, body):
        """Journal before dispatch. One writer per source under the active lease."""
        path = directory / (self.binding + ".json")
        if path.exists():
            raise RuntimeError("请先恢复上次提交。")
        payload = {"key": secrets.token_hex(16), "body": body}
        atomic_private(path, json.dumps(payload, ensure_ascii=False).encode())
        return self.recover(directory)

    def recover(self, directory):
        """Run after heartbeat and before the next preview, even after a restart."""
        path = directory / (self.binding + ".json")
        if not path.exists():
            return None
        pending = json.loads(path.read_bytes())
        try:
            result = self.apply(pending["body"], pending["key"])
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 409 or error.response.json()["error"]["code"] != "VKS_SYNC_REPLAN":
                raise
            result = {"replan": True}
        path.unlink()
        return result
