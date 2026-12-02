"""Resolve or read embeds against an explicitly selected scope."""

from typing import Annotated

from fastapi import Depends, Request

from .document_embed_contracts import EmbedProjection, EmbedRead
from .document_embeds import preview_embeds
from .prototype_contracts import PrototypeEnvelope
from .service import Actor


def install_document_embed_routes(app, service, actor, envelope):
    actor_dependency = Depends(actor)

    @app.post(
        "/api/v3/projects/{pid}/interactive/embeds/resolve",
        response_model=PrototypeEnvelope[EmbedProjection],
        response_model_exclude_unset=True,
    )
    def resolve(pid: str, form: EmbedRead, request: Request, a: Annotated[Actor, actor_dependency]):
        return envelope(request, preview_embeds(service, a, pid, form.model_dump(mode="json", exclude_none=True)))
