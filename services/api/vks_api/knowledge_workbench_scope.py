"""Resolve workbench scopes with the same draft and release rules as references."""

from sqlalchemy import select

from .document_references import DocumentReferenceService
from .knowledge_workbench_contracts import Scope
from .models import Analysis, Release
from .service import canonical, sha

SCOPE_VERSION = "knowledge-scope-v1"


def build_scope(service, s, analysis, release, *, generation=None):
    if release is not None:
        # Verify the immutable manifest even when the caller needs only metadata.
        from .reading import ReadingService

        ReadingService(service).index(s, release)
        facts = {
            "project_id": release.project_id,
            "release_id": release.id,
            "manifest_sha256": release.manifest_sha256,
        }
    else:
        # Analysis.selection_version is the CAS version for the selected inputs.
        facts = {
            "project_id": analysis.project_id,
            "analysis_set_id": analysis.id,
            "selection_version": analysis.selection_version,
        }
    fingerprint = sha(canonical({"version": SCOPE_VERSION, **facts}))
    return Scope(
        **facts,
        scope_fingerprint=fingerprint,
        generation=generation,
    ).model_dump(mode="json", exclude_none=True)


def resolve_scope(service, s, actor, pid, form):
    """Resolve an explicit scope after applying current permissions."""
    rid = form.get("release_id")
    versioned = rid and not form.get("analysis_set_id") and s.scalar(select(Release.id).where(
        Release.id == rid, Release.project_id == pid, Release.storage_format == "state_root",
    ))
    if versioned:
        from .versioning.export import release_projection

        release, _, _ = release_projection(
            service, s, actor, pid, s.get(Release, rid), include_graphs=False, saved_views=True,
        )
        analysis = s.get(Analysis, release.analysis_set_id)
    else:
        analysis, release = DocumentReferenceService(service)._scope(s, actor, pid, form)
    return analysis, release, build_scope(service, s, analysis, release)
