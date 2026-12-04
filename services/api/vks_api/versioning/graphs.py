"""Adopt exact legacy business graph files into versioned storage."""

import re
from itertools import chain
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select

from ..business_graph_generation import (
    LegacyGeneratedGraphArchive, LegacyGraphArchive, load_active_graph_revisions, load_generated_graph,
)
from ..business_graphs import (
    MAX_GRAPH_ARCHIVE_BYTES, BusinessGraphService, add_impact_sidecar, load_impact_sidecar, load_saved_graph,
)
from ..materials import MaterialTrash
from ..models import Release
from ..portable_embed_scope import normal_release
from ..reading import ReadingService, chunks
from ..service import DomainError, canonical, sha
from .models import GraphSelection

GRAPH_KEY = re.compile(r"[a-z][a-z0-9_-]{0,95}")


def legacy_graph_keys(directory, release):
    legacy = load_saved_graph(directory, release.project_id, release)
    index = load_active_graph_revisions(directory, release.id)
    keys = {legacy.graph_key} if legacy else set()
    if index and (str(index.project_id), str(index.release_id), index.manifest_sha256) == (
        release.project_id, release.id, release.manifest_sha256,
    ):
        keys.update(index.revisions)
    for group in ("generated", "releases"):
        keys.update(
            path.stem for path in (directory / group / release.id).glob("*.json")
            if GRAPH_KEY.fullmatch(path.stem)
        )
    return keys


def archive_legacy_graphs(service, session, release, *, keys=None, directory=None):
    """Archive graphs anchored to one verified legacy release without changing its manifest."""
    if release.storage_format != "legacy_manifest":
        return {}
    directory = BusinessGraphService(service).directory if directory is None else Path(directory)
    pid = release.project_id
    stored = {
        row.graph_key: row for row in session.scalars(
            select(GraphSelection).where(GraphSelection.project_id == pid, GraphSelection.release_id == release.id)
        ) if keys is None or row.graph_key in keys
    }
    candidates = legacy_graph_keys(directory, release) - stored.keys()
    if keys is not None:
        candidates &= keys
    if not candidates:
        return stored
    ReadingService(service).index(session, release)
    for graph_key in sorted(candidates):
        generated = load_generated_graph(directory, pid, release, graph_key)
        saved = load_saved_graph(directory, pid, release, graph_key)
        graph = generated.graph if generated else saved
        if graph is None:
            continue
        if not generated or generated.origin == "generated":
            impacts = load_impact_sidecar(directory, pid, release, graph_key)
            graph = add_impact_sidecar(graph, impacts)
        if generated and generated.origin == "generated":
            record = LegacyGeneratedGraphArchive.model_validate({
                **generated.model_dump(),
                "graph": graph,
                "fallback_graph": add_impact_sidecar(saved, impacts) if saved else None,
                "origin": "legacy_generated",
            })
        elif generated:
            record = generated
        else:
            digest = sha(canonical(graph.model_dump(mode="json")))
            record = LegacyGraphArchive(
                preview_id=uuid5(NAMESPACE_URL, "urn:vks:legacy-graph:" + digest), graph=graph, origin="legacy",
            )
        raw = record.model_dump_json().encode("utf-8")
        if len(raw) > MAX_GRAPH_ARCHIVE_BYTES:
            raise DomainError("VKS_LIMIT_EXCEEDED", "旧图谱与影响关系归档超过保存上限", 413)
        row = GraphSelection(
            project_id=pid, release_id=release.id, graph_key=graph_key,
            revision_id=str(record.preview_id), payload_hash=service.objects.put(session, raw).hash,
        )
        session.add(row)
        stored[graph_key] = row
    return stored


def archive_workspace_graphs(service, session, pid):
    directory = BusinessGraphService(service).directory
    release_ids = set()
    candidates = chain(directory.glob("*.json"), (directory / "generated").glob("*"), (directory / "releases").glob("*"))
    for path in candidates:
        identity = path.stem if path.parent == directory else path.name
        try:
            if identity == str(UUID(identity)):
                release_ids.add(identity)
        except ValueError:
            continue
    changed = False
    for group in chunks(release_ids):
        trashed = select(MaterialTrash.target_id).where(
            MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
        )
        for release in session.scalars(select(Release).where(
            Release.project_id == pid, Release.id.in_(group), normal_release(), Release.id.not_in(trashed),
        )):
            try:
                records = archive_legacy_graphs(service, session, release, directory=directory)
                changed |= any(row in session.new for row in records.values())
            except DomainError as error:
                if error.code != "VKS_INTEGRITY_ERROR":
                    raise
    return changed
