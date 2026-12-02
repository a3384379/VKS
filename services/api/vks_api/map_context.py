"""Small, baseline-bound reads for opening a map and locating its next root."""

from typing import Any

from fastapi import Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import defer

from .models import Analysis, Entity, Release, Revision
from .reading import ReadingService, chunks
from .v2_contracts import Envelope


class MapEntry(BaseModel):
    id: str
    entity_revision_id: str
    type: str
    name: str
    stable_key: str


class MapContext(BaseModel):
    project: dict[str, Any]
    selected_analysis_set: dict[str, Any] | None
    selected_release: dict[str, Any] | None
    analysis_sets: list[dict[str, Any]]
    releases: list[dict[str, Any]]
    has_prototype: bool
    seed_id: str | None
    navigation_entities: list[MapEntry]
    entity_types: list[str]


def analysis_summary(row):
    return {
        "id": row.id,
        "name": row.name,
        "state": row.state,
        "selection_version": row.selection_version,
        "runtime_alignment": row.runtime_alignment,
    }


def entry_query(pid):
    return (
        select(Entity.id, Revision.id.label("entity_revision_id"), Entity.type, Revision.name, Entity.stable_key)
        .join(Revision, Revision.entity_id == Entity.id)
        .where(Entity.project_id == pid, Revision.project_id == pid)
    )


def install_map_context(app, service, actor, envelope):
    root = "/api/v4/projects/{pid}"
    reading = ReadingService(service)
    active_actor = Depends(actor)

    @app.get(root + "/map-context", response_model=Envelope[MapContext])
    def map_context(
        pid: str,
        request: Request,
        analysis_set_id: str | None = None,
        release_id: str | None = None,
        entity: str = "",
        action: str = "",
        journey: str = "",
        a=active_actor,
    ):
        with reading.db() as s:
            analysis, release = reading.baseline(s, a, pid, analysis_set_id, release_id)
            choices, _ = reading.selections(s, analysis, release)
            visible = reading.visible_ids(s, a, pid, choices)
            requested = [visible[eid] for eid in (entity, action, journey) if eid in visible]
            navigation = (
                list(s.execute(entry_query(pid).where(Revision.id.in_(requested))).mappings()) if requested else []
            )
            seed = entity if entity in visible else None
            kinds, candidates = set(), []
            has_prototype = False
            for batch in chunks(visible.values()):
                scoped = entry_query(pid).where(Revision.id.in_(batch))
                batch_kinds = set(s.scalars(scoped.with_only_columns(Entity.type).distinct()))
                kinds.update(batch_kinds)
                if not has_prototype and "page" in batch_kinds:
                    # Match prototypeManifest in the Web shell, including pages without a
                    # default-state screenshot. Keep the JSON type of the schema version.
                    versions = scoped.where(Entity.type == "page").with_only_columns(
                        Revision.metadata_json[("prototype_manifest", "schemaVersion")]
                    )
                    has_prototype = any(version == "1.0" for version in s.scalars(versions))
                if not seed:
                    # Match the workspace's preference for an active action. The final
                    # ordering is deterministic even when many SQL batches are needed.
                    priority = case(
                        (
                            (Entity.type == "action")
                            & (func.coalesce(Revision.metadata_json["status"].as_string(), "") != "removed"),
                            0,
                        ),
                        else_=1,
                    ).label("priority")
                    row = s.execute(
                        scoped.with_only_columns(priority, Entity.id).order_by(priority, Entity.id).limit(1)
                    ).first()
                    if row:
                        candidates.append(tuple(row))
            if not seed and candidates:
                seed = min(candidates)[1]
            analyses = []
            if service._can(s, a, pid, "knowledge:edit"):
                analyses = [
                    analysis_summary(row)
                    for row in s.scalars(
                        select(Analysis)
                        .options(defer(Analysis.sources))
                        .where(Analysis.project_id == pid)
                        .order_by(Analysis.created_at.desc())
                    )
                ]
            releases = s.scalars(service._release_catalog(pid).options(defer(Release.manifest_json)))
            return envelope(
                request,
                {
                    "project": service.project_dto(service.require(s, a, pid)),
                    "selected_analysis_set": analysis_summary(analysis) if analysis else None,
                    "selected_release": service.release_dto(release) if release else None,
                    "analysis_sets": analyses,
                    "releases": [service.release_dto(row) for row in releases],
                    "seed_id": seed,
                    "has_prototype": has_prototype,
                    "navigation_entities": navigation,
                    "entity_types": sorted(kinds),
                },
            )

    @app.get(root + "/map-entities", response_model=Envelope[list[MapEntry]])
    def map_entities(
        pid: str,
        request: Request,
        q: str = Query(min_length=1, max_length=256),
        analysis_set_id: str | None = None,
        release_id: str | None = None,
        a=active_actor,
    ):
        with reading.db() as s:
            analysis, release = reading.baseline(s, a, pid, analysis_set_id, release_id)
            choices, _ = reading.selections(s, analysis, release)
            visible = reading.visible_ids(s, a, pid, choices)
            hits = []
            for batch in chunks(visible.values()):
                candidates = (
                    entry_query(pid)
                    .where(
                        Revision.id.in_(batch),
                        or_(
                            Revision.name.contains(q, autoescape=True),
                            Entity.stable_key.contains(q, autoescape=True),
                        ),
                    )
                    .order_by(Revision.name, Entity.id)
                    .limit(8)
                )
                hits.extend(s.execute(candidates).mappings())
            return envelope(request, sorted(hits, key=lambda row: (row["name"], row["id"]))[:8])
