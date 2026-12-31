"""Model permissions for working drafts, independent of their authorized chapters."""

from .models import Artifact, Revision
from .reading import permits_project_model
from .service import DomainError


def draft_inputs(s, preview, *, forwarding=False):
    """Pin the artifacts actually used, including the scope inherited from earlier drafts."""
    # A local rebind copies the old wording verbatim. It did not send a
    # draft, but using that copy for later generation would send the old point.
    copied = forwarding and preview["generation"].get("local_rebind")
    if "model_draft_ids" in preview and not copied:
        return tuple(preview["model_draft_ids"])
    # Older previews did not distinguish rebuilding from forwarding a draft.
    # Reauthorize both possible inputs before forwarding or confirming them.
    form = preview["form"]
    ids = []
    if rid := form.get("point_revision_id"):
        point = s.get(Revision, rid)
        ids.append(point.artifact_id if point else None)
    if prior := form.get("base_preview_id"):
        ids.append(prior)
    return tuple(ids)


def draft_allowed(service, s, actor, pid, config, artifact):
    # A parent draft in the chain may have gained a restriction since the
    # latest draft was written, even if all of its chapters remain readable.
    # A destination-only recovery does not reauthorize old prose for a
    # new inference. Its active input list describes the scope review only.
    if artifact and artifact.metadata_json.get("interactive_generation", {}).get("citation_recovery"):
        return False
    allow_source = config["allow_source"] and service._can(s, actor, pid, "source:read")
    return permits_project_model(s, pid, artifact, allow_source=allow_source)


def require_drafts(service, s, actor, pid, config, ids):
    for aid in ids:
        if not aid or not draft_allowed(service, s, actor, pid, config, s.get(Artifact, aid)):
            raise DomainError("VKS_FORBIDDEN", "当前模型不可使用这份底稿，请从当前授权原文重新预览", 403)


def reading_hint(service, s, actor, pid, config, current, chapter):
    """Only a current model point based solely on this one original may
    identify a paragraph. Never forward historical or prototype-only text.
    """
    from .association_grounding import bound_passage
    from .explanation_batches import source_role

    rid = chapter["revision_id"]
    if (current["excluded"] or current["origin"] != "model" or current["validity_status"] != "valid"
            or [r["revision_id"] for r in current["sections"]] != [rid]):
        return None
    point = s.get(Revision, current["point_revision_id"])
    source = s.get(Revision, rid)
    if (not service._visible_revision(s, actor, pid, point) or not service._visible_revision(s, actor, pid, source)
            or point.metadata_json.get("citation_revision_ids") != [rid] or source_role(source) != "document"
            or point.content != current["summary"] or source.content != chapter["content"]):
        return None
    art = s.get(Artifact, point.artifact_id)
    if not art or not draft_allowed(service, s, actor, pid, config, art):
        return None
    origin = art.metadata_json.get("interactive_generation", {})
    if (not origin.get("lineage_digest") or origin.get("local_rebind")
            or origin.get("input_revision_ids") != [rid]):
        return None
    if candidate := bound_passage(chapter, point.content):
        return art.id, candidate
    return None
