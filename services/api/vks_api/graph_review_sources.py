"""Resolve ordinary graph citations without editing the graph or its frozen origin."""

from functools import cache
from hashlib import sha256
from uuid import UUID

from .business_graph_contracts import GraphEvidenceInput
from .graph_evolution_repairs import same_citation_context, unique_passage
from .graph_material import graph_evidence
from .models import Revision


def anchor_key(gap, key):
    # A review may use a newer chapter than the saved graph. Keep both inputs:
    # the graph citation for authorization and a distinct immutable review pin.
    return "anchor_" + sha256(f"{gap}/{key}".encode()).hexdigest()


def same_chapter(doc, target, previous, current):
    """Compare the full business input, independent of the importer and revision envelope."""
    if not all((doc, target, previous, current)):
        return False
    if (doc.project_id != target.project_id or previous.project_id != doc.project_id
            or current.project_id != doc.project_id or doc.entity_id != target.entity_id
            or previous.entity_id != current.entity_id or previous.name != current.name
            or not previous.content or not current.content
            or previous.content.rstrip("\r\n") != current.content.rstrip("\r\n")):
        return False
    if previous.id == current.id:
        return True

    def scope(row):
        # Re-import may change source packaging and physical position. Keep
        # heading ancestry, applicability and every unknown field significant.
        return {k: v for k, v in row.metadata_json.items()
                if k not in {"ordinal", "material_package_id", "identity_origin"}}

    return doc.name == target.name and scope(previous) == scope(current)


def aligned_sources(graphs, s, actor, pid, choices, visible, *, identical_only=False):
    """Prior visibility is required. Recheck scope, membership and visibility at the destination."""
    from .business_graph_supplements import GraphSupplements
    from .graph_gap_migration import _blocks
    from .models import Entity
    from .service import DomainError

    @cache
    def blocks(rid):
        doc = s.get(Revision, rid)
        selected = choices
        if choices.get(doc.entity_id) != rid:
            # Authorize every member at its historical revision. A readable
            # heading by itself is not authority to use the whole block.
            sections = graphs.links.documents._sections(s, s.get(Entity, doc.entity_id), doc)
            selected = {row.entity_id: row.id for row in (doc, *sections)}
        try:
            return _blocks(GraphSupplements(graphs), s, actor, pid, selected, doc)
        except DomainError as exc:
            if exc.code != "VKS_INTEGRITY_ERROR":
                raise
            return {}

    selected = set(choices.values())
    from .document_references import _revisions_without_body

    deferred = {str(rid) for ref in visible.values()
                for rid in (ref.document_revision_id, ref.section_revision_id) if str(rid) not in selected}
    rows = _revisions_without_body(s, deferred)
    current_rows = _revisions_without_body(s, {choices[row.entity_id] for row in rows.values() if row.entity_id in choices})
    section_ids = {str(ref.section_revision_id) for ref in visible.values()}
    section_ids.update(choices[r.entity_id] for r in rows.values() if r.id in section_ids and r.entity_id in choices)
    graphs.reading.preload_document_bodies(s, (r for r in (*rows.values(), *current_rows.values())
                                               if r.project_id == pid and r.id in section_ids))
    candidates = {}
    for key, ref in visible.items():
        did, sid = str(ref.document_revision_id), str(ref.section_revision_id)
        if did in selected and sid in selected:
            continue
        doc, section = s.get(Revision, did), s.get(Revision, sid)
        if not doc or not section:
            continue
        current_doc = choices.get(doc.entity_id)
        current_section = choices.get(section.entity_id)
        if not current_doc or not current_section:
            continue
        latest = s.get(Revision, current_section)
        if not latest or latest.project_id != pid:
            continue
        candidates[key] = GraphEvidenceInput(
            key=key, claim=ref.claim, document_revision_id=UUID(current_doc),
            section_revision_id=UUID(current_section), content_sha256=latest.content_sha256,
        )
    if not candidates:
        return {}
    accepted = {}
    for key, ref in graphs._evidence(s, actor, pid, choices, candidates.values()).items():
        old = visible[key]
        previous, current = (s.get(Revision, str(item.section_revision_id)) for item in (old, ref))
        doc, target = (s.get(Revision, str(item.document_revision_id)) for item in (old, ref))
        if target.entity_id != doc.entity_id or previous.entity_id != current.entity_id:
            continue
        equivalent = same_chapter(doc, target, previous, current)
        if identical_only and not equivalent:
            continue
        if graph_evidence(doc) or graph_evidence(target):
            if previous.id != current.id or not (graph_evidence(doc) and graph_evidence(target)):
                continue
            old_blocks, new_blocks = blocks(doc.id), blocks(target.id)
            owners = [name for name, (ids, _) in old_blocks.items() if previous.id in ids]
            if len(owners) != 1 or old_blocks[owners[0]] != new_blocks.get(owners[0]):
                continue
        if equivalent or same_citation_context(
            previous, current, unique_passage(doc, previous, old.claim), unique_passage(target, current, old.claim),
        ):
            accepted[key] = ref
    return accepted


def required_inputs(record):
    from .graph_proofs import proof_keys, proof_map

    required = {k for proof in proof_map(record).values() for k in proof_keys(proof)}
    required.update(k for d in record.get("gap_judgments", {}).values() for k in d["inputs"])
    return required


def proof_evidence(graphs, s, actor, pid, choices, record, visible):
    """An unchanged section still belongs to the new document only after membership verification."""
    subset = {key: visible[key] for key in required_inputs(record) if key in visible}
    return visible | aligned_sources(graphs, s, actor, pid, choices, subset, identical_only=True) if subset else visible


def same_review_input(s, gap, key, old, new, pins):
    """A physical graph rebase must not lose a decision made on that exact chapter."""
    if old is None or new is None or old.claim != new.claim:
        return False
    if old == new:
        return True
    pin = pins.get(anchor_key(gap, key))
    if pin:
        return new.model_dump(mode="json", exclude={"key"}) == {k: v for k, v in pin.items() if k != "key"}
    return same_source_revision(s, old, new)


def same_source_revision(s, old, new):
    """Compare unpinned references after checking the literal claim."""
    doc, target = (s.get(Revision, str(ref.document_revision_id)) for ref in (old, new))
    previous, current = (s.get(Revision, str(ref.section_revision_id)) for ref in (old, new))
    return (same_chapter(doc, target, previous, current)
            and previous.content_sha256 == old.content_sha256 and current.content_sha256 == new.content_sha256
            and not graph_evidence(doc) and not graph_evidence(target))
