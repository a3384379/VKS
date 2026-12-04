"""Project a frozen 4.1 release without consulting mutable workspace preferences."""

from sqlalchemy import select

from ..document_presentation import KEY, presentation_for_release
from ..document_references import reference_index_value
from ..knowledge import AnalysisSource
from ..models import Analysis, Evidence, Relation, Revision, Selection, relation_payload
from ..object_store import CorruptObject
from ..reading import ReadingService
from ..service import Service
from .models import LegacyReleaseRoot, RetentionRoot
from .projection import WorkspaceProjection, columns, evidence_record


def _check_selections(session, analysis, manifest):
    expected = {
        row["entity_id"]: (row["entity_revision_id"], row["content_sha256"])
        for row in manifest["selections"]
    }
    selected = session.execute(
        select(Selection.entity_id, Revision.id, Revision.content_sha256)
        .join(Revision, Revision.id == Selection.entity_revision_id)
        .where(Selection.analysis_set_id == analysis.id)
    )
    if len(expected) != len(manifest["selections"]) or expected != {
        entity_id: (revision_id, digest) for entity_id, revision_id, digest in selected
    }:
        raise CorruptObject("Frozen selection differs from the legacy manifest")
    return {revision_id: entity_id for entity_id, (revision_id, _) in expected.items()}


def _references(projection, manifest, selected):
    snapshot = manifest.get("reference_snapshot")
    if not snapshot:
        return
    details = manifest.get("reference_snapshot_details", {})
    for row in snapshot["references"]:
        identity = row["id"]
        source_id = selected[row["source"]["document_revision_id"]]
        projection._same_or_store(
            "references", identity, reference_index_value(projection.pid, source_id, row, details[identity])
        )


def legacy_links(session, release):
    aid = release.analysis_set_id
    evidence = {
        row.id: row for row in session.scalars(select(Evidence).where(Evidence.analysis_set_id == aid))
    }
    relations = {
        row.id: row for row in session.scalars(select(Relation).where(Relation.analysis_set_id == aid))
    }
    if any(row.project_id != release.project_id for rows in (evidence, relations) for row in rows.values()):
        raise CorruptObject("Frozen links leave the legacy release project")
    for entry in release.manifest_json["relations"]:
        expected = relation_payload(entry)
        row = relations.get(expected["id"])
        if row is None:
            raise CorruptObject("Frozen relationship is absent from its recorded analysis")
        current = Service.relation_dto(row)
        if any(current.get(key) != value for key, value in expected.items()) or not set(row.evidence_ids) <= evidence.keys():
            raise CorruptObject("Frozen relationship or evidence differs from the legacy manifest")
    return evidence, relations


def verify_legacy_links(session, release, tree, root):
    evidence, relations = legacy_links(session, release)
    pid = release.project_id
    for collection, rows, shape in (
        ("evidence", evidence, evidence_record),
        ("relations", relations, lambda row: columns(row, skip={"analysis_set_id", "row_version"})),
    ):
        actual = dict(tree.items(pid, root, collection))
        if actual.keys() != rows.keys() or any(tree.record(ref) != shape(rows[key]) for key, ref in actual.items()):
            raise CorruptObject("Migrated historical link rows differ from the retained state root")


def build_legacy_root(service, session, release, graph_directory):
    from .graphs import archive_legacy_graphs

    index = ReadingService(service).index(session, release)
    analysis = session.get(Analysis, release.analysis_set_id)
    if analysis is None or analysis.project_id != release.project_id or analysis.state != "frozen":
        raise CorruptObject("Legacy release has no matching frozen analysis")
    manifest = release.manifest_json
    selected = _check_selections(session, analysis, manifest)
    legacy_links(session, release)
    graphs = archive_legacy_graphs(service, session, release, directory=graph_directory)
    coverage = "recorded-release-sidecars" if graphs else "original-state-unrecorded"
    projection = WorkspaceProjection(service, session, analysis, None)
    with projection.tree.batch():
        projection._revisions()
        evidence, _ = projection._evidence(None)
        projection._relations(evidence, None)
        projection._same_or_store(
            "workspace", "settings", {
                "sources": manifest["sources"],
                "ruleset_version": manifest["ruleset_version"],
                "runtime_alignment": manifest["runtime_alignment"],
                "analysis_sources": [
                    {"source_snapshot_id": row.source_snapshot_id, "role": row.role}
                    for row in session.scalars(
                        select(AnalysisSource).where(AnalysisSource.analysis_set_id == analysis.id)
                        .order_by(AnalysisSource.source_snapshot_id)
                    )
                ],
            },
        )
        if KEY in manifest:
            projection._same_or_store("workspace", "presentation", {"settings": presentation_for_release(session, release)})
        if index.knowledge_property_schema is not None:
            projection._same_or_store("properties", "definitions", index.knowledge_property_schema)
        for view in index.knowledge_saved_views:
            if view["visibility"] == "project":
                identity = view["view_id"]
                projection._same_or_store(
                    "shared_views", identity, {
                        "id": identity,
                        "project_id": release.project_id,
                        "owner_id": view["owner_id"],
                        "visibility": "project",
                        "name": view["name"],
                        "definition_json": view["definition"],
                        "archived": view["archived"],
                    },
                )
        _references(projection, manifest, selected)
        for document_id, records in (index.embed_by_document or {}).items():
            projection._same_or_store("embeds", document_id, records)
        for graph in graphs.values():
            projection._same_or_store(
                "graphs", f"{release.id}/{graph.graph_key}", columns(graph), [graph.payload_hash],
            )
    root = projection.tree.update(release.project_id, None, projection.state)
    session.add(LegacyReleaseRoot(
        release_id=release.id, manifest_sha256=release.manifest_sha256, root_hash=root, graph_coverage=coverage,
    ))
    session.add(RetentionRoot(kind="legacy", owner_id=release.id, root_hash=root))
