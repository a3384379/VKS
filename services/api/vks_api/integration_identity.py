"""Resolve the identity behind an authorized project client activity."""

from sqlalchemy import select

from .integration_models import ClientBinding, ExternalClient
from .models import Credential, now, uid
from .oauth import OAuthGrant, OAuthIssuer, OAuthPrincipal


def active_identity(session, pid, identity):
    if identity.startswith("oauth:"):
        row = session.execute(
            select(OAuthGrant, OAuthPrincipal.client_id)
            .join(OAuthPrincipal, OAuthPrincipal.id == OAuthGrant.principal_id)
            .join(OAuthIssuer, OAuthIssuer.id == OAuthPrincipal.issuer_id)
            .where(
                OAuthGrant.project_id == pid, OAuthGrant.principal_id == identity[6:],
                OAuthGrant.active.is_(True), OAuthPrincipal.active.is_(True), OAuthIssuer.active.is_(True),
            )
            .with_for_update(of=OAuthGrant)
        ).first()
        if row:
            grant, label = row
            return label or "OAuth 客户端", grant.created_by, grant.created_at
    else:
        token = session.scalar(select(Credential).where(
            Credential.id == identity, Credential.project_id == pid, Credential.kind == "token",
            Credential.revoked.is_(False), Credential.expires_at > now(),
        ).with_for_update())
        if token:
            return token.name or "项目令牌", token.actor_id, token.created_at
    return None


def observe_binding(session, pid, identity):
    key = (pid, identity)
    if assigned := session.get(ClientBinding, key):
        return assigned
    source = active_identity(session, pid, identity)
    if source is None:
        return None
    # The underlying grant or token serializes discovery for the same identity.
    if assigned := session.get(ClientBinding, key):
        return assigned
    label, creator, stamp = source
    client = ExternalClient(id=uid(), project_id=pid, label=label[:100], created_by=creator)
    session.add(client)
    session.flush()
    assigned = ClientBinding(project_id=pid, identity_ref=identity, client_id=client.id, active_from=stamp)
    session.add(assigned)
    session.flush()
    return assigned
