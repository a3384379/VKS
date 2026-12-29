"""Recognize the project graph material and previously imported evidence."""

import re

from sqlalchemy import select

from .models import Entity, Revision, document_structure

GRAPH_MATERIAL = "graph_supplement"
GRAPH_MATERIAL_KEY = "material.graph-supplements"
GRAPH_MATERIAL_NAME = "图谱补充资料"
LEGACY_PATH = re.compile(r"(?:documents/)?graph-supplements/([0-9a-f]{24})/")


def graph_evidence(revision):
    meta = document_structure(revision)
    # Large review batches defer the locator column. Only legacy material
    # without a declared path needs to load it.
    return graph_evidence_fields(meta, None if meta.get("material_path") else revision.locator)


def graph_evidence_fields(meta, locator):
    path = meta.get("material_path") or (locator or {}).get("relative_path") or ""
    return meta.get("material_purpose") == GRAPH_MATERIAL or bool(LEGACY_PATH.match(path))


def graph_package_ids(session, pid):
    """Legacy batch packages share the internal import path and generated batch name."""
    path = Revision.metadata_json["material_path"].as_string()
    package = Revision.metadata_json["material_package_id"].as_string()
    legacy = session.execute(
        select(package, path).join(Entity, Entity.id == Revision.entity_id).where(
            Revision.project_id == pid, Entity.type == "document", package.is_not(None),
            path.startswith("graph-supplements/", autoescape=True),
        ).distinct()
    )
    names = {}
    for package_id, entry in legacy:
        match = LEGACY_PATH.match(entry or "")
        if match:
            names.setdefault(package_id, set()).add(f"{GRAPH_MATERIAL_NAME} · {match[1][:8]}")
    if not names:
        return set()
    return {
        package_id for package_id, name in session.execute(
            select(Revision.entity_id, Revision.name).where(
                Revision.project_id == pid, Revision.entity_id.in_(names),
            ).distinct()
        )
        if name in names[package_id]
    }
