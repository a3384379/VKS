"""Wire the local ChatGPT connection into explicitly selected Studio requests."""

import os
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from . import connector_source  # Register the shared connector source in editable checkouts.
from .service import DomainError
from vks_connect.chatgpt_plan import PlanError, PlanSession
from vks_connect.config import is_loopback

CURRENT_PLAN = ContextVar("vks_chatgpt_plan", default=None)
PLAN_PROVIDER = "chatgpt-plan"
KEY_PROVIDER = "api-key"


@lru_cache(maxsize=2)
def runtime(root):
    return PlanSession(Path(root) if root else None)


def local_session(service, request, actor, *, allow_read=False):
    origin = request.headers.get("origin")
    local_origin = (service.studio_base_url or "").rstrip("/")
    read = allow_read and request.method == "GET"
    return (
        os.getenv("VKS_CHATGPT_LOCAL") == "1"
        and sys.platform in {"darwin", "win32"} and service.personal_mode
        and actor.human and bool(actor.csrf_token) and bool(request.cookies.get("vks_session"))
        and request.client and is_loopback(request.client.host)
        and is_loopback(request.url.hostname or "") and is_loopback(urlsplit(local_origin).hostname or "")
        and (origin == local_origin or (read and origin is None))
    )


def _key(namespace, actor, project):
    from .service import sha

    return "studio:" + sha(f"{namespace}\n{actor.id}\n{project}")


def selection_key(service, actor, project):
    return _key("instance:" + service.connector_instance_id, actor, project)


def _legacy_directory(service, actor, assigned):
    """An old path alone never proves that a different installation owns the binding."""
    from .service import sha

    if assigned == _key(service.data_dir, actor, ""):
        return service.data_dir
    previous = os.getenv("VKS_CHATGPT_PREVIOUS_DATA_DIR")
    if not previous and sys.platform != "darwin":
        return None
    old = Path(previous) if previous else Path.home() / "Library/Application Support/VKS/daily-studio/data"
    if not old.is_absolute() or assigned != _key(old, actor, ""):
        return None
    marker = old / "connector-instance-id"
    try:
        if not marker.is_symlink() and marker.is_file() and marker.stat().st_size <= 128:
            value = marker.read_text(encoding="ascii").strip()
            if value and sha(value) == service.connector_instance_id:
                return old
    except (OSError, UnicodeError):
        pass
    return None


def _upgrade_studio_owner(session, service, actor):
    """Upgrade only an exact match. Keep all project preferences and the shared account intact."""
    from .models import Project

    assigned = session.setting("studio-owner").get("owner")
    owner = selection_key(service, actor, "")
    if not assigned or assigned == owner:
        return assigned
    old = _legacy_directory(service, actor, assigned)
    if old is None:
        return assigned
    with service.db() as db:
        keys = [(_key(old, actor, pid), selection_key(service, actor, pid))
                for pid in db.scalars(select(Project.id))]
    with session.database(write=True) as db:
        current = session.read(db, "studio-owner", {})
        if current.get("owner") != assigned:
            return current.get("owner")
        for previous, key in keys:
            value = session.read(db, previous)
            if value is not None and session.read(db, key) is None:
                session.write(db, key, value)
        session.write(db, "studio-owner", {**current, "owner": owner})
    return owner


def domain_error(error):
    # Upstream OAuth errors must not invalidate the independent VKS session.
    return DomainError(error.code, str(error), 409 if error.status == 401 else error.status)


def ready(selection, status):
    return bool(selection.get("model") and status["connected"] and selection.get("profile_id") == status["profile_id"])


def _binding_keys(session, service, actor, project):
    assigned = session.setting("studio-owner").get("owner")
    if assigned == selection_key(service, actor, ""):
        return assigned, selection_key(service, actor, project)
    # A request may arrive before the settings page upgrades this installation.
    # Read through the proven old key without writing on a read-only route.
    if assigned:
        old = _legacy_directory(service, actor, assigned)
        if old is not None:
            return assigned, _key(old, actor, project)
    return None, None


def _local_setting(service, request, actor, project, *, allow_read=False):
    if not local_session(service, request, actor, allow_read=allow_read):
        return None, None, None, {}
    session = runtime(os.getenv("VKS_CONNECT_CONFIG_DIR"))
    owner, key = _binding_keys(session, service, actor, project)
    return session, owner, key, session.setting(key) if key else {}


def studio_plan_readiness(service, request, actor, project):
    session, _, _, selection = _local_setting(service, request, actor, project)
    if selection.get("provider") != PLAN_PROVIDER:
        return False, False
    with service.db() as db:
        service.require(db, actor, project, "knowledge:read")
    return True, ready(selection, session.status())


def require_api_key_batch(service, request, actor, project, label):
    _, _, _, selection = _local_setting(service, request, actor, project)
    if selection.get("provider") == PLAN_PROVIDER:
        raise DomainError("VKS_CHATGPT_BATCH_REQUIRES_API_KEY", f"{label}使用 API Key，请先在 AI 设置切换", 409)


@contextmanager
def studio_plan(service, request, actor, project, *, allow_read=False):
    legacy_request = request.headers.get("x-vks-model-access") == PLAN_PROVIDER
    if allow_read and request.method == "GET" and request.headers.get("sec-fetch-site") == "cross-site":
        raise DomainError("VKS_FORBIDDEN", "跨站点读取模型状态被拒绝", 403)
    session, owner, key, selection = _local_setting(service, request, actor, project, allow_read=allow_read)
    if session is None:
        if legacy_request:
            raise DomainError("VKS_FORBIDDEN", "ChatGPT 订阅仅供本机 Studio 用户使用", 403)
        yield
        return
    provider = selection.get("provider")
    if not legacy_request and provider != PLAN_PROVIDER:
        yield
        return
    with service.db() as db:
        service.require(db, actor, project, "knowledge:read")
    if (
        provider == KEY_PROVIDER
        or not owner
        or not ready(selection, session.status())
    ):
        raise DomainError("VKS_CHATGPT_RECONNECT", "请在 AI 设置选择并启用当前 ChatGPT 连接", 409)
    reset = CURRENT_PLAN.set((actor.id, project, selection, key, owner))
    try:
        yield
    finally:
        CURRENT_PLAN.reset(reset)


def current_selection(actor, project):
    context = CURRENT_PLAN.get()
    if not context or context[:2] != (actor.id, project):
        return None
    selection, key, owner = context[2:]
    session = runtime(os.getenv("VKS_CONNECT_CONFIG_DIR"))
    if (
        session.setting("studio-owner").get("owner") != owner
        or session.setting(key) != selection or not ready(selection, session.status())
    ):
        raise DomainError("VKS_CHATGPT_RECONNECT", "ChatGPT 连接或项目设置已变化，请重新发起", 409)
    return selection


@lru_cache(maxsize=4)
def saved_vector_index(objects, object_key, release):
    from .readonly_export import decode_envelope, section_inputs, LibraryVectors, PROFILE, MODEL, DIMENSIONS
    from vks_connect.library import MAX_FILE_BYTES

    raw = objects.read(object_key, limit=MAX_FILE_BYTES)
    _, payload = decode_envelope(raw)
    index = payload.get("local_rag", {})
    if payload["snapshot"]["id"] != release or (
        index.get("profile"), index.get("model"), index.get("dimensions")
    ) != (PROFILE, MODEL, DIMENSIONS):
        return None
    return LibraryVectors.read(index, section_inputs(payload))


def rerank_saved_chapters(service, actor, project, release, query, chapters, lexical):
    """Query an existing authorized snapshot index or preserve the keyword results."""
    import re

    from .readonly_export import ROOT, local_export_objects
    from vks_connect.local_embeddings import LocalModelError, encoder

    if not release or not query.strip():
        return lexical
    allowed = {chapter["revision_id"]: chapter for chapter in chapters}
    with service.db() as db:
        exports = local_export_objects(db, project, actor.id, release, exact=True)
    for _, object_key in exports:
        if not isinstance(object_key, str) or not re.fullmatch("[a-f0-9]{64}", object_key):
            continue
        try:
            index = saved_vector_index(service.objects, object_key, release)
            if index is None:
                continue
            model = Path(os.getenv("VKS_LOCAL_EMBEDDING_MODEL_DIR") or ROOT / "output/vks-connect/local-model")
            semantic = index.rank(encoder(model.resolve()).query(query), 16, eligible=allowed)
        except (OSError, ValueError, KeyError, TypeError, LocalModelError):
            continue
        if not semantic:
            continue
        score = {}
        selected = {row["revision_id"]: row for row in lexical}
        for hits in ([row["revision_id"] for row in lexical], semantic):
            for rank, identity in enumerate(hits, 1):
                score[identity] = score.get(identity, 0.0) + 1.0 / (60 + rank)
        ranked = sorted(score, key=lambda identity: (-score[identity], identity))[:12]
        return [dict(selected.get(identity) or allowed[identity]) for identity in ranked]
    return lexical


def install_chatgpt_plan(app, service, actor, envelope):
    @app.post("/api/v3/projects/{pid}/chatgpt-plan")
    def manage(pid: str, form: PlanInput, request: Request, user=Depends(actor)):
        if not local_session(service, request, user):
            return envelope(request, {"available": False})
        with service.db() as s:
            service.require(s, user, pid, "project:manage")
        can_connect = request.headers.get("x-vks-studio-proxy") != "sites"
        if form.action == "connect" and not can_connect:
            raise DomainError("VKS_CHATGPT_LOCAL_LOGIN", "请在运行 Studio 的 Mac 上使用 ChatGPT 登录并完成授权", 409)
        session = runtime(os.getenv("VKS_CONNECT_CONFIG_DIR"))
        key = selection_key(service, user, pid)
        owner = selection_key(service, user, "")
        try:
            assigned_owner = _upgrade_studio_owner(session, service, user)
            # The person who connects the local Studio owns its subscriptions
            # across projects. Other Studio users cannot select that account.
            if form.action == "connect":
                if not session.claim_studio(owner):
                    raise DomainError("VKS_FORBIDDEN", "无法核对本机授权归属，请检查原 Studio 实例和登录账号", 403)
                assigned_owner = owner
                session.begin()
            owns = assigned_owner == owner
            conflict = bool(assigned_owner and not owns)
            if form.action in {"models", "save", "enable", "resume", "disconnect"} and not owns:
                raise DomainError("VKS_FORBIDDEN", "请先连接本机 ChatGPT", 403)
            if form.action == "disconnect":
                session.disconnect()
            if form.action == "disable":
                session.merge_setting(key, {"provider": KEY_PROVIDER})
            status = session.status() if owns else {
                "connected": False, "account": "", "profile_id": "", "pending": False, "message": "",
            }
            if form.action == "resume":
                saved = session.setting(key)
                if not ready(saved, status) or saved["model"] not in {
                    model["id"] for model in session.models(status["profile_id"])
                }:
                    raise DomainError("VKS_CHATGPT_RECONNECT", "请重新选择模型并确认内容使用许可", 409)
                session.merge_setting(key, {"provider": PLAN_PROVIDER})
            models = (
                session.models(status["profile_id"])
                if form.action in {"models", "save", "enable"} and status["connected"] else []
            )
            if form.action in {"save", "enable"}:
                if not form.allow_external or form.model not in {m["id"] for m in models}:
                    raise DomainError("VKS_INVALID_INPUT", "请选择可用模型并允许发送本项目相关片段", 422)
                config = {"profile_id": status["profile_id"], "model": form.model}
                if form.action == "save":
                    session.merge_setting(key, config, defaults={"provider": KEY_PROVIDER})
                else:
                    session.setting(key, {**config, "provider": PLAN_PROVIDER})
        except PlanError as exc:
            raise domain_error(exc) from exc
        selection = session.setting(key)
        selected = selection.get("provider") == PLAN_PROVIDER
        can_resume = owns and ready(selection, status)
        return envelope(request, {
            "available": True, "can_connect": can_connect and not conflict, "connected": status["connected"], "account": status["account"],
            "pending": status["pending"], "message": (
                "本机已有授权，无法确认属于当前实例和用户。请核对原 Studio 数据目录和登录账号。"
                if conflict and can_connect else status["message"]
            ),
            "selected": selected, "enabled": selected and can_resume, "can_resume": can_resume,
            "model": selection.get("model", "") if owns else "", "models": models,
        })


class PlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["status", "connect", "models", "save", "enable", "resume", "disable", "disconnect"]
    model: str = Field(default="", max_length=160)
    allow_external: bool = False
