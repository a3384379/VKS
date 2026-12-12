"""Bounded, resumable transfers over the same authenticated Studio upload sessions."""
import asyncio
import os
import time
import zlib

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from .models import Upload, now
from .service import DomainError, sha

PART_LIMIT = 512 * 1024
STAGING_LIMIT = 256 * 1024 * 1024


def _folder(service):
    folder = service.data_dir / "upload-parts"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        raise DomainError("VKS_STORAGE_ERROR", "上传缓存目录不可用", 503)
    return folder


def _part(service, upload):
    # Use only a server-generated identity. Never derive a path from the filename.
    path = _folder(service) / (sha(upload.id) + ".part")
    if path.is_symlink():
        raise DomainError("VKS_STORAGE_ERROR", "无法读取上传进度", 409)
    return path


def _reserve(service, size):
    total = 0
    for path in _folder(service).glob("*.part"):
        stat = path.lstat()
        if stat.st_mtime < time.time() - 3600:
            path.unlink(missing_ok=True)
        else:
            total += stat.st_size
    if total + size > STAGING_LIMIT:
        raise DomainError("VKS_LIMIT_EXCEEDED", "待续传文件过多，请稍后再试", 413)


def resume(service, s, actor, pid, payload):
    matches = select(Upload).filter_by(project_id=pid, created_by=actor.id, complete=False, **payload).where(
        Upload.expires_at > now()
    ).order_by(Upload.created_at.desc())
    for upload in s.scalars(matches):
        path = _part(service, upload)
        if path.is_file() and path.stat().st_size < upload.size_bytes:
            return upload
    return None


def progress(service, upload):
    path = _part(service, upload)
    return {"received_bytes": path.stat().st_size if path.exists() else 0, "part_limit": PART_LIMIT, "part_window": 2}


def _decompress(data):
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        decoded = decoder.decompress(data, PART_LIMIT + 1)
    except zlib.error:
        decoded = b""
    if not decoder.eof or decoder.unused_data or not decoded or len(decoded) > PART_LIMIT:
        raise DomainError("VKS_INVALID_INPUT", "上传分块无效或解压后超过限制", 422)
    return decoded


class _PendingPrefix(Exception):
    """A second request arrived before the adjacent block in the same window."""


def _received(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


async def receive_part(service, actor, pid, upload_id, offset, data, compressed, previous_offset):
    args = (service, actor, pid, upload_id, offset, data, compressed)
    try:
        return await run_in_threadpool(put_part, *args, previous_offset)
    except _PendingPrefix as gap:
        path, = gap.args
    # The later block stays in its bounded request buffer. No open transaction,
    # worker thread, sparse file or optimistic acknowledgement during the wait.
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, 1, 1, 1, 1):
        await asyncio.sleep(delay)
        if await run_in_threadpool(_received, path) >= offset:
            # Recheck access, expiry, offset and bytes under the normal write lock.
            return await run_in_threadpool(put_part, *args)
    raise DomainError("VKS_UPLOAD_PREFIX_PENDING", "前一分块尚未收到，请按顺序续传", 409)


def put_part(service, actor, pid, upload_id, offset, data, compressed, previous_offset=None):
    # No network reads while holding a database transaction. Only the completed,
    # verified original enters the normal artifact store and import pipeline.
    if not data or len(data) > PART_LIMIT:
        raise DomainError("VKS_INVALID_INPUT", "上传分块大小无效", 413)
    if compressed:
        data = _decompress(data)
    with service.db() as s:
        service.require(s, actor, pid, "source:import")
        upload = s.get(Upload, upload_id, with_for_update=True)
        if not upload or upload.project_id != pid or upload.created_by != actor.id:
            raise DomainError("VKS_NOT_FOUND", "未找到上传会话", 404)
        if upload.expires_at < now():
            raise DomainError("VKS_STATE_CONFLICT", "上传会话已过期，请重新同步", 409)
        if upload.complete:
            return {"complete": True, "artifact_id": upload.artifact_id, "received_bytes": upload.size_bytes}
        if offset < 0 or offset + len(data) > upload.size_bytes:
            raise DomainError("VKS_INVALID_INPUT", "上传范围超出文件长度", 422)
        path = _part(service, upload)
        prefix = _received(path)
        if previous_offset == prefix and offset > prefix:
            raise _PendingPrefix(path)
        if offset == prefix:
            _reserve(service, len(data))
        with open(path, "a+b", opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)) as f:
            received = f.seek(0, os.SEEK_END)
            if offset == received:
                try:
                    f.write(data)
                    f.flush()
                except OSError:
                    f.truncate(offset)
                    raise
                received += len(data)
            else:
                # An acknowledgement can be lost. A replay must be byte identical.
                f.seek(offset)
                if offset > received or f.read(len(data)) != data:
                    raise DomainError("VKS_STATE_CONFLICT", "续传位置已变化，请重新检查", 409)
            if received < upload.size_bytes:
                return {"complete": False, "received_bytes": received}
            f.seek(0)
            raw = f.read()
        if sha(raw) != upload.sha256:
            path.unlink(missing_ok=True)
            raise DomainError("VKS_INVALID_INPUT", "文件校验失败，请重新选择文件", 422)
    receipt = service.put_upload(actor, pid, upload_id, raw)
    path.unlink(missing_ok=True)
    return {**receipt, "received_bytes": len(raw)}
