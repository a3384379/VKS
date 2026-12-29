"""Resolve ordinary graph citations without editing the graph or its frozen origin."""

from functools import cache
from hashlib import sha256
from uuid import UUID

from .business_graph_contracts import GraphEvidenceInput
from .graph_evolution_repairs import same_citation_context, unique_passage
from .graph_material import graph_evidence
from .models import Revision, document_structure


def anchor_key(gap, key):
    # A review may use a newer chapter than the saved graph. Keep both inputs:
    # the graph citation for authorization and a distinct immutable review pin.
    return "anchor_" + sha256(f"{gap}/{key}".encode()).hexdigest()


def same_scope(doc, target, previous, current):
    """Compare the full business input, independent of the importer and revision envelope."""
    if not all((doc, target, previous, current)):
        return False
    if (doc.project_id != target.project_id or previous.project_id != doc.project_id
            or current.project_id != doc.project_id or doc.entity_id != target.entity_id
            or previous.entity_id != current.entity_id or previous.name != current.name
            or not previous.content or not current.content
            or any(document_structure(row).get("status") == "removed" for row in (doc, target, previous, current))):
        return False
    if previous.id == current.id:
        return doc.name == target.name

    ignored = {"ordinal", "material_package_id", "identity_origin"}
    if previous.content.rstrip("\r\n") != current.content.rstrip("\r\n"):
        # Only the local-passage path may accept a different body. Its caller
        # separately requires a unique matching quote and unchanged neighbours.
        ignored.add("body_fingerprint")

    def scope(row):
        # Re-import may change source packaging and physical position. Keep
        # heading ancestry, applicability and every unknown field significant.
        return {k: v for k, v in row.metadata_json.items()
                if k not in ignored}

    return doc.name == target.name and scope(previous) == scope(current)


def same_chapter(doc, target, previous, current):
    return (same_scope(doc, target, previous, current)
            and previous.content.rstrip("\r\n") == current.content.rstrip("\r\n"))


def same_question_block(s, doc, target, previous, current, left, right):
    """A blocked graph rewrite need not invalidate an unrelated intact question.

    Both block indexes include only fully authorized question subtrees. A
    matching excerpt alone is insufficient, even for a single-child change.
    """
    def owner(blocks, sid):
        matches = [key for key, (ids, _) in blocks.items() if sid in ids]
        return matches[0] if len(matches) == 1 else None

    key = owner(left, previous.id)
    if (not key or previous.entity_id != current.entity_id
            or key != owner(right, current.id) or left[key][1] != right[key][1]):
        return False
    prior_ids, current_ids = left[key][0], right[key][0]
    if len(prior_ids) != len(current_ids):
        return False
    prior = {row.entity_id: row for rid in prior_ids if (row := s.get(Revision, rid))}
    latest = {row.entity_id: row for rid in current_ids if (row := s.get(Revision, rid))}
    return (len(prior) == len(prior_ids) and prior.keys() == latest.keys()
            and all(same_chapter(doc, target, row, latest[identity]) for identity, row in prior.items()))


def question_blocks(graphs, s, actor, pid, choices):
    """Cache authorized block membership for just one selection and principal."""
    from .business_graph_supplements import GraphSupplements
    from .graph_gap_migration import _blocks
    from .models import Entity
    from .service import DomainError

    # A single overview resolves many links against the identical selection.
    # Keep these authorized block maps local to this read and principal.
    facts = s.info.get("vks_graph_read_facts") if s is not None else None
    shared = facts.review_blocks if facts and facts.project == pid and s.info.get("vks_read_only") else None
    if shared and shared[:2] == (actor, pid) and shared[2] is choices:
        return shared[3]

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

    if facts and facts.project == pid and s.info.get("vks_read_only"):
        facts.review_blocks = actor, pid, choices, blocks
    return blocks


def equivalent_chapter(s, doc, target, previous, current, blocks):
    """Whole-chapter equality, including all authorized siblings for graph materials."""
    if not same_chapter(doc, target, previous, current):
        return False
    if graph_evidence(doc) or graph_evidence(target):
        return (blocks is not None and graph_evidence(doc) and graph_evidence(target)
                and same_question_block(s, doc, target, previous, current, blocks(doc.id), blocks(target.id)))
    return True


def aligned_sources(graphs, s, actor, pid, choices, visible, *, identical_only=False, changed=None, allowed_pairs=None,
                    fragments=None, selected_ids=None):
    """Prior visibility is required. Recheck scope, membership and visibility at the destination."""
    blocks = question_blocks(graphs, s, actor, pid, choices)
    from .document_references import _revisions_without_body

    requested = {str(rid) for ref in visible.values() for rid in (ref.document_revision_id, ref.section_revision_id)}
    if selected_ids is None:
        selected_ids = ({rid for _, rid in choices.for_revisions(requested)} if hasattr(choices, "for_revisions")
                        else set(choices.values()))
    deferred = requested - selected_ids
    if not deferred:
        return {}
    rows = _revisions_without_body(s, deferred)
    current_rows = _revisions_without_body(s, {choices[row.entity_id] for row in rows.values() if row.entity_id in choices})
    section_ids = {str(ref.section_revision_id) for ref in visible.values()}
    section_ids.update(choices[r.entity_id] for r in rows.values() if r.id in section_ids and r.entity_id in choices)
    graphs.reading.preload_document_bodies(s, (r for r in (*rows.values(), *current_rows.values())
                                               if r.project_id == pid and r.id in section_ids))
    # Keep the already loaded pairs together. One endpoint may still be
    # selected and therefore absent from both batches.
    loaded = rows | current_rows if s.info.get("vks_read_only") else {}

    def revision(rid):
        return loaded.get(rid) or s.get(Revision, rid)

    candidates = {}
    for key, ref in visible.items():
        did, sid = str(ref.document_revision_id), str(ref.section_revision_id)
        if did in selected_ids and sid in selected_ids:
            continue
        doc, section = revision(did), revision(sid)
        if not doc or not section:
            continue
        current_doc = choices.get(doc.entity_id)
        current_section = choices.get(section.entity_id)
        if not current_doc or not current_section or (allowed_pairs is not None and (current_doc, current_section) not in allowed_pairs):
            continue
        latest = revision(current_section)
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
        previous, current = (revision(str(item.section_revision_id)) for item in (old, ref))
        doc, target = (revision(str(item.document_revision_id)) for item in (old, ref))
        # Local paragraph equality cannot override changed applicability,
        # heading ancestry or a removed document. Both refs passed _evidence.
        if changed is not None:
            # Both endpoints are authorized members. This is a recheck signal,
            # never permission to use the prior quote as current evidence.
            changed.add(key)
        # Whole-chapter equality already checks scope. A partial passage
        # must independently establish that same scope before relocation.
        equivalent = equivalent_chapter(s, doc, target, previous, current, blocks)
        if not equivalent and (identical_only or not same_scope(doc, target, previous, current)
                               or graph_evidence(doc) or graph_evidence(target)):
            continue
        if equivalent or same_citation_context(
            previous, current, unique_passage(doc, previous, old.claim), unique_passage(target, current, old.claim),
        ):
            accepted[key] = ref
            if changed is not None:
                changed.discard(key)
        elif fragments is not None and not identical_only:
            from .graph_evolution_repairs import stable_fragments

            if parts := stable_fragments(doc, previous, target, current, old.claim):
                fragments[key] = parts
                accepted[key] = ref
    return accepted


def resolve_review_refs(graphs, s, actor, pid, choices, refs, *, changed=None, allowed_pairs=None):
    """Resolve stored review anchors against this workspace or this exact snapshot."""
    from .document_references import _revisions_without_body

    if not refs:
        return {}
    # Never bind two different physical inputs through a shared key.
    by_key = {}
    ambiguous = set()
    for ref in refs:
        if by_key.setdefault(ref.key, ref) != ref:
            ambiguous.add(ref.key)
    refs = [v for k, v in by_key.items() if k not in ambiguous]
    direct = graphs._evidence(s, actor, pid, choices, refs)
    if allowed_pairs is not None:
        direct = {k: ref for k, ref in direct.items()
                  if (str(ref.document_revision_id), str(ref.section_revision_id)) in allowed_pairs}
    missing = [ref for ref in refs if ref.key not in direct]
    if not missing:
        return direct
    ids = {str(r) for ref in missing for r in (ref.document_revision_id, ref.section_revision_id)}
    rows = _revisions_without_body(s, ids)
    visible = graphs.links._visible_rows(
        s, actor, pid, ((row.entity_id, row.id) for row in rows.values() if row.project_id == pid),
        types={"document", "section"}, metadata_only=True,
    )
    original = graphs._project_evidence(s, visible, missing)
    if not original:
        return direct
    return direct | aligned_sources(
        graphs, s, actor, pid, choices, original, identical_only=True, changed=changed, allowed_pairs=allowed_pairs,
    )


def needs_recheck(judgment, evidence, changed):
    """A readable replacement may explain a missing key, but never a hidden sibling."""
    if not judgment or not changed:
        return False
    missing = set(judgment["inputs"]).difference(evidence)
    return bool(missing) and missing <= changed


def required_inputs(record):
    from .graph_proofs import proof_keys, proof_map

    required = {k for proof in proof_map(record).values() for k in proof_keys(proof)}
    required.update(k for d in record.get("gap_judgments", {}).values() for k in d["inputs"])
    return required


def proof_evidence(graphs, s, actor, pid, choices, record, visible, *, selected_ids=None):
    """An unchanged section still belongs to the new document only after membership verification."""
    subset = {key: visible[key] for key in required_inputs(record) if key in visible}
    return visible | aligned_sources(
        graphs, s, actor, pid, choices, subset, identical_only=True, selected_ids=selected_ids,
    ) if subset else visible


def same_review_input(s, gap, key, old, new, pins, *, equivalent=None):
    """A physical graph rebase must not lose a decision made on that exact chapter."""
    if old is None or new is None or old.claim != new.claim:
        return False
    if old == new:
        return True
    pin = pins.get(anchor_key(gap, key))
    if pin:
        return new.model_dump(mode="json", exclude={"key"}) == {k: v for k, v in pin.items() if k != "key"}
    return equivalent(old, new) if equivalent else same_source_revision(s, old, new)


def same_source_revision(s, old, new, *, blocks=None):
    """Compare unpinned references after checking the literal claim."""
    doc, target = (s.get(Revision, str(ref.document_revision_id)) for ref in (old, new))
    previous, current = (s.get(Revision, str(ref.section_revision_id)) for ref in (old, new))
    return (equivalent_chapter(s, doc, target, previous, current, blocks)
            and previous.content_sha256 == old.content_sha256 and current.content_sha256 == new.content_sha256)


def write_equivalence(graphs, s, actor, pid, choices):
    """Cache only within this principal, transaction and destination selection."""
    blocks = question_blocks(graphs, s, actor, pid, choices)

    checked = {}

    def authorized(ref):
        did, sid = str(ref.document_revision_id), str(ref.section_revision_id)
        identity = did, sid, ref.content_sha256
        if identity in checked:
            return checked[identity]
        doc, section = s.get(Revision, did), s.get(Revision, sid)
        if not doc or not section or doc.project_id != pid or section.project_id != pid:
            return False
        visible = graphs.links._visible_rows(
            s, actor, pid, [(doc.entity_id, did), (section.entity_id, sid)],
            types={"document", "section"}, metadata_only=True,
        )
        checked[identity] = bool(graphs._project_evidence(s, visible, [ref]))
        return checked[identity]

    def equivalent(old, new):
        if old.claim != new.claim:
            return False
        for ref in (old, new):
            if not authorized(ref):
                return False
        for rid in (new.document_revision_id, new.section_revision_id):
            if choices.get(s.get(Revision, str(rid)).entity_id) != str(rid):
                return False
        return same_source_revision(s, old, new, blocks=blocks)

    return equivalent


def rebind_conflict(decision, moves):
    """Rebind both conflict witnesses only after their input equivalence was proved.

    A matching evidence key alone does not identify the historical source.
    Return a fresh decision or fail closed on ambiguous old bindings.
    """
    if not decision.get("conflict"):
        return decision
    result = {}
    for role in ("cited", "opposing"):
        source = decision["conflict"][role]
        key = source.get("evidence_key")
        if key not in moves:
            result[role] = source
            continue
        old, new, text = moves[key]
        if (key not in decision["inputs"] or source.get("document_revision_id") != old["document_revision_id"]
                or source.get("section_revision_id") != old["section_revision_id"]
                or not source["text"].strip() or source["text"] not in text):
            return None
        result[role] = {**source, "evidence_key": new["key"],
                        "document_revision_id": new["document_revision_id"],
                        "section_revision_id": new["section_revision_id"]}
    return {**decision, "conflict": result}
