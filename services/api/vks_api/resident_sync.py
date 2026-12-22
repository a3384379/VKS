"""Browser-independent execution of one explicitly delegated MaterialSync source."""

import os
import re
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, Header, Request, Response
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from packages.collector.pairing import fixed_origin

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
from .materials import ROOT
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


class PairRequest(Input):
    analysis_set_id: Ref
    source_id: Ref
    source_wins: Literal[True]
    transfer: bool = False


class Redeem(Input):
    filename: str = Field(min_length=1, max_length=255, pattern=r'^[^./~\\:*?"<>|][^/\\:*?"<>|]*\.[hH][tT][mM][lL]?$')
    size: int = Field(gt=0, le=128 * 1048576)
    device_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def configured_origin():
    try:
        if os.getenv("VKS_RESIDENT_SYNC") == "1":
            return fixed_origin(os.getenv("VKS_COLLECTOR_ORIGIN", ""))
    except ValueError:
        pass
    raise DomainError("VKS_STATE_CONFLICT", "尚未配置固定 HTTPS 采集入口，原配对保持不变。", 409)


def can_transfer(row, pending):
    return (
        pending.get("expires", "") > now()
        and pending.get("previous") == row.device
        and not row.state.get("paused")
        and not (row.pairing and row.expires > now())
        and pending.get("origin") == configured_origin()
    )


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


def authenticate(s, sid, request, *, heartbeat=False):
    auth = request.headers.get("authorization", "")
    denied = DomainError("VKS_UNAUTHENTICATED", "设备授权无效或已过期", 401)
    if not re.fullmatch(r"Bearer vks_device_[a-f0-9]{64}", auth):
        raise denied
    row = s.get(SyncSource, sid, with_for_update=True)
    secret = auth[7:]
    pending = row.state.get("_handoff", {}) if row else {}
    if heartbeat and pending and secrets.compare_digest(pending.get("candidate", ""), sha(secret)):
        if not can_transfer(row, pending):
            raise denied
        # Commit only after local DPAPI persistence. Authorization and heartbeat
        # below share this transaction, so any failure restores the old device.
        state = dict(row.state)
        state.pop("_handoff")
        row.device = sha(secret)
        state.update(
            resident=True,
            source_wins=True,
            label=pending["label"],
            handbook=pending["kind"] == "handbook",
            prototype=pending["kind"] == "prototype",
            _resident={"expires": future(IDLE_SECONDS)},
        )
        state.setdefault("scan", False)
        if not pending["previous"]:
            state.update(confirmed=False, scan=row.settings.get("schedule") != "manual")
        row.state = state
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
        row, secret, grant = authenticate(s, sid, request, heartbeat=heartbeat)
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


def installer_available():
    return bool(
        os.getenv("VKS_COLLECTOR_INSTALLER") and re.fullmatch("[a-f0-9]{64}", os.getenv("VKS_COLLECTOR_SHA256", ""))
    )


def install_resident_sync(app, service, actor, envelope):
    @app.get(
        "/api/v3/collector-installer",
        response_class=Response,
        responses={200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    def download_installer(a: Annotated[Actor, Depends(actor)]):
        if not a.human or not installer_available():
            raise DomainError("VKS_NOT_FOUND", "尚未提供 Windows 安装包。", 404)
        path = Path(os.environ["VKS_COLLECTOR_INSTALLER"])
        if not path.is_absolute() or path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024 * 1024:
            raise DomainError("VKS_NOT_FOUND", "安装包不可用。", 404)
        raw = path.read_bytes()
        digest = sha(raw)
        require(raw.startswith(b"MZ") and digest == os.environ["VKS_COLLECTOR_SHA256"], "安装包校验失败。")
        return Response(
            raw,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": 'attachment; filename="VKS-Collector-Setup-x64.exe"',
                "Cache-Control": "no-store",
                "X-Content-SHA256": digest,
            },
        )

    @app.post("/api/v3/projects/{pid}/materials/sync/pair-code", response_model=Envelope)
    def issue_code(pid: str, form: PairRequest, request: Request, a: Annotated[Actor, Depends(actor)]):
        if not a.human:
            raise DomainError("VKS_FORBIDDEN", "请使用来源所属账号配对。", 403)
        origin = configured_origin()
        with service.db() as s:
            sync = MaterialSync(service, s, a, pid, form.analysis_set_id)
            row = sync.source(form.source_id)
            state = row.state
            require(
                not state.get("paused") and not state.get("resident") and not (row.pairing and row.expires > now()),
                "来源已暂停或正在连接。",
            )
            require(bool(row.device) == form.transfer, "设备已变化，请刷新后确认。")
            kind = (
                "prototype" if sync.packages[row.package_id].metadata_json[ROOT]["kind"] == "prototype" else "handbook"
            )
            require(not row.device or (state.get(kind) and state.get("source_wins")), "仅支持单份 HTML 文件切换。")
            key = secrets.token_hex(24)
            expires = future(300)
            row.state = {
                **state,
                "_handoff": {
                    "digest": sha(key),
                    "previous": row.device,
                    "origin": origin,
                    "kind": kind,
                    "expires": expires,
                },
            }
            service.audit(s, a, pid, "material.resident.issue", row.id)
            return envelope(
                request, {"code": f"VKS1|{origin[8:]}|{row.id}|{key}", "expires": expires, "origin": origin}
            )

    @app.post(PREFIX + "/pair", response_model=Envelope)
    def redeem(sid: str, body: Redeem, request: Request):
        auth = request.headers.get("authorization", "")
        denied = DomainError("VKS_UNAUTHENTICATED", "配对码无效、已使用或已过期。", 401)
        if not re.fullmatch(r"Bearer vks_pair_[0-9a-f]{48}", auth):
            raise denied
        with service.db() as s:
            row = s.get(SyncSource, sid, with_for_update=True)
            pending = row.state.get("_handoff", {}) if row else {}
            if (
                not pending
                or not secrets.compare_digest(pending.get("digest", ""), sha(auth.removeprefix("Bearer vks_pair_")))
                or not can_transfer(row, pending)
            ):
                raise denied
            owner = current_actor(service, row.owner_id, row.project_id, s)
            sync = MaterialSync(service, s, owner, row.project_id, row.analysis_id)
            sync.source(sid)
            label = body.filename[:64]
            require(not row.device or row.state.get("label") == label, "请选择与原配对相同的文件。")
            require(body.size <= sync.html_limit(row, sync.packages[row.package_id]) * 1048576, "文件超出来源限制。")
            candidate = {**pending, "candidate": body.device_digest, "label": label}
            candidate.pop("digest")
            row.state = {**row.state, "_handoff": candidate}
            service.audit(s, owner, row.project_id, "material.resident.redeem", row.id)
            return envelope(request, {"kind": pending["kind"], "source_id": row.id})

    @app.post("/api/v3/projects/{pid}/materials/sync/resident", response_model=Envelope)
    def delegate(pid: str, form: Delegate, request: Request, a: Annotated[Actor, Depends(actor)]):
        if not a.human:
            raise DomainError("VKS_FORBIDDEN", "请使用来源所属账号配对。", 403)
        with service.db() as s:
            sync = MaterialSync(service, s, a, pid, form.analysis_set_id)
            row = sync.source(form.source_id)
            require(
                not row.device and not (row.pairing and row.expires > now()), "来源已配对或正在连接，请先核对原设备。"
            )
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
                for k in (
                    "scan",
                    "checked",
                    "confirmed",
                    "scheduled_at",
                    "handbook",
                    "prototype",
                    "request_original",
                    "label",
                )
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
