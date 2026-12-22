"""Browser-independent execution of one explicitly delegated MaterialSync source."""

import re
import secrets
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import Depends, Header, Request
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .jobs import current_actor
from .material_sync import (
    HandbookMember,
    MaterialSync,
    SyncCommand,
    SyncDelta,
    SyncFile,
    SyncManifest,
    SyncSource,
    require,
)
from .models import now, uid
from .prototype_contracts import PrototypeEnvelope
from .prototype_edit import Input, Ref
from .service import Actor, DomainError, future, sha

IDLE_SECONDS = 30 * 86400
LEASE_SECONDS = 120
PREFIX = "/api/v3/collector/{sid}"
Envelope = PrototypeEnvelope[dict]


class Delegate(Input):
    analysis_set_id: Ref
    source_id: Ref
    label: str = Field(min_length=1, max_length=64, pattern=r"\S")
    kind: Literal["directory", "handbook", "prototype"]
    source_wins: Literal[True]


class Heartbeat(Input):
    executor: str = Field(pattern=r"^[a-f0-9]{32}$")
    next_check: str = Field(default="", max_length=40)


class Inventory(Input):
    files: list[SyncFile] = Field(min_length=1, max_length=5000)
    members: list[HandbookMember] | None = Field(default=None, min_length=1, max_length=4999)


class Commit(Inventory):
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    uploads: dict[str, Ref] = Field(max_length=5000)
    member_upload: Ref | None = None


def authenticate(s, sid, request):
    auth = request.headers.get("authorization", "")
    denied = DomainError("VKS_UNAUTHENTICATED", "设备授权无效或已过期", 401)
    if not re.fullmatch(r"Bearer vks_device_[a-f0-9]{64}", auth):
        raise denied
    row = s.get(SyncSource, sid, with_for_update=True)
    secret = auth[7:]
    if not row or not secrets.compare_digest(row.device, sha(secret)):
        raise denied
    grant = row.state.get("_resident", {})
    if grant.get("expires", "") <= now():
        raise denied
    return row, secret, grant


def check_lease(row, grant, request):
    lease = request.headers.get("x-vks-lease", "")
    require(
        lease.isascii()
        and not row.state.get("paused")
        and grant.get("until", "") > now()
        and secrets.compare_digest(grant["lease"], lease),
        "执行权已失效，请重新连接。",
    )


@contextmanager
def authorized(service, sid, request, *, heartbeat=False):
    with service.db() as s:
        row, secret, grant = authenticate(s, sid, request)
        if not heartbeat:
            check_lease(row, grant, request)
        owner = current_actor(service, row.owner_id, row.project_id, s)
        sync = MaterialSync(service, s, owner, row.project_id, row.analysis_id)
        sync.source(sid)
        yield sync, row, grant, {"source_id": sid, "analysis_set_id": row.analysis_id, "device": secret}


def plan_uploads(body, plan):
    changed = {item["path"] for item in plan["changes"]}
    if body.members:
        size = 4 + sum(m.size for m in body.members if m.path in changed)
        return {"members": size} if changed else {}
    return {f.digest: f.size for f in body.files if f.path in changed}


def store_upload(service, sid, request, digest, raw):
    # No transaction spans a network read. Recheck the pairing and lease after receiving bytes.
    with authorized(service, sid, request) as (sync, row, grant, _):
        expected = grant.get("expected", {})
        require(expected.get(digest) == len(raw), "请先比对本批资料。")
        actual = sha(raw)
        require(actual == digest or (digest == "members" and raw.startswith(b"VKS1")), "上传摘要不符。")
        previous = grant.get("uploaded", {}).get(digest)
        if previous:
            require(previous["digest"] == actual, "本批内容已变化，请重新比对。")
            return {"artifact_id": previous["id"]}
        payload = {
            "filename": "resident.bin",
            "media_type": "application/octet-stream",
            "size_bytes": len(raw),
            "sha256": actual,
        }
        upload = service.create_upload(sync.actor, sync.pid, payload, session=sync.s)
        sync.s.flush()
        service.put_upload(sync.actor, sync.pid, upload["upload_session_id"], raw, session=sync.s)
        artifact = upload["artifact_id"]
        uploaded = {**grant.get("uploaded", {}), digest: {"id": artifact, "digest": actual}}
        row.state = {**row.state, "_resident": {**grant, "uploaded": uploaded}}
        return {"artifact_id": artifact}


def install_resident_sync(app, service, actor, envelope):
    @app.post("/api/v3/projects/{pid}/materials/sync/resident", response_model=Envelope)
    def delegate(pid: str, form: Delegate, request: Request, a: Annotated[Actor, Depends(actor)]):
        if not a.human:
            raise DomainError("VKS_FORBIDDEN", "请使用来源所属账号配对。", 403)
        with service.db() as s:
            sync = MaterialSync(service, s, a, pid, form.analysis_set_id)
            row = sync.source(form.source_id)
            require(not row.device and not (row.pairing and row.expires > now()), "来源已配对或正在连接，请先核对原设备。")
            require(not row.state.get("paused"), "请先恢复同步。")
            scope = {"source_id": row.id, "analysis_set_id": row.analysis_id}
            code = sync.command(SyncCommand(**scope, action="pair"))["code"]
            secret = "vks_device_" + secrets.token_hex(32)
            sync.command(
                SyncCommand(
                    **scope,
                    action="connect",
                    code=code,
                    device=secret,
                    label=form.label,
                    source_wins=form.source_wins,
                    handbook=form.kind == "handbook",
                    prototype=form.kind == "prototype",
                )
            )
            expires = future(IDLE_SECONDS)
            row.state = {**row.state, "resident": True, "seen": "", "_resident": {"expires": expires}}
            service.audit(s, a, pid, "material.resident.connect", row.id)
            return envelope(request, {"source_id": row.id, "token": secret, "expires": expires})

    def lease_header(x_vks_lease: str = Header(min_length=36, max_length=36)):
        return x_vks_lease

    leased = [Depends(lease_header)]

    @app.post(PREFIX + "/heartbeat", response_model=Envelope)
    def heartbeat(sid: str, body: Heartbeat, request: Request):
        with authorized(service, sid, request, heartbeat=True) as (sync, row, grant, scope):
            if row.state.get("paused"):
                return envelope(request, {"paused": True})
            if grant.get("until", "") <= now():
                grant = {"executor": body.executor, "lease": uid()}
            require(grant["executor"] == body.executor, "另一采集进程正在运行。")
            sync.command(SyncCommand(**scope, action="heartbeat", next_check=body.next_check))
            grant = {**grant, "until": future(LEASE_SECONDS), "expires": future(IDLE_SECONDS)}
            row.state = {**row.state, "_resident": grant}
            status = {
                k: row.state[k]
                for k in ("scan", "checked", "confirmed", "scheduled_at", "handbook", "prototype", "request_original", "label")
                if k in row.state
            }
            return envelope(
                request,
                {
                    **status,
                    "settings": {**row.settings, "html_mb": sync.html_limit(row, sync.packages[row.package_id])},
                    "paused": False,
                    "lease": grant["lease"],
                    "until": grant["until"],
                    "expires": grant["expires"],
                },
            )

    @app.post(PREFIX + "/preview", response_model=Envelope, dependencies=leased)
    def preview(sid: str, body: Inventory, request: Request):
        with authorized(service, sid, request) as (sync, row, grant, scope):
            require(not any(f.target for f in body.files), "设备不能指定目标。")
            plan = sync.preview(row, SyncManifest(**scope, **body.model_dump()))
            expected = plan_uploads(body, plan)
            if grant.get("version") != plan["version"] or grant.get("expected") != expected:
                grant = {**grant, "version": plan["version"], "expected": expected, "uploaded": {}}
                row.state = {**row.state, "_resident": grant}
            # Never expose the owner's other uploads, draft paths, excerpts or conflict details.
            result = {k: plan[k] for k in ("version", "format", "compare_members") if k in plan}
            result["changes"] = [item["path"] for item in plan["changes"]]
            return envelope(request, result)

    @app.post(
        PREFIX + "/upload",
        response_model=Envelope,
        dependencies=leased,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    async def upload(sid: str, request: Request, x_vks_digest: str = Header()):
        def limit():
            with service.db() as s:
                row, _, grant = authenticate(s, sid, request)
                check_lease(row, grant, request)
                size = grant.get("expected", {}).get(x_vks_digest)
                require(size, "请先比对本批资料。")
                return size

        size = await run_in_threadpool(limit)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > size:
                raise DomainError("VKS_LIMIT_EXCEEDED", "超过比对时的文件大小。", 413)
            raw.extend(chunk)
        return envelope(request, await run_in_threadpool(store_upload, service, sid, request, x_vks_digest, bytes(raw)))

    @app.post(PREFIX + "/apply", response_model=Envelope, dependencies=leased)
    def apply(sid: str, body: Commit, request: Request, idempotency_key: str = Header()):
        with authorized(service, sid, request) as (sync, row, grant, scope):

            def commit():
                if grant.get("version") != body.version:
                    # The durable receipt lookup ran first. This execution no longer
                    # has a usable plan, so the client can safely inventory again.
                    raise DomainError("VKS_SYNC_REPLAN", "请重新比对。", 409)
                allowed = {item["id"] for item in grant.get("uploaded", {}).values()}
                require(
                    set(body.uploads.values()) <= allowed and (not body.member_upload or body.member_upload in allowed),
                    "请上传本批资料。",
                )
                receipt = sync.apply(row, SyncDelta(**scope, **body.model_dump(), automatic=True))
                row.state = {**row.state, "_resident": {k: grant[k] for k in ("executor", "lease", "until", "expires")}}
                return {
                    k: receipt[k]
                    for k in ("version", "revision_id", "count", "added", "modified", "bytes", "navigation_updated")
                    if k in receipt
                }

            return envelope(
                request,
                service.idem(
                    sync.s, sync.actor, sync.pid, "resident." + row.device, idempotency_key, body.model_dump(), commit
                ),
            )
