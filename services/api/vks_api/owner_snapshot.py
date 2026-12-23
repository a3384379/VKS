"""One SQLite read snapshot for an explicitly opted-in Studio GET.

SQLite keeps the implicit read transaction open until the last active statement
finishes. Keep the authenticated SELECT positioned before its end marker while
the first read consumes the snapshot. Never share a Session between requests,
or use this for writes, token authentication, or a later revalidation.
"""
from contextlib import ExitStack
from threading import BoundedSemaphore

from sqlalchemy import literal, select, true

from .models import Credential, Member, Project


def graph_snapshot(handler):
    handler.vks_snapshot_read = "graph"
    return handler


def snapshot_read(handler):
    handler.vks_snapshot_read = "read"
    return handler


class OwnerSnapshot:
    def __init__(self, service, pid, aid=None, graph=False):
        self.service = service
        self.pid = pid
        self.aid = aid
        self.graph = graph
        self.stack = ExitStack()
        self.session = None

    def authenticate(self, secret):
        from .identity import UserIdentity, _authenticate_credential, _digest

        # Limit leases across the FastAPI dependency/handler handoff. Leave
        # pool capacity for writers and ordinary nested reads.
        service = self.service
        slots = service.__dict__.setdefault("_snapshot_slots", BoundedSemaphore(4))
        if not slots.acquire(blocking=False):
            return None
        with ExitStack() as stack:
            stack.callback(slots.release)
            s = stack.enter_context(service.Session())
            # sqlite3 steps once ahead of fetchone. A second row keeps the
            # read cursor active even for a unique credential. No secrets
            # are copied into the request context.
            marker = select(literal(0)).union_all(select(literal(1))).subquery()
            query = (select(UserIdentity, Credential, Project, Member)
                     .join(Credential, Credential.actor_id == UserIdentity.id)
                     .outerjoin(Project, Project.id == self.pid)
                     .outerjoin(Member, (Member.project_id == Project.id) & (Member.user_id == UserIdentity.id))
                     .join(marker, true())
                     .where(UserIdentity.id == service.owner_id, Credential.token_hash == _digest(secret))
                     .execution_options(yield_per=1))
            from .reading import join_analysis
            from .read_projections import generation_query, remember_generation

            query = join_analysis(query, self.aid)
            if self.graph:
                from .graph_read_facts import graph_scope
                query = graph_scope(self.pid, query)
            elif self.aid:
                tokens = generation_query(self.pid).subquery()
                query = query.add_columns(tokens).join(tokens, true())
            result = s.execute(query)
            stack.callback(result.close)
            row = result.fetchone()
            if row is None:
                return None
            actor = _authenticate_credential(service, s, secret, "session", loaded=row)
            if row.Project is not None:
                s.info["vks_grant_rows"] = {(s.get_transaction(), actor.id, self.pid): (
                    row.Project, row.Member, row.UserIdentity
                )}
            if self.aid and row.Analysis is not None:
                s.info["vks_analysis_releases"] = {self.aid: row.Release}
                s.info["vks_scope_analysis"] = row.Analysis
            if self.graph:
                s.info["vks_graph_scope"] = {(self.pid, self.aid): row[-8:]}
            elif self.aid:
                remember_generation(s, self.pid, row[-4:])
            self.session = s
            self.stack = stack.pop_all()
            return actor

    def close(self):
        self.session = None
        self.stack.close()


def begin(request, service, context):
    if (not context or request.method != "GET" or not service.engine.url.database
            or service.engine.url.database == ":memory:" or service.engine.dialect.name != "sqlite"
            or not getattr(request.scope.get("endpoint"), "vks_snapshot_read", False)):
        return None
    secret = request.cookies.get("vks_session")
    if not secret:
        return None
    pid = request.path_params.get("pid")
    aid = request.query_params.get("analysis_set_id") if pid else None
    graph = request.scope["endpoint"].vks_snapshot_read == "graph"
    snapshot = OwnerSnapshot(service, str(pid) if pid else None, aid, graph)
    actor = snapshot.authenticate(secret)
    if actor:
        context.read_snapshot = snapshot
    return actor


def take(service):
    from .integration_requests import REQUEST

    context = REQUEST.get()
    snapshot = context.read_snapshot if context else None
    if snapshot and snapshot.service is service:
        context.read_snapshot = None
        return snapshot
