"""Share narrow document facts, never ORM identities or authorization decisions."""
import json
from collections import deque
from dataclasses import dataclass, field
from types import SimpleNamespace

import zstandard

from .documents import DocumentService
from .read_blocks import BlockEncoder
from .service import DomainError


@dataclass
class _Corpus:
    key: object
    choices: dict
    rows: list = field(default_factory=list)
    window: list = field(default_factory=list)
    blocks: deque = field(default_factory=deque)
    encoder: BlockEncoder = field(default_factory=BlockEncoder)
    size: int = 0

    def flush(self):
        if self.window:
            raw = json.dumps(self.window, ensure_ascii=False, separators=(",", ":")).encode()
            self.window.clear()
            block = self.encoder.compress(raw)
            self.size += len(block)
            if self.size <= 8 * 1024 * 1024:
                self.blocks.append(block)
            else:
                self.blocks.clear()


def collect(s, key, choices):
    s.info["vks_corpus_mapped"] = False
    s.info["vks_collect_corpus"] = _Corpus(key, choices)
    s.info["vks_no_embeds"] = set()


def observe(s, row):
    pending = s.info.get("vks_collect_corpus")
    if pending is None:
        return
    rid, eid, kind, stable, name, artifact, meta, locator, content, external = row
    if pending.choices.get(eid) != rid:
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
    # Keep the full text only until its window is packed. Citation
    # membership and reference fingerprints need identities, not bodies.
    data = (rid, eid, kind, stable, name, artifact, fields, meta.get("status"))
    pending.rows.append((*data, None, None))
    if pending.size <= 8 * 1024 * 1024:
        pending.window.append((*data, content, external))
        if len(pending.window) >= 64:
            pending.flush()


def finish(s, cache):
    pending = s.info.pop("vks_collect_corpus", None)
    if pending:
        pending.flush()
        key, choices, rows = pending.key, pending.choices, pending.rows
        s.info["vks_corpus_mapped"] = install(s, key[0], choices, rows, citations=True)
        from .document_references import RESOLVER_VERSION, _input_fingerprint
        facts = sorted((eid, kind, stable, rid) for rid, eid, kind, stable, *_ in rows)
        analysis = SimpleNamespace(project_id=key[0], id=key[1])
        reference_inputs = key, _input_fingerprint(analysis, facts), s.info.pop("vks_no_embeds")
        del facts
        # Store the complement, never a grant. Every ID that was not
        # positively observed as plain still needs its original resolver.
        exceptions = set(choices.values()) - reference_inputs[2]
        if len(exceptions) <= 4096:
            cache.put("reference-endpoints", [RESOLVER_VERSION, key], [reference_inputs[1], sorted(exceptions)])
        # A hand-off within the process. Never retain uncompressed bodies or
        # put a second copy of the keyword corpus on disk.
        if pending.size > 8 * 1024 * 1024:
            return
        with cache.lock:
            cache.last_corpus = key, pending.blocks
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
        decoder = zstandard.ZstdDecompressor()
        while blocks:
            yield from json.loads(decoder.decompress(blocks.popleft()))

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
    verified = 0
    for entity, doc in documents:
        try:
            ids, key = DocumentService._membership_mapping(entity, doc)
        except DomainError:
            continue
        if all(rid in chapters and chapters[rid][1:] == (doc.artifact_id, entity.stable_key) for rid in ids):
            if len({chapters[rid][0] for rid in ids}) == len(ids):
                members.add(key)
                verified += 1
    if citations:
        s.info["vks_corpus_documents"] = pid, choices, documents
        return verified == len(documents)
    else:
        s.info["vks_corpus_rows"] = pid, choices, pairs
