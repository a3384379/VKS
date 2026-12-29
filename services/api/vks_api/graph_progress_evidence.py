"""Narrow, live evidence reads for the construction overview."""

import json

from sqlalchemy import text

from .read_metrics import stage
from .business_graph_contracts import GraphEvidence
from .models import Entity, document_structure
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
    facts = s.info.get("vks_graph_read_facts")
    cached = facts.revisions if facts and facts.project == pid and s.info.get("vks_read_only") else {}
    ids = set(ids)
    missing = ids - cached.keys()
    if missing:
        cached.update(_live_rows(s, pid, missing))
    return {key: cached[key] for key in ids if key in cached}


@stage("live_rows")
def _live_rows(s, pid, ids):
    facts = s.info.get("vks_graph_read_facts")
    witnesses = facts.witnesses if facts and facts.project == pid and s.info.get("vks_read_only") else None
    revisions = {}
    for row in s.execute(text("""
        SELECT r.id, r.entity_id, e.type AS kind, r.name, r.content_sha256 AS digest,
               json_extract(r.metadata_json, '$.status') AS status,
               CASE WHEN e.type='document' THEN (
                   SELECT json_group_array(section) FROM graph_read_evidence
                   WHERE project=:project AND document=r.id
               ) END AS members
        FROM entity_revision r
        JOIN entity e ON e.id=r.entity_id AND e.project_id=:project
        LEFT JOIN artifact a ON a.id=r.artifact_id AND a.project_id=:project
        WHERE r.project_id=:project AND e.type IN ('document','section')
        AND (r.artifact_id IS NULL OR a.id IS NOT NULL)
        AND r.rowid IN (
            SELECT src.rowid FROM entity_revision src
            WHERE src.id IN (SELECT value FROM json_each(:ids)) AND src.project_id=:project
        )
    """), {"project": pid, "ids": canonical(sorted(ids))}):
        if witnesses is not None and row.members is not None and row.id not in witnesses:
            witnesses[row.id] = set(json.loads(row.members))
        revisions[row.id] = row
    return revisions


def membership(s, pid, documents, facts):
    cache = facts.witnesses if facts and facts.project == pid and s.info.get("vks_read_only") else {}
    missing = documents - cache.keys()
    if missing:
        cache.update((key, set()) for key in missing)
        for doc, section in s.execute(text("""
            SELECT document, section FROM graph_read_evidence
            WHERE project=:project AND document IN (SELECT value FROM json_each(:ids))
        """), {"project": pid, "ids": canonical(sorted(missing))}):
            cache[doc].add(section)
    return cache


def project_evidence(graphs, s, actor, pid, refs, rows, facts):
    documents = {str(ref.document_revision_id) for ref in refs.values()}
    witnesses = membership(s, pid, documents, facts)
    resolved = {}
    unindexed = {}
    for identity, ref in refs.items():
        did, sid = str(ref.document_revision_id), str(ref.section_revision_id)
        doc, sec = rows.get(did), rows.get(sid)
        if (doc is None or sec is None or doc.kind != "document" or sec.kind != "section"
                or doc.status == "removed" or sec.status == "removed" or sec.digest != ref.content_sha256):
            continue
        if sid in witnesses[did]:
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
    # Indexed evidence is already keyed by revision identity. Only the legacy
    # verifier joins on local keys, which can collide across different graphs.
    duplicated = len({ref.key for ref in unindexed.values()}) != len(unindexed)
    legacy = {
        identity: ref.model_copy(update={"key": f"overview-{i}"})
        for i, (identity, ref) in enumerate(unindexed.items(), start=1)
    } if duplicated else unindexed
    verified = graphs._project_evidence(s, candidates, legacy.values())
    for identity, ref in legacy.items():
        if evidence := verified.get(ref.key):
            if duplicated:
                evidence = evidence.model_copy(update={"key": unindexed[identity].key})
            did, sid = str(ref.document_revision_id), str(ref.section_revision_id)
            facts.new_evidence.add((did, sid))
            # A miss was cached before validation. Publish the newly proven
            # membership with the tree, without mutating a previous snapshot.
            if isinstance(witnesses[did], frozenset):
                witnesses[did] = set(witnesses[did])
            witnesses[did].add(sid)
            resolved[identity] = (rows[did].entity_id, rows[sid].entity_id, evidence)
    return resolved


def _review_rows(reading, s, rows, ids, *, metadata_only=False):
    """Only documents may defer reference indexes. Compare section metadata in full."""
    from .documents import DocumentService

    documents = {key for key in ids if rows[key].kind == "document"}
    revisions = reading.revision_rows(s, documents, metadata_only=metadata_only, graph_documents=True)
    DocumentService.prefetch_section_members(s, ((s.get(Entity, row.entity_id), row) for row in revisions))
    return revisions + reading.revision_rows(s, ids - documents, metadata_only=metadata_only)


def prepare_supplements(graphs, s, pid, links, records, unavailable):
    """Batch raw, same-project chapters for candidate supplementary links.

    No link is accepted here. The normal reader checks the source release,
    exact selected revisions, permissions and whole question on every use.
    """
    from .graph_proofs import proof_map

    wanted = {key: proof_map(record).keys() | record.get("gap_judgments", {}).keys()
              for key, record in records.items()}
    ids = {str(rid) for link in links if link.gap_key in wanted.get(link.graph_key, ())
           and str(link.source_release_id) not in unavailable
           for rid in (link.document_revision_id, link.section_revision_id)}
    if len(ids) <= 2 or len(ids) > 512:
        return
    rows = live_revisions(s, pid, ids)
    _review_rows(graphs.reading, s, rows, rows.keys(), metadata_only=True)


def prepare_reviews(graphs, s, pid, choices, inputs, facts, source_ids):
    """Prime raw inputs only. Alignment still checks identity, scope, membership and text."""
    from .graph_material import graph_evidence

    ids = {str(key) for ref in inputs for key in (ref.document_revision_id, ref.section_revision_id)}
    # Use the exact selection already read in this transaction. Fetch only
    # uncached current revisions, with the same ownership checks as history.
    original = live_revisions(s, pid, ids | source_ids)
    if hasattr(choices, "prefetch"):
        choices.prefetch(row.entity_id for row in original.values())
    current = live_revisions(s, pid, {choices[row.entity_id] for row in original.values() if row.entity_id in choices})
    rows = original | current
    membership(s, pid, {key for key, row in rows.items() if row.kind == "document"}, facts)
    targets = {choices.get(original[key].entity_id) for key in ids if key in original}
    revisions = _review_rows(graphs.reading, s, rows, (ids | targets) & rows.keys())
    # Supplemental evidence is grouped by block, so alignment can need
    # siblings that are not direct graph citations.
    siblings = set()
    for row in revisions:
        if isinstance(keys := document_structure(row).get("section_revision_ids"), list) and graph_evidence(row):
            siblings.update(key for key in keys if isinstance(key, str))
    members = graphs.reading.revision_rows(s, live_revisions(s, pid, siblings))
    bodies = [r for r in revisions if rows[r.id].kind == "section" or graph_evidence(r)]
    graphs.reading.preload_document_bodies(s, members + bodies)
