"""Model disclosure inheritance for immutable document drafts."""

from sqlalchemy import select

from .models import Revision


def intersect(*values):
    """An explicit veto wins. Absence never creates explicit consent."""
    if any(value is not None and value is not True for value in values):
        return False
    return True if values and all(value is True for value in values) else None


def _legacy_default(snapshot, artifact, meta, original):
    """Recognize only the old single-source writer's reproducible default."""
    from .documents import canonical, digest

    if (set(meta) != {"source_kind", "encoding", "original_artifact_id", "requires_source_read",
                      "requires_trace_read", "allow_platform_llm"}
            or meta["allow_platform_llm"] is not False or meta["encoding"] != "utf-8"
            or "allow_platform_llm" in original.metadata_json
            or original.metadata_json.get("source_kind") == "platform_draft"
            or original.kind != "markdown" or original.sensitivity != artifact.sensitivity):
        return False
    inherited = {key: meta[key] for key in ("requires_source_read", "requires_trace_read", "allow_platform_llm")}
    inherited["sensitivity"] = artifact.sensitivity
    manifest = [{"path": artifact.relative_path, "sha256": artifact.sha256, "size_bytes": artifact.size_bytes}]
    return (snapshot.provider_revision == artifact.sha256 + "-" + digest(canonical(inherited))[:16]
            and snapshot.content_sha256 == digest(canonical(manifest)))


def inherit_draft(s, artifact, meta, active, original, parent):
    from .knowledge import SourceSnapshot
    from .reading import _policy_record

    snapshot = _policy_record(s, SourceSnapshot, artifact.snapshot_id, artifact.project_id)
    prefix = "document-draft-"
    if (not original or original.id in active or len(active) >= 64 or original.project_id != artifact.project_id
            or not snapshot or snapshot.project_id != artifact.project_id or snapshot.provider != "local"
            or snapshot.service_key != "drafts" or not snapshot.source_key.startswith(prefix)):
        return dict(meta, allow_platform_llm=False)
    if _legacy_default(snapshot, artifact, meta, original):
        # Different ancestry paths can revisit the same legacy draft. Only
        # the revision witness is path-independent, never the inherited veto.
        key = artifact.project_id, original.id, snapshot.source_key[len(prefix):]
        witnesses = s.info.setdefault("vks_draft_witnesses", {}) if (
            s.info.get("vks_read_only") or "vks_review_policy_rows" in s.info
        ) else {}
        if key not in witnesses:
            witnesses[key] = s.scalar(select(Revision.id).where(
                Revision.project_id == key[0], Revision.artifact_id == key[1], Revision.entity_id == key[2],
            ).limit(1))
        if witnesses[key]:
            meta.pop("allow_platform_llm")
    if parent.get("allow_external") is False:
        meta["allow_external"] = False
    if original.sensitivity == "confidential" or parent.get("allow_platform_llm") is False:
        meta["allow_platform_llm"] = False
    return meta
