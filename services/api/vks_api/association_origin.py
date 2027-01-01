"""Find the independently authorized source draft behind an exact local recovery."""

from .association_drafts import draft_allowed
from .association_recovery import _origin_citations, citation_groups
from .association_refresh import _matching_inputs
from .association_roles import blocked
from .models import Artifact, Revision
from .reading import permits_project_model
from .service import sha


def original_draft(engine, s, actor, pid, form, config, point, selected, allowed):
    """Only a prior authenticated model result can be used as the baseline.

    A recovery receipt attests to destinations, never to permission to send any
    text. Walk immutable copies backwards and authenticate the actual generator
    and every input independently. No inferred substitutions on name or rank.
    """
    service = engine.service
    seen, mapping = set(), {}
    current = point
    allow = config["allow_source"] and service._can(s, actor, pid, "source:read")
    while current.id not in seen and len(seen) < 16:
        seen.add(current.id)
        if (current.project_id != pid or current.entity_id != point.entity_id
                or not service._visible_revision(s, actor, pid, current)
                or current.name != point.name or current.content != point.content):
            break
        art = s.get(Artifact, current.artifact_id)
        if (not permits_project_model(s, pid, art, allow_source=allow)
                or sha(service.read_artifact(art)) != art.sha256
                or art.sha256 != s.get(Artifact, point.artifact_id).sha256):
            break
        generation = art.metadata_json.get("interactive_generation", {})
        ids = generation.get("input_revision_ids")
        direct = current.metadata_json.get("citation_revision_ids")
        if (generation.get("origin") != "model" or not generation.get("model_id")
                or not generation.get("request_key") or not generation.get("preview_id")
                or type(generation.get("confidence")) not in (float, int)
                or not .7 <= generation["confidence"] <= 1
                or not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids)
                or len(set(ids)) != len(ids) or not isinstance(direct, list) or not direct
                or not _origin_citations(engine, s, actor, pid, current, art, generation, direct)):
            break
        receipt = s.get(Artifact, generation["preview_id"])
        if not permits_project_model(s, pid, receipt, allow_source=allow):
            break
        prior = engine._read_reassociation_preview(s, actor, pid, receipt.id)
        source, result = prior["form"], prior["result"]
        if (receipt.metadata_json.get("original_artifact_id") != form.package_id
                or prior.get("generation") != {k: v for k, v in generation.items() if k != "preview_id"}
                or prior.get("request_key") != generation["request_key"]
                or any(source.get(k) != form.model_dump()[k] for k in ("analysis_set_id", "package_id", "target"))
                or source.get("binding_id") not in (None, form.binding_id) or source.get("base_preview_id")
                or result.get("title") != point.name or result.get("explanation") != point.content
                or not _matching_inputs(s, pid, ids, art, receipt)):
            break
        equivalents = engine._equivalent_inputs(s, actor, pid, form, receipt, set(ids), selected, allowed)
        if set(ids) - allowed.keys() - equivalents.keys():
            break
        mapping.update(equivalents)
        if not generation.get("local_rebind"):
            if (generation.get("citation_recovery") or current.metadata_json.get("citation_recovery")
                    or not all(draft_allowed(service, s, actor, pid, config, a) for a in (art, receipt))):
                break
            active = [mapping.get(i, i) for i in ids]
            if len(set(active)) != len(ids):
                break
            return art.id, mapping, active
        if (not generation.get("citation_recovery") or not source.get("point_revision_id")
                or source.get("binding_id") != form.binding_id
                or not result.get("recovery") or not generation.get("citation_groups")
                or citation_groups(current, direct) != generation["citation_groups"]
                or result.get("citation_groups") != generation["citation_groups"]):
            break
        current = s.get(Revision, source["point_revision_id"])
        if not current or not _matching_inputs(s, pid, [current.id], receipt):
            break
    blocked("draft_restricted")
