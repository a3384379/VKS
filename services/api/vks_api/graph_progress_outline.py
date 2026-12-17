"""Versioned, permission-neutral outlines of immutable graph archives."""

import json
from functools import lru_cache
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import text

from .business_graph_contracts import GraphEvidenceInput, GraphMenuInput
from .object_store import ContentUnavailable, ObjectCatalog
from .service import canonical, sha

FORMAT = 1
MAX_OUTLINE_BYTES = 2 * 1024 * 1024
MAX_CACHED_BYTES = 128 * 1024
FIELDS = {
    "scenarios": ("key", "label", "start_step", "step_keys", "transition_keys", "evidence_keys"),
    "steps": ("key", "module_key", "evidence_keys"),
    "transitions": ("key", "from_step", "to_step", "evidence_keys"),
    "effects": ("key", "step_key", "object_key", "evidence_keys"),
    "impacts": ("key", "scenario_key", "source_step_key", "source_effect_keys", "target_graph_key", "target_scenario_key",
                "target_label", "evidence_keys"),
    "gaps": ("target_key", "question", "missing_evidence", "evidence_keys"),
    "modules": ("key",),
    "data_objects": ("key",),
}


def install_sqlite(connection):
    connection.exec_driver_sql("""CREATE TABLE IF NOT EXISTS graph_read_outline (
        payload_hash TEXT NOT NULL REFERENCES v5_object_catalog(hash) ON DELETE CASCADE,
        format INTEGER NOT NULL,
        seal TEXT NOT NULL,
        digest TEXT NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY (payload_hash, format)
    ) WITHOUT ROWID""")


def _seal(row):
    return canonical((row.storage_generation, row.codec, row.location, row.raw_size, row.stored_size, row.stored_sha256))


def _refs(rows):
    return [[row.key, str(row.document_revision_id), str(row.section_revision_id), row.content_sha256, row.claim]
            for row in rows]


def _encode_graph(graph):
    if graph is None:
        return None
    return {
        "identity": [str(graph.project_id), str(graph.release_id), graph.manifest_sha256, graph.graph_key],
        "menu": graph.menu.model_dump(mode="json"),
        "evidence_keys": graph.evidence_keys,
        "evidence": _refs(graph.evidence),
        **{kind: [[getattr(row, field) for field in fields] for row in ([graph.shown(s) for s in graph.scenarios] if kind == "scenarios" else getattr(graph, kind))]
           for kind, fields in FIELDS.items()},
    }


def encode_outline(proposal, row):
    if not row or row.state != "available":
        return None
    value = canonical({
        "revision": str(proposal.preview_id), "origin": proposal.origin, "inputs": _refs(proposal.inputs),
        "graph": _encode_graph(proposal.graph), "fallback": _encode_graph(getattr(proposal, "fallback_graph", None)),
    })
    if len(value.encode()) > MAX_OUTLINE_BYTES:
        return None
    return {"payload_hash": row.hash, "format": FORMAT, "seal": _seal(row), "digest": sha(value), "body": value}


def upsert(s, outlines):
    if outlines:
        s.execute(text("""INSERT INTO graph_read_outline (payload_hash, format, seal, digest, body)
            VALUES (:payload_hash, :format, :seal, :digest, :body)
            ON CONFLICT (payload_hash, format) DO UPDATE SET
                seal=excluded.seal, digest=excluded.digest, body=excluded.body"""), list(outlines))


def record_published(s, payload_hash, proposal):
    if s.bind.dialect.name == "sqlite":
        entry = encode_outline(proposal, s.get(ObjectCatalog, payload_hash))
        if entry:
            upsert(s, (entry,))


def batch(s, hashes):
    if not hashes:
        return {}
    return {row.payload_hash: row for row in s.execute(text("""
        SELECT payload_hash, seal, digest, body FROM graph_read_outline
        WHERE format=:format AND payload_hash IN (SELECT value FROM json_each(:hashes))
    """), {"format": FORMAT, "hashes": canonical(sorted(hashes))})}


def _decode_refs(rows):
    return [GraphEvidenceInput.model_construct(key=key, document_revision_id=UUID(doc), section_revision_id=UUID(sec),
                                               content_sha256=digest, claim=claim)
            for key, doc, sec, digest, claim in rows]


def _decode_graph(value):
    if value is None:
        return None
    project, release, origin, key = value["identity"]
    return SimpleNamespace(
        project_id=project, release_id=release, manifest_sha256=origin, graph_key=key,
        menu=GraphMenuInput.model_validate(value["menu"]), evidence_keys=value["evidence_keys"],
        evidence=_decode_refs(value["evidence"]),
        **{kind: [SimpleNamespace(**dict(zip(fields, row, strict=True))) for row in value[kind]]
           for kind, fields in FIELDS.items()},
    )


@lru_cache(maxsize=128)
def _decode_outline(body):
    value = json.loads(body)
    return SimpleNamespace(preview_id=value["revision"], origin=value["origin"], inputs=_decode_refs(value["inputs"]),
                           graph=_decode_graph(value["graph"]), fallback_graph=_decode_graph(value["fallback"]))


def read_outline(objects, origin, selection, row, stored):
    if row is not None and row.state != "available":
        raise ContentUnavailable("Object is unavailable")
    if not (row and stored and stored.seal == _seal(row) and sha(stored.body) == stored.digest):
        return None
    try:
        decode = _decode_outline if len(stored.body) <= MAX_CACHED_BYTES else _decode_outline.__wrapped__
        record = decode(stored.body)
        expected = (origin.project_id, origin.id, origin.root_hash or origin.manifest_sha256, selection["graph_key"])
        if record.preview_id != selection["revision_id"] or any(
            (graph.project_id, graph.release_id, graph.manifest_sha256, graph.graph_key) != expected
            for graph in (record.graph, record.fallback_graph) if graph
        ):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    objects.verify_catalogue_encoding(row)
    return record
