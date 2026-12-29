"""Cross-version receipt pins. They never replace or mutate an original assessment."""

from .graph_proofs import proof_keys, proof_map
from .models import Entity, Revision
from .service import DomainError


def equivalent_ref(service, s, actor, pid, choices, ref):
    """Relocate only an entire unchanged chapter within the same logical document."""
    from .documents import DocumentService
    from .graph_material import graph_evidence
    from .graph_review_sources import equivalent_chapter, question_blocks

    if not (sid := ref.get("section_revision_id")) or ref.get("scope_relation") != "root":
        return ref
    did = ref["document_revision_id"]
    old = s.get(Revision, sid)
    if not old or old.project_id != pid:
        return ref
    new_doc = choices.get(ref["document_id"])
    new_section = choices.get(old.entity_id)
    if not new_doc or not new_section or (new_doc, new_section) == (did, sid):
        return ref
    doc, target, chapter = (s.get(Revision, rid) for rid in (did, new_doc, new_section))
    if not all(service._visible_revision(s, actor, pid, row) for row in (doc, target, old, chapter)):
        return ref
    if (doc.entity_id != ref["document_id"] or doc.name != target.name
            or any(row.metadata_json.get("status") == "removed" for row in (doc, target, old, chapter))
            or old.semantic_content_sha256 != ref["content_sha256"]
            or chapter.semantic_content_sha256 != ref["content_sha256"]):
        return ref
    blocks = None
    if graph_evidence(doc) or graph_evidence(target):
        from .business_graphs import BusinessGraphService

        blocks = question_blocks(BusinessGraphService(service), s, actor, pid, choices)
    if not equivalent_chapter(s, doc, target, old, chapter, blocks):
        return ref
    entity = s.get(Entity, doc.entity_id)
    if sid not in DocumentService.section_members(s, entity, doc, {sid}):
        return ref
    # The caller still validates selection, membership, quote offsets, content,
    # composite fingerprint and authorization on the replacement.
    return dict(ref, document_revision_id=new_doc, section_revision_id=new_section)


def _append_only(old, new, extra):
    """Remove only annotations bound to the newly added citations for comparison."""
    if isinstance(new, list):
        return (isinstance(old, list) and len(old) == len(new)
                and all(_append_only(a, b, extra) for a, b in zip(old, new, strict=True)))
    if not isinstance(new, dict) or not isinstance(old, dict):
        return old == new
    if "knowledge" in new:
        new = {**new, "knowledge": [note for note in new["knowledge"] if note.get("evidence_key") not in extra]}
    return old.keys() == new.keys() and all(_append_only(old[k], new[k], extra) for k in old)


def carry_receipts(s, before, after, previous, selection, index, *, equivalent=None):
    """Follow only a continuous identity with unchanged assertion and full proof set."""
    from collections import Counter

    from .business_graph_generation import review_contexts, track_gaps
    from .graph_review_sources import same_review_input

    pins = review_pins(index, previous).get("assessment_pins", {})
    keep = {}
    if (not pins or before.menu.package_key != after.menu.package_key
            or before.menu.page_ref != after.menu.page_ref):
        return
    previous_ids = track_gaps(before, before, previous)
    old_counts = Counter(previous_ids.values())
    new_counts = Counter(selection["gap_ids"].values())
    old, new = review_contexts(before), review_contexts(after)
    prior, current = proof_map(previous), proof_map(selection)
    left, right = ({e.key: e for e in graph.evidence} for graph in (before, after))
    for key, pin in pins.items():
        identity = selection["gap_ids"].get(key)
        if (key not in old or key not in new or not identity or identity != previous_ids.get(key)
                or old_counts[identity] != 1 or new_counts[identity] != 1
                or key in previous.get("gap_invalidations", {}) or key in selection.get("gap_invalidations", {})
                or prior.get(key) != current.get(key)
                or key in selection.get("gap_judgments", {})):
            continue
        inputs = set(old[key][1]) | set(proof_keys(prior.get(key)))
        if inputs and all(same_review_input(s, key, k, left.get(k), right.get(k), {}, equivalent=equivalent) for k in inputs):
            if old[key] == new[key]:
                keep[key] = pin
            elif (set(old[key][1]) < set(new[key][1])
                  and _append_only(old[key][0], new[key][0], set(new[key][1]) - set(old[key][1]))):
                # An expanded step can retain provenance, never authority.
                # All old references and the complete proof were checked above.
                keep[key] = dict(pin, validity="stale", expanded_inputs=True,
                                 stale_reasons=list(dict.fromkeys([*pin.get("stale_reasons", ()), "review_inputs_expanded"])))
    return keep


def _latest_pin(s, pid, graph, gap, pin, *, exclude_release=None):
    from sqlalchemy import select

    from .knowledge_assessments import ASSESSMENT_KIND
    from .models import Artifact

    graph_key = Artifact.metadata_json["graph_key"].as_string()
    gap_key = Artifact.metadata_json["gap_key"].as_string()
    query = select(Artifact.id, Artifact.created_at, Artifact.snapshot_id, graph_key, gap_key).where(
        Artifact.project_id == pid, Artifact.kind == ASSESSMENT_KIND,
    ).order_by(Artifact.created_at.desc())
    if s.info.get("vks_read_only"):
        # Batch barriers for a single immutable read snapshot. Never reuse this
        # view in a writer or across requests.
        cache = s.info.setdefault("vks_latest_receipt_barriers", {})
        if pid not in cache:
            newest = {}
            for row in s.execute(query):
                pair = row[3], row[4]
                if pair not in newest:
                    newest[pair] = row
                elif newest[pair] and newest[pair].created_at == row.created_at:
                    newest[pair] = None
            cache[pid] = newest
        latest = cache[pid].get((graph, gap))
    else:
        rows = s.execute(query.where(graph_key == graph, gap_key == gap).limit(2)).all()
        latest = rows[0] if rows and (len(rows) == 1 or rows[0].created_at != rows[1].created_at) else None
    return bool(latest and latest.id == pin.get("assessment_id") and latest.snapshot_id != exclude_release)


def _context_reference(graphs, s, actor, pid, choices, old, new, used):
    """Non-cited context may explain a stale negative. Never treat this as proof equivalence."""
    from .graph_material import graph_evidence
    from .graph_review_sources import same_scope

    if not old.claim.strip() or old.claim != new.claim:
        return False
    refs = (old, new)
    ids = [(str(e.document_revision_id), str(e.section_revision_id)) for e in refs]
    rows = [s.get(Revision, rid) for pair in ids for rid in pair]
    if any(not r or r.project_id != pid for r in rows):
        return False
    doc, section, target, current = rows
    if (not same_scope(doc, target, section, current)
            or choices.get(target.entity_id) != target.id or choices.get(current.entity_id) != current.id
            or section.content.count(old.claim) != 1 or current.content.count(new.claim) != 1):
        return False
    # Even an older physical version of a cited chapter excludes this path.
    if any(ref["document_id"] == doc.entity_id for ref in used):
        return False
    visible = graphs.links._visible_rows(
        s, actor, pid, [(r.entity_id, r.id) for r in rows], types={"document", "section"}, metadata_only=True,
    )
    if not all(graphs._project_evidence(s, visible, [ref]) for ref in refs):
        return False
    if graph_evidence(doc) or graph_evidence(target):
        from .business_graph_supplements import parse_gap, parse_manifest

        # Only the exact directory header of the same material qualifies.
        # Never use a question or one of its children as a navigation link.
        return bool(graph_evidence(doc) and graph_evidence(target) and section.content == current.content
                    and doc.metadata_json.get("section_revision_ids", [])[:1] == [section.id]
                    and target.metadata_json.get("section_revision_ids", [])[:1] == [current.id]
                    and parse_manifest(section.content) and not parse_gap(section.content))
    return True


def _original_inputs(service, s, actor, pid, saved, selected):
    """Check immutable excerpts, including context, without asking for current revisions."""
    from .documents import DocumentService

    for ref, quotes in zip(saved["used_evidence"], selected, strict=True):
        doc = s.get(Revision, ref["document_revision_id"])
        entity = s.get(Entity, ref["document_id"])
        if (not entity or entity.type != "document" or entity.project_id != pid or doc.entity_id != entity.id
                or ref.get("document_key", entity.stable_key) != entity.stable_key):
            return False
        if sid := ref.get("section_revision_id"):
            if sid not in DocumentService.section_members(s, entity, doc, {sid}):
                return False
            source = s.get(Revision, sid)
            if s.get(Entity, source.entity_id).stable_key != ref["section_key"]:
                return False
        else:
            source = doc
            sections = DocumentService._sections(s, entity, doc)
            if not sections or not all(service._visible_revision(s, actor, pid, row) for row in sections):
                return False
        # _selected_quotes validated the item identity, span format and quote binding.
        span = ref.get("source_span")
        if (not span or not source.content or source.semantic_content_sha256 != ref["content_sha256"]
                or span["end"] > len(source.content) or source.content[span["start"]:span["end"]] != ref.get("quote")
                or any(source.content.count(q) != 1 for q in quotes)):
            return False
    return True


def _historical_receipt(service, s, actor, pid, prior, key, identity, pin):
    """Bind an independent assessment to its original subject, evidence and ordered inputs."""
    from .assessment_diagnostics import _selected_quotes
    from .knowledge_assessments import (
        _authorize_receipt_inputs,
        _input_fingerprint,
        _question_fingerprint,
        _receipt_question,
        _stored_receipt,
    )

    saved = _stored_receipt(service, s, actor, pid, pin["assessment_id"])
    receipt = saved["receipt"]
    if (saved["graph_release_id"] != prior["release_id"]
            or receipt["subject"] != {"graph_key": prior["graph_key"], "gap_key": key}
            or receipt["answerability"] not in {"answerable", "insufficient"} or not saved["used_evidence"]):
        return None
    _authorize_receipt_inputs(service, s, actor, pid, saved)
    original, supporting = _receipt_question(service, s, actor, pid, saved)
    selected = _selected_quotes(saved)
    if (original.gap_id != identity or original.key != key or selected is None
            or saved["supporting"] != supporting or saved["question"] != _question_fingerprint(original, supporting)
            or receipt.get("input_fingerprint") != _input_fingerprint(
                saved["question"], saved["used_evidence"], receipt["evaluator_version"],
                receipt.get("model_config_fingerprint"))):
        return None
    try:
        return saved if _original_inputs(service, s, actor, pid, saved, selected) else None
    except DomainError as error:
        if error.code == "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
            return None
        raise


def _stale_reference(graphs, s, actor, pid, choices, before, after, prior, record, key, pin, equivalent):
    """Link an already stale insufficient receipt on the exact parent, without accepting any proof."""
    from .business_graph_generation import review_contexts
    from .business_graphs import graph_gap_key
    from .graph_review_sources import same_review_input

    if (pin.get("validity") != "stale" or pin.get("expanded_inputs") or pin.get("history_only")
            or not pin.get("assessment_id") or before.menu != after.menu or before.title != after.title
            or before.default_scenario_key != after.default_scenario_key or before.graph_key != after.graph_key
            or any(key in proof_map(r) or key in r.get("gap_judgments", {}) or key in r.get("gap_invalidations", {})
                   or r.get("gap_reviews", {}).get(key) != "proof_changed" for r in (prior, record))):
        return False
    graph = before.graph_key
    previous = [g for g in before.gaps if graph_gap_key(graph, g) == key]
    active = [g for g in after.gaps if graph_gap_key(graph, g) == key]
    if len(previous) != 1 or previous != active or not previous[0].evidence_keys:
        return False
    scope = review_contexts(before).get(key)
    if not scope or scope != review_contexts(after).get(key):
        return False
    saved = _historical_receipt(graphs.links.service, s, actor, pid, prior, key, prior["gap_ids"][key], pin)
    if not saved or saved["receipt"]["answerability"] != "insufficient":
        return False
    left, right = ({e.key: e for e in graph.evidence} for graph in (before, after))
    changed = False
    for name in set(scope[1]) | set(previous[0].evidence_keys):
        if name not in left or name not in right:
            return False
        if same_review_input(s, key, name, left[name], right[name], {}, equivalent=equivalent):
            continue
        if name in previous[0].evidence_keys or not _context_reference(
            graphs, s, actor, pid, choices, left[name], right[name], saved["used_evidence"],
        ):
            return False
        changed = True
    return changed


def changed_proof_history(graphs, s, actor, pid, before, after, prior, record, index, equivalent):
    """A superseded proof may retain a receipt ID, never its authority or closure."""
    from .business_graph_generation import review_contexts
    from .graph_review_identity import review_selection
    from .graph_review_sources import same_review_input
    from .versioning.graphs import graph_origin

    graph = before.graph_key
    proofs = proof_map(prior)
    pins = review_pins(index, prior).get("assessment_pins", {})
    candidates = [k for k in (proofs.keys() & pins.keys()) - proof_map(record).keys()
                  if record.get("gap_reviews", {}).get(k) == "proof_changed"
                  and pins[k].get("validity") == "stale" and not pins[k].get("expanded_inputs")
                  and not pins[k].get("history_only") and not prior.get("gap_reviews", {}).get(k)
                  and not any(k in row.get(field, {}) for row in (prior, record)
                              for field in ("gap_invalidations", "gap_judgments"))]
    if (not candidates or not record.get("previous_graph_ref") or graph != after.graph_key
            or before.title != after.title or before.default_scenario_key != after.default_scenario_key
            or before.menu.package_key != after.menu.package_key or before.menu.label != after.menu.label):
        return {}
    service = graphs.links.service
    # Old immutable selections may predate explicit IDs. Use the normal identity
    # resolver, including its deleted/recreated question and collision barriers.
    try:
        ids = review_selection(service, s, pid, prior)["gap_ids"]
        pages = []
        versions = []
        for g, row in ((before, prior), (after, record)):
            if row["graph_key"] != graph or row["project_id"] != pid or str(g.release_id) != row["release_id"]:
                return {}
            _, _, choices = graph_origin(graphs, s, actor, pid, row["release_id"], by_entity=True)
            available = list(graphs.previews._html_pages(s, actor, pid, choices, package_key=str(g.menu.package_key)))
            matches = [p for p in available if p.page["page_ref"] == g.menu.page_ref]
            if len(matches) != 1 or sum(graphs._same_menu_slot(p, matches[0]) for p in available) != 1:
                return {}
            pages.append(matches[0])
            versions.append(choices)
        if not graphs._same_menu_slot(*pages):
            return {}
    except DomainError as error:
        if error.status in (403, 404) or error.code in {"VKS_CONTENT_PRUNED", "VKS_STATE_CONFLICT"}:
            return {}
        raise

    old, new = review_contexts(before), review_contexts(after)
    left, right = ({e.key: e for e in g.evidence} for g in (before, after))
    active = record.get("gap_ids", {})
    result = {}
    for k in candidates:
        identity = ids.get(k)
        if (not identity or active.get(k) != identity or list(active.values()).count(identity) != 1
                or k not in old or k not in new or old[k][0] != new[k][0]
                or not set(old[k][1]).issubset(new[k][1])
                or not _latest_pin(s, pid, graph, k, pins[k], exclude_release=record["release_id"])):
            continue
        try:
            members = set(proof_keys(proofs[k]))
            if not members or not all(same_review_input(
                s, k, name, left.get(name), right.get(name), {}, equivalent=equivalent,
            ) for name in members):
                continue
            visible = True
            for refs, scope, choices in zip((left, right), (old[k], new[k]), versions, strict=True):
                names = members.union(scope[1])
                if not names <= refs.keys() or not names <= graphs._evidence(
                    s, actor, pid, choices, [refs[n] for n in names],
                ).keys():
                    visible = False
                    break
            if not visible:
                continue
            # The retired automatic proof and the independent assessment may
            # disagree. Keep the latter's actual verdict strictly historical.
            if not _historical_receipt(service, s, actor, pid, prior, k, identity, pins[k]):
                continue
            result[k] = dict(pins[k], history_only=True, validity="stale", stale_reasons=list(dict.fromkeys([
                *pins[k].get("stale_reasons", ()), "evidence_changed", "history_only",
            ])))
        except DomainError as error:
            if error.status not in (403, 404) and error.code != "VKS_CONTENT_PRUNED":
                raise
    return result


def predecessor_pins(service, s, actor, pid, record, graph=None, *, include_changed_proofs=True):
    """Recover only from the exact parent in the named source snapshot, for live reads."""
    from .versioning.graphs import graph_read_root, graph_revision
    from .versioning.service import VersionService
    from .versioning.state_tree import StateTree

    ref = record.get("previous_graph_ref")
    if not ref or not record.get("gap_ids"):
        return {}
    from collections import Counter

    key, rid = record["graph_key"], record["release_id"]
    versions = VersionService(service)
    try:
        versions.authorize_read_scope(s, actor, pid, rid)
        versions._named(s, pid, rid)
        root = graph_read_root(s, pid, rid, None)
        tree = StateTree.for_read(service.objects, s)
        if not root or tree.find(pid, root, "graphs", key) != ref:
            return {}
        index = review_index(tree, pid, root)
        if key not in index:
            return {}
        prior = tree.record(ref)
        if prior.get("graph_key") != key or prior.get("project_id") != pid:
            return {}
        if not prior.get("gap_ids") and not proof_map(record) and not (
            proof_map(prior).keys() & record.get("gap_reviews", {}).keys()
        ):
            return {}
        from .graph_gap_materials import composed

        before = composed(graph_revision(service, s, pid, prior).graph, prior)
        after = (composed(graph_revision(service, s, pid, record).graph, record)
                 if record.get("gap_materials") or graph is None else graph)
        from .business_graphs import BusinessGraphService
        from .graph_review_sources import write_equivalence
        from .versioning.graphs import graph_origin

        graphs = BusinessGraphService(service)
        _, _, choices = graph_origin(graphs, s, actor, pid, rid, by_entity=True)
        equivalent = write_equivalence(graphs, s, actor, pid, choices)
        pins = {}
        if prior.get("gap_ids") or proof_map(record):
            pins = carry_receipts(s, before, after, prior, record, index, equivalent=equivalent) or {}
        if prior.get("gap_ids"):
            # Only bridge an exact, continuous identity. A hidden newer receipt
            # is still a barrier to falling back to a readable older verdict.
            previous = Counter(prior["gap_ids"].values())
            active = Counter(record["gap_ids"].values())
            for k, pin in review_pins(index, prior).get("assessment_pins", {}).items():
                identity = prior["gap_ids"].get(k)
                if (k in pins or pin.get("validity") != "stale" or not identity or identity != record["gap_ids"].get(k)
                        or previous[identity] != 1 or active[identity] != 1
                        or not _latest_pin(s, pid, key, k, pin, exclude_release=rid)):
                    continue
                try:
                    if _stale_reference(graphs, s, actor, pid, choices, before, after, prior, record, k, pin, equivalent):
                        pins[k] = pin
                except DomainError as error:
                    if error.status not in (403, 404) and error.code != "VKS_CONTENT_PRUNED":
                        raise
            pins = {k: pin for k, pin in pins.items()
                    if prior["gap_ids"].get(k) == record["gap_ids"].get(k)
                    and previous[prior["gap_ids"][k]] == active[record["gap_ids"][k]] == 1
                    and k not in prior.get("gap_invalidations", {})
                    and k not in record.get("gap_invalidations", {})
                    and k not in prior.get("gap_judgments", {})
                    and not pin.get("expanded_inputs")
                    and _latest_pin(s, pid, key, k, pin)}
        if include_changed_proofs:
            pins.update(changed_proof_history(graphs, s, actor, pid, before, after, prior, record, index, equivalent))
        # A previously disconnected receipt is historical evidence only.
        return {k: dict(pin, history_only=True, validity="stale") for k, pin in pins.items()}
    except DomainError as error:
        if error.status in (403, 404) or error.code == "VKS_CONTENT_PRUNED":
            return {}
        raise


def pinned_receipt(service, s, actor, pid, graph, gap, pin, *, frozen, mappings=None, reasons=None):
    from .knowledge_assessments import _authorize_receipt_inputs, _project_receipt, _stored_receipt

    try:
        rid = pin["assessment_id"]
        subject = {"graph_key": graph, "gap_key": gap}
        if not frozen:
            if not _latest_pin(s, pid, graph, gap, pin):
                return None
            mapped = [] if mappings is not None else None
            result = _project_receipt(service, s, actor, pid, rid, mapped=mapped, reasons=reasons)
            if mappings is not None:
                mappings[rid] = mapped
            if result["subject"] != subject:
                return None
            if pin.get("expanded_inputs") or pin.get("history_only"):
                # Older snapshots overloaded expanded_inputs for disconnected history.
                # Never infer a textual change from that flag or grant fresh authority.
                result = dict(result, validity="stale")
                if reasons is not None:
                    flags = reasons.setdefault(rid, [])
                    expanded = "review_inputs_expanded" in pin.get("stale_reasons", ())
                    if pin.get("history_only") and "evidence_changed" in pin.get("stale_reasons", ()) and "evidence_changed" not in flags:
                        flags.append("evidence_changed")
                    if expanded and "review_inputs_expanded" not in flags:
                        flags.append("review_inputs_expanded")
                    if (pin.get("history_only") or not expanded) and "history_only" not in flags:
                        flags.append("history_only")
            return result
        record = _stored_receipt(service, s, actor, pid, rid)
        receipt = record["receipt"]
        if receipt["subject"] != subject:
            return None
        # Freeze freshness, never authority. No live model or workspace freshness
        # checks here: the saved version must not drift with later edits.
        from .versioning.service import VersionService

        versions = VersionService(service)
        versions.authorize_read_scope(s, actor, pid, record["graph_release_id"])
        versions._named(s, pid, record["graph_release_id"])
        _authorize_receipt_inputs(service, s, actor, pid, record)
        if not all(service._visible_revision(s, actor, pid, s.get(Revision, key))
                   for pair in pin.get("mapped_revisions", ()) for key in pair[2:]):
            return None
        # Old frozen pins may only contain the provenance flag. A stale
        # association can never be promoted by a contradictory cached status.
        historical = pin.get("history_only") or pin.get("expanded_inputs")
        return dict(receipt, validity="stale" if historical else pin["validity"])
    except DomainError as error:
        if error.status not in (403, 404):
            raise
        return None


def history_links(service, s, actor, pid, record, index, graph=None, *, exclude=()):
    """Revalidate the same historical association shown by a live read, without promoting it."""
    key = record["graph_key"]
    current = review_pins(index, record)
    if key in index and not current:
        return {}
    blocked = (set(current.get("assessment_pins", {})) | set(record.get("gap_judgments", {}))
               | set(record.get("gap_invalidations", {})) | set(exclude))
    if not record.get("previous_graph_ref") or not record.get("gap_ids", {}).keys() - blocked:
        return {}
    links = {}
    # A changed proof is an audit trail. Project it on reads and carry it on
    # explicit publication, never create a startup commit just to display it.
    recovered = predecessor_pins(service, s, actor, pid, record, graph, include_changed_proofs=graph is not None)
    for gap, pin in recovered.items():
        if gap in blocked or not _latest_pin(s, pid, key, gap, pin, exclude_release=record["release_id"]):
            continue
        mappings, reasons = {}, {}
        receipt = pinned_receipt(service, s, actor, pid, key, gap, pin, frozen=False,
                                 mappings=mappings, reasons=reasons)
        if not receipt:
            continue
        rid = pin["assessment_id"]
        links[gap] = dict(pin, history_only=True, validity="stale", mapped_revisions=mappings[rid],
                          stale_reasons=list(dict.fromkeys([*pin.get("stale_reasons", ()),
                                                           *reasons.get(rid, ()), "history_only"])))
    return links


def with_history(index, record, links):
    current = review_pins(index, record)
    return {record["graph_key"]: {"revision_id": record["revision_id"],
                                  "assessment_pins": {**links, **current.get("assessment_pins", {})},
                                  "citation_pins": current.get("citation_pins", {})}}


def scoped_assessments(service, s, actor, pid, subjects, *, aid=None, release_id=None):
    """Use the same immutable links in maintenance and the graph overview."""
    from .business_graphs import BusinessGraphService
    from .knowledge_assessments import latest_assessments

    subjects = list(subjects)
    if not subjects:
        return {}
    selection = BusinessGraphService(service)._selected_graphs(s, actor, pid, release_id, aid)
    if not selection:
        return latest_assessments(service, s, actor, pid, subjects)
    tree, root = selection
    index = review_index(tree, pid, root)
    refs = tree.find_many(pid, root, "graphs", {key for _, key, _ in subjects})
    records = tree.record_values(ref for ref in refs.values() if ref)
    # The maintenance view must respect the same decision precedence as the gap panel.
    subjects = [subject for subject in subjects
                if subject[2] not in records.get(refs.get(subject[1]), {}).get("gap_judgments", {})]
    active = {key for key in subjects if refs.get(key[1])}
    found = {} if release_id else latest_assessments(service, s, actor, pid, subjects, active=active)
    for subject in subjects:
        rid, graph, gap = subject
        record = records.get(refs.get(graph))
        if not record or subject in found or (not release_id and record["release_id"] != rid):
            continue
        pin = review_pins(index, record).get("assessment_pins", {}).get(gap)
        if not pin and not release_id:
            pin = predecessor_pins(service, s, actor, pid, record).get(gap)
        if pin and (result := pinned_receipt(service, s, actor, pid, graph, gap, pin, frozen=bool(release_id))):
            found[subject] = result
    return found


def review_index(tree, pid, root):
    from .versioning.graphs import GRAPH_WORKSPACE

    ref = tree.find(pid, root, "workspace", GRAPH_WORKSPACE)
    return tree.record(ref).get("review_pins", {}) if ref else {}


def review_pins(index, record):
    entry = index.get(record["graph_key"], {})
    return entry if entry.get("revision_id") == record["revision_id"] else {}


def update_index(tree, pid, root, updates, entries, *, origins=None):
    """Keep local assessment provenance separate from portable graph replay packets."""
    from .versioning.graphs import GRAPH_WORKSPACE

    marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
    index = dict(marker.get("review_pins", {}))
    for key, entry in entries.items():
        if entry.get("assessment_pins") or entry.get("citation_pins"):
            index[key] = entry
        else:
            index.pop(key, None)
    if not origins and index == marker.get("review_pins", {}):
        return
    updated = dict(marker, review_pins=index)
    if origins:
        sources = dict(marker.get("review_origins", {}))
        for graph, changes in origins.items():
            sources[graph] = {**sources.get(graph, {}), **changes}
        updated["review_origins"] = sources
    if not index:
        updated.pop("review_pins")
    dependencies = [marker["gap_state_ref"]] if marker.get("gap_state_ref") else []
    updates["workspace"] = {GRAPH_WORKSPACE: tree.put_record(updated, dependencies=dependencies)}
