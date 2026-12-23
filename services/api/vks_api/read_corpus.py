"""Share narrow document facts, never ORM identities or authorization decisions."""
import json
import zlib
from collections import deque
from itertools import batched
from types import SimpleNamespace

from .documents import DocumentService
from .service import DomainError


def collect(s, key, choices):
    s.info["vks_collect_corpus"] = key, choices, []
    s.info["vks_no_embeds"] = set()


def observe(s, row):
    pending = s.info.get("vks_collect_corpus")
    if pending is None:
        return
    _, choices, rows = pending
    rid, eid, kind, stable, name, artifact, meta, locator, content, external = row
    if choices.get(eid) != rid:
        s.info.pop("vks_collect_corpus")
        return
    if kind == "document":
        if not isinstance(meta.get("section_revision_ids"), list):
            s.info.pop("vks_collect_corpus")
            return
        fields = [meta.get(k) for k in ("section_revision_ids", "section_count", "material_path", "material_purpose")]
        fields.append(locator.get("relative_path") if isinstance(locator, dict) else None)
    else:
        fields = [meta.get("document_key")]
    rows.append((rid, eid, kind, stable, name, artifact, fields, meta.get("status"), content, external))


def finish(s, cache):
    pending = s.info.pop("vks_collect_corpus", None)
    if pending:
        key, choices, rows = pending
        install(s, key[0], choices, rows, citations=True)
        from .document_references import _input_fingerprint
        facts = sorted((eid, kind, stable, rid) for rid, eid, kind, stable, *_ in rows)
        analysis = SimpleNamespace(project_id=key[0], id=key[1])
        reference_inputs = key, _input_fingerprint(analysis, facts), s.info.pop("vks_no_embeds")
        del facts
        # A hand-off within the process. Never retain uncompressed bodies or
        # put a second copy of the keyword corpus on disk.
        blocks = deque()
        size = 0
        for group in batched(rows, 64):
            block = zlib.compress(json.dumps(group, ensure_ascii=False, separators=(",", ":")).encode(), 1)
            size += len(block)
            if size > 8 * 1024 * 1024:
                return
            blocks.append(block)
        with cache.lock:
            cache.last_corpus = key, blocks
            cache.reference_inputs = reference_inputs


def reuse(s, cache, key, choices):
    # Consume once. A later inspection uses the existing inspection projection.
    # Concurrent misses can always use the current transaction's policy reader.
    with cache.lock:
        prior, blocks = getattr(cache, "last_corpus", (None, ()))
        if key is None or prior != key:
            return
        del cache.last_corpus

    def unpack():
        while blocks:
            yield from json.loads(zlib.decompress(blocks.popleft()))

    install(s, key[0], choices, unpack())


def install(s, pid, choices, rows, *, citations=False):
    from .reading import InspectionRevision

    chapters = {}
    documents = []
    pairs = {}
    for rid, eid, kind, stable, name, artifact, fields, status, content, external in rows:
        if choices.get(eid) != rid:
            return
        if kind == "section":
            chapters[rid] = eid, artifact, fields[0]
            if citations:
                continue
            metadata = {"document_key": fields[0]}
        else:
            metadata = {"section_revision_ids": fields[0], "section_count": fields[1]}
        entity = SimpleNamespace(id=eid, project_id=pid, type=kind, stable_key=stable)
        if citations:
            metadata.update(material_path=fields[2], material_purpose=fields[3])
            revision = SimpleNamespace(id=rid, entity_id=eid, name=name, artifact_id=artifact,
                                       metadata_json=metadata, locator={"relative_path": fields[4]})
        else:
            revision = InspectionRevision(rid, eid, name, artifact, metadata, content, external, s)
        if kind == "document":
            documents.append((entity, revision))
        if status != "removed":
            pairs[eid] = entity, revision
    # A partial or legacy map still goes through the full SQL resolver.
    members = s.info.setdefault("vks_mapped_section_members", set())
    for entity, doc in documents:
        try:
            ids, key = DocumentService._membership_mapping(entity, doc)
        except DomainError:
            continue
        if all(rid in chapters and chapters[rid][1:] == (doc.artifact_id, entity.stable_key) for rid in ids):
            if len({chapters[rid][0] for rid in ids}) == len(ids):
                members.add(key)
    if citations:
        s.info["vks_corpus_documents"] = pid, choices, documents
    else:
        s.info["vks_corpus_rows"] = pid, choices, pairs
