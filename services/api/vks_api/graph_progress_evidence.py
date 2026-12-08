"""Narrow, live evidence reads for the construction overview."""

from sqlalchemy import text

from .business_graph_contracts import GraphEvidence
from .service import canonical


def install_sqlite(connection):
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS graph_read_evidence (
        project TEXT NOT NULL,
        document TEXT NOT NULL REFERENCES entity_revision(id) ON DELETE CASCADE,
        section TEXT NOT NULL REFERENCES entity_revision(id) ON DELETE CASCADE,
        PRIMARY KEY (project, document, section)
    ) WITHOUT ROWID""")
    # A positive witness was validated against the entire document's section
    # map. Changing any member can invalidate it, including an uncited one.
    for table in ("entity", "entity_revision"):
        for operation in ("UPDATE", "DELETE"):
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS graph_evidence_{table}_{operation.lower()}
                AFTER {operation} ON {table} BEGIN
                    DELETE FROM graph_read_evidence WHERE project=OLD.project_id;
                END""")


def live_revisions(s, pid, ids):
    if not ids:
        return {}
    return {row.id: row for row in s.execute(text("""
        SELECT r.id, r.entity_id, e.type AS kind, r.name, r.content_sha256 AS digest,
               json_extract(r.metadata_json, '$.status') AS status
        FROM entity_revision r
        JOIN entity e ON e.id=r.entity_id AND e.project_id=:project
        LEFT JOIN artifact a ON a.id=r.artifact_id AND a.project_id=:project
        WHERE r.project_id=:project AND e.type IN ('document','section')
        AND (r.artifact_id IS NULL OR a.id IS NOT NULL)
        AND r.id IN (SELECT value FROM json_each(:ids))
    """), {"project": pid, "ids": canonical(sorted(ids))})}


def project_evidence(graphs, s, actor, pid, refs, rows, facts):
    documents = {str(ref.document_revision_id) for ref in refs.values()}
    witnesses = set(s.execute(text("""
        SELECT document, section FROM graph_read_evidence
        WHERE project=:project AND document IN (SELECT value FROM json_each(:ids))
    """), {"project": pid, "ids": canonical(sorted(documents))}).tuples())
    resolved = {}
    unindexed = {}
    for identity, ref in refs.items():
        did, sid = str(ref.document_revision_id), str(ref.section_revision_id)
        doc, sec = rows.get(did), rows.get(sid)
        if (doc is None or sec is None or doc.kind != "document" or sec.kind != "section"
                or doc.status == "removed" or sec.status == "removed" or sec.digest != ref.content_sha256):
            continue
        if (did, sid) in witnesses:
            resolved[identity] = (doc.entity_id, sec.entity_id, GraphEvidence(
                key=ref.key, label=sec.name, document_label=doc.name, claim=ref.claim,
                document_revision_id=ref.document_revision_id, section_revision_id=ref.section_revision_id,
            ))
        else:
            unindexed[identity] = ref
    if not unindexed:
        return resolved
    missing = {str(key) for ref in unindexed.values() for key in (ref.document_revision_id, ref.section_revision_id)}
    candidates = graphs.links._visible_rows(
        s, actor, pid, ((rows[key].entity_id, key) for key in missing),
        types={"document", "section"}, metadata_only=True,
    )
    verified = graphs._project_evidence(s, candidates, unindexed.values())
    for identity, ref in unindexed.items():
        if evidence := verified.get(ref.key):
            did, sid = str(ref.document_revision_id), str(ref.section_revision_id)
            facts.new_evidence.add((did, sid))
            resolved[identity] = (rows[did].entity_id, rows[sid].entity_id, evidence)
    return resolved
