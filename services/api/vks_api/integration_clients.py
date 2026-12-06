"""Project administration and request history for external VKS clients."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import Depends, Header, Query, Request
from pydantic import Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from .identity import create_token as issue_token
from .integration_catalog import PREFIX
from .integration_models import AccessHour, AccessRequest, ClientBinding, ExternalClient, OperationLink, SyncSession
from .integration_requests import iso_before
from .integration_sync import SyncInput, bounded_page, change_view, cursor_scope, next_cursor, sync_view, visible_link
from .models import Credential, now, uid
from .oauth import OAuthGrant
from .reading import ReadingService
from .schemas import TokenInput
from .service import DomainError


class ClientCreate(SyncInput):
    label: str = Field(min_length=1, max_length=100)
    credential_id: UUID | None = None
    oauth_grant_id: UUID | None = None
    issue_token: TokenInput | None = None

    @model_validator(mode="after")
    def identity(self):
        if sum(value is not None for value in (self.credential_id, self.oauth_grant_id, self.issue_token)) != 1:
            raise ValueError("请选择一项接入身份")
        return self


class ClientUpdate(SyncInput):
    label: str | None = Field(default=None, min_length=1, max_length=100)
    disable: bool = False
    rotate_token: TokenInput | None = None

    @model_validator(mode="after")
    def valid_action(self):
        if self.disable and self.rotate_token:
            raise ValueError("轮换和停用须分别执行")
        return self


def not_found():
    return DomainError("VKS_NOT_FOUND", "未找到接入记录", 404)


def use_identity(session, pid, payload):
    if payload.credential_id:
        credential = session.get(Credential, str(payload.credential_id), with_for_update=True)
        if not credential or (credential.project_id, credential.kind, credential.revoked) != (pid, "token", False):
            raise not_found()
        if credential.expires_at <= now():
            raise DomainError("VKS_STATE_CONFLICT", "项目令牌已过期", 409)
        return credential.id
    grant = session.get(OAuthGrant, str(payload.oauth_grant_id), with_for_update=True)
    if not grant or grant.project_id != pid or not grant.active:
        raise not_found()
    return "oauth:" + grant.principal_id


def disable_identity(session, assigned):
    if assigned.identity_ref.startswith("oauth:"):
        grant = session.scalar(select(OAuthGrant).where(
            OAuthGrant.principal_id == assigned.identity_ref[6:], OAuthGrant.project_id == assigned.project_id,
        ))
        if grant:
            grant.active = False
            grant.row_version += 1
    else:
        credential = session.get(Credential, assigned.identity_ref)
        if credential and credential.project_id == assigned.project_id:
            credential.revoked = True
    assigned.inactive = True
    assigned.inactive_at = now()


def managed_client(service, session, actor, pid, cid):
    service.require(session, actor, pid, "project:manage")
    client = session.scalar(select(ExternalClient).where(
        ExternalClient.project_id == pid, ExternalClient.id == str(cid),
    ).with_for_update())
    if not client:
        raise not_found()
    return client


def client_view(row, last_seen=None, kind=None):
    return {
        "id": row.id, "label": row.label, "created_at": row.created_at, "row_version": row.row_version,
        "disabled": row.disabled, "last_seen": last_seen, "identity_kind": kind,
    }


def request_view(row, client_label=None):
    return {
        "id": row.id, "created_at": row.created_at, "client_id": row.client_id, "sync_id": row.sync_id,
        "client_label": client_label,
        "origin": row.origin, "operation": row.operation, "parent_id": row.parent_id, "state": row.state,
        "duration_ms": row.duration_ms, "http_status": row.http_status, "error_code": row.error_code,
    }


def install_client_routes(app, service, actor, envelope, collector):
    actor_dependency = Depends(actor)
    reading = ReadingService(service)
    clients = PREFIX + "/clients"
    requests = PREFIX + "/requests"

    @app.get(PREFIX + "/overview")
    def overview(pid: str, request: Request, a=actor_dependency):
        with reading.db() as session:
            service.require(session, a, pid, "audit:read")
            checked_at = datetime.now(UTC)
            current_hour = checked_at.replace(minute=0, second=0, microsecond=0)
            start = current_hour - timedelta(hours=23)
            end = current_hour + timedelta(minutes=59, seconds=59)
            since = start.isoformat(timespec="microseconds").replace("+00:00", "Z")
            until = end.isoformat().replace("+00:00", "Z")
            bins = list(session.execute(
                select(AccessHour.hour, AccessHour.state, func.sum(AccessHour.attempts))
                .where(AccessHour.project_id == pid, AccessHour.hour.between(since[:13], until[:13]))
                .group_by(AccessHour.hour, AccessHour.state)
                .order_by(AccessHour.hour, AccessHour.state)
            ))
            clients_active = session.scalar(select(func.count()).select_from(ExternalClient).where(
                ExternalClient.project_id == pid, ExternalClient.disabled.is_(False),
            ))
            recent = session.scalars(select(SyncSession).where(SyncSession.project_id == pid)
                                     .order_by(SyncSession.created_at.desc(), SyncSession.id.desc()).limit(5))
            from .models import Job
            from .project_jobs import ACTIVE, visible_tasks

            tasks = session.scalar(visible_tasks(service, session, a, pid, project=True).where(Job.state.in_(ACTIVE))
                                  .with_only_columns(func.count()))
            activity = session.execute(
                select(ExternalClient.id, ExternalClient.label, func.max(AccessRequest.created_at))
                .join(AccessRequest, (AccessRequest.project_id == ExternalClient.project_id) &
                      (AccessRequest.client_id == ExternalClient.id))
                .where(ExternalClient.project_id == pid, ExternalClient.disabled.is_(False),
                       AccessRequest.parent_id.is_(None),
                       AccessRequest.created_at >= iso_before(timedelta(hours=24)))
                .group_by(ExternalClient.id, ExternalClient.label)
                .order_by(func.max(AccessRequest.created_at).desc(), ExternalClient.id).limit(5)
            )
            return envelope(request, {
                "clients": clients_active, "active_tasks": tasks, "checked_at": checked_at.isoformat().replace("+00:00", "Z"),
                "request_window": {"since": since, "until": until},
                "recent_clients": [{"id": cid, "label": label, "last_seen": seen} for cid, label, seen in activity],
                "bins": [{"hour": hour + ":00:00Z", "state": state, "count": count} for hour, state, count in bins],
                "syncs": [sync_view(service, session, a, row) for row in recent],
                "oldest_expired_request": session.scalar(select(AccessRequest.created_at).where(
                    AccessRequest.project_id == pid,
                    AccessRequest.created_at < iso_before(timedelta(days=collector.request_days)),
                ).order_by(AccessRequest.created_at, AccessRequest.id).limit(1)),
                "process_dropped": collector.dropped(pid), "collection_enabled": collector.enabled,
            })

    @app.get(clients)
    def list_clients(pid: str, request: Request, cursor: str = Query("", max_length=110),
                     limit: int = Query(30, ge=1, le=100), a=actor_dependency):
        with reading.db() as session:
            service.require(session, a, pid, "audit:read")
            scope = cursor_scope(pid, a.id, "clients")
            rows = list(session.scalars(bounded_page(
                select(ExternalClient).where(ExternalClient.project_id == pid), ExternalClient, cursor, limit, scope,
            )))
            activity = dict(session.execute(
                select(AccessRequest.client_id, func.max(AccessRequest.created_at))
                .where(AccessRequest.project_id == pid, AccessRequest.client_id.in_([r.id for r in rows[:limit]]),
                       AccessRequest.parent_id.is_(None)).group_by(AccessRequest.client_id)
            ).all())
            identities = {
                assigned.client_id: "oauth" if assigned.identity_ref.startswith("oauth:") else "token"
                for assigned in session.scalars(select(ClientBinding).where(
                    ClientBinding.project_id == pid, ClientBinding.client_id.in_([r.id for r in rows[:limit]]),
                    ClientBinding.inactive.is_(False),
                ))
            }
            return envelope(request, [client_view(row, activity.get(row.id), identities.get(row.id)) for row in rows[:limit]],
                            next_cursor=next_cursor(rows, limit, scope), can_manage=service._can(session, a, pid, "project:manage"))

    @app.post(clients, status_code=201)
    def create_client(pid: str, payload: ClientCreate, request: Request, a=actor_dependency):
        with service.db() as session:
            service.require(session, a, pid, "project:manage")
            token = issue_token(service, a, pid, payload.issue_token.model_dump(), session=session) if payload.issue_token else None
            identity = token["id"] if token else use_identity(session, pid, payload)
            if session.get(ClientBinding, (pid, identity)):
                raise DomainError("VKS_STATE_CONFLICT", "此项目身份已经登记", 409)
            row = ExternalClient(id=uid(), project_id=pid, label=payload.label, created_by=a.id)
            session.add(row)
            session.flush()
            session.add(ClientBinding(project_id=pid, identity_ref=identity, client_id=row.id))
            service.audit(session, a, pid, "integration.client.create", row.id)
            return envelope(request, {**client_view(row), **({"token": token["token"]} if token else {})})

    @app.patch(clients + "/{cid}")
    def update_client(pid: str, cid: UUID, payload: ClientUpdate, request: Request,
                      if_match: str = Header(...), a=actor_dependency):
        with service.db() as session:
            row = managed_client(service, session, a, pid, cid)
            service._version(row.row_version, if_match)
            bindings = list(session.scalars(select(ClientBinding).where(
                ClientBinding.project_id == pid, ClientBinding.client_id == row.id, ClientBinding.inactive.is_(False),
            )))
            token = None
            if payload.rotate_token:
                if row.disabled or any(item.identity_ref.startswith("oauth:") for item in bindings):
                    raise DomainError("VKS_STATE_CONFLICT", "仅活跃的项目令牌接入可以轮换", 409)
                token = issue_token(service, a, pid, payload.rotate_token.model_dump(), session=session)
                session.add(ClientBinding(project_id=pid, identity_ref=token["id"], client_id=row.id))
            if payload.rotate_token or payload.disable:
                for item in bindings:
                    disable_identity(session, item)
            if payload.disable:
                row.disabled = True
            if payload.label:
                row.label = payload.label
            row.row_version += 1
            service.audit(session, a, pid, "integration.client.update", row.id)
            return envelope(request, {**client_view(row), **({"token": token["token"]} if token else {})})

    @app.get(requests)
    def list_requests(
        pid: str, request: Request, client: UUID | None = None, tool: str = Query("", max_length=180),
        state: Literal["succeeded", "failed", "accepted"] | None = None,
        sync_id: UUID | None = None, request_id: UUID | None = None,
        search: str = Query("", max_length=180),
        since: str = Query("", max_length=40), until: str = Query("", max_length=40),
        cursor: str = Query("", max_length=110), limit: int = Query(30, ge=1, le=100), a=actor_dependency,
    ):
        with reading.db() as session:
            service.require(session, a, pid, "audit:read")
            query = select(AccessRequest).where(AccessRequest.project_id == pid, AccessRequest.parent_id.is_(None))
            if client:
                query = query.where(AccessRequest.client_id == str(client))
            if sync_id:
                # Older full gateway rows may still have the session only on their
                # verified REST children. Use the same parent ID in either case.
                child = aliased(AccessRequest)
                direct = select(child.id).where(child.project_id == pid, child.sync_id == str(sync_id), child.parent_id.is_(None))
                parent = aliased(AccessRequest)
                unlinked_parent = select(parent.id).where(
                    parent.id == child.parent_id, parent.project_id == child.project_id,
                    parent.parent_id.is_(None), parent.sync_id.is_(None), parent.origin == "gateway",
                ).correlate(child).exists()
                legacy = select(child.parent_id).where(
                    child.project_id == pid, child.sync_id == str(sync_id), child.origin == "gateway_child",
                    unlinked_parent,
                )
                # Both branches already fence the project and parent-only scope.
                # Fetch their IDs directly instead of scanning all project parents.
                query = select(AccessRequest).where(AccessRequest.id.in_(direct.union(legacy)))
            if request_id:
                parent = select(AccessRequest.parent_id).where(
                    AccessRequest.project_id == pid, AccessRequest.id == str(request_id),
                ).scalar_subquery()
                query = query.where((AccessRequest.id == str(request_id)) | (AccessRequest.id == parent))
            if tool:
                query = query.where(AccessRequest.operation == tool)
            search = search.strip()
            if search:
                query = query.where(AccessRequest.operation.icontains(search, autoescape=True) |
                                    AccessRequest.id.contains(search, autoescape=True))
            if state:
                query = query.where(AccessRequest.state == state)
            if since:
                query = query.where(AccessRequest.created_at >= since)
            if until:
                query = query.where(AccessRequest.created_at <= until)
            scope = cursor_scope(pid, a.id, "requests", client, tool, state, since, until,
                                 *((sync_id, request_id) if sync_id or request_id or search else ()),
                                 *((search,) if search else ()))
            rows = list(session.scalars(bounded_page(query, AccessRequest, cursor, limit, scope)))
            known = {row.client_id for row in rows[:limit] if row.client_id}
            labels = dict(session.execute(select(ExternalClient.id, ExternalClient.label).where(
                ExternalClient.project_id == pid, ExternalClient.id.in_(known),
            )).all())
            return envelope(request, [
                {**request_view(row, labels.get(row.client_id)), "sync_id": row.sync_id or (str(sync_id) if sync_id else None)}
                for row in rows[:limit]
            ], next_cursor=next_cursor(rows, limit, scope),
                            collection_enabled=collector.enabled, process_dropped=collector.dropped(pid))

    @app.get(requests + "/{rid}")
    def request_detail(pid: str, rid: UUID, request: Request, a=actor_dependency):
        with reading.db() as session:
            service.require(session, a, pid, "audit:read")
            row = session.get(AccessRequest, str(rid))
            if not row or row.project_id != pid:
                raise not_found()
            children = list(session.scalars(select(AccessRequest).where(
                AccessRequest.project_id == pid, AccessRequest.parent_id == row.id,
            ).order_by(AccessRequest.created_at, AccessRequest.id).limit(32)))
            links = session.scalars(select(OperationLink).where(
                OperationLink.project_id == pid, (OperationLink.request_id == row.id) | (OperationLink.call_id == row.id),
            ).limit(30))
            visible = [change_view(session, item) for item in links if visible_link(service, session, a, item)]
            sync_id = row.sync_id or next((child.sync_id for child in children if child.sync_id), None)
            client_row = session.get(ExternalClient, row.client_id) if row.client_id else None
            label = client_row.label if client_row and client_row.project_id == pid else None
            return envelope(request, {**request_view(row, label), "sync_id": sync_id, "children": [request_view(child, label) for child in children],
                                      "changes": visible})
