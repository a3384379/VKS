"""One business decision for live, restored and newly submitted graph evidence."""

from .graph_gap_rules import rejection
from .graph_proofs import compact, proof_keys, proof_map
from .graph_review_citations import CitationIndex, ReplyRejected, bound_quotes, proof_passages, quote_positions
from .graph_review_sources import anchor_key
from .graph_review_supplements import context_chapters
from .models import Revision


def validate_answer(item, quotes, menu, resolved, *, diagnostics, conflicts=None):
    """Use the quoted occurrences, their entire authorized chapters and the actual missing requirements."""
    positions = quote_positions(item, resolved) if resolved is not None else None
    return rejection(item["question"], quotes, target={**item["target"], "menu": menu},
                     missing=item["missing"], passages=proof_passages(item), conflicts=conflicts,
                     diagnostics=diagnostics, quote_positions=positions)


def cited_item(s, gap, context, index, linked, context_only):
    """Chapter restrictions must survive a duplicate binding or a different focus id."""
    associated = {(str(c.document_revision_id), str(c.section_revision_id)) for c, _ in linked}
    associated.difference_update(context_only)
    pairs = dict.fromkeys(index.revisions.values())
    if len(pairs) != len(index.excerpts):
        return None
    restricted = context_chapters(s, pairs, associated)
    item = {"question": gap.question, "target": context, "missing": gap.missing_evidence,
            "excerpts": index.excerpts, "focus": index.focus}
    if restricted:
        item["context_only"] = restricted
    return item


def _review_keys(proofs, judgments):
    return proofs.keys() | {key for key, item in judgments.items() if item.get("answerability") == "answerable"}


def review_input_keys(graph, record):
    """Include the surrounding rules of older proofs in the read-only batch.

    These are raw prefetch candidates only. The visible graph, selected
    revisions and live policy checks still determine the actual inputs.
    """
    from .business_graphs import graph_gap_key
    from .graph_gap_context import ReviewContext
    from .graph_review_sources import required_inputs

    required = required_inputs(record)
    wanted = _review_keys(proof_map(record), record.get("gap_judgments", {}))
    if wanted:
        paths = ReviewContext(graph)
        for gap in graph.gaps:
            if graph_gap_key(graph.graph_key, gap) in wanted:
                required.update(paths.scope(gap)[1])
    return required


def live_checks(graphs, s, actor, pid, graph, record, choices, evidence, gaps, *, allowed_pairs=None, diagnostics=None,
                lookup=None, materials=None, collect=False, selected_ids=None):
    """Recheck only visible claims against the selected revisions. Never promote a historical claim.

    Read-only callers need neither model credentials nor edit permission. A pinned snapshot uses
    its frozen statuses and never calls this function. No review or recovery writes happen here.
    """
    from .business_graphs import graph_gap_key
    from .graph_gap_context import ReviewContext
    from .graph_review_sources import aligned_sources
    from .graph_review_supplements import linked_materials
    from .service import DomainError

    proofs = proof_map(record)
    judgments = record.get("gap_judgments", {})
    keys = _review_keys(proofs, judgments)
    wanted = {g.key: g for g in gaps if g.key in keys}
    if not wanted:
        return {}
    questions = {graph_gap_key(graph.graph_key, g): g for g in graph.gaps}
    if not wanted.keys() <= questions.keys():
        raise DomainError("VKS_OBJECT_CORRUPT", "核实问题与当前图谱无法对应", 409)
    paths = ReviewContext(graph)
    scopes = {k: paths.scope(questions[k]) for k in wanted}
    # Keep only the permission-filtered references needed by this projection.
    # Batch hydration also prevents per-chapter queries on progress outlines.
    names = {n for k in wanted for n in (*scopes[k][1], *proof_keys(proofs.get(k)),
                                          *judgments.get(k, {}).get("inputs", ()))}
    # A legacy proof lists only the members, not the surrounding rule inputs.
    # Resolve the latter against this selection before indexing: two revisions
    # of one document can share a section, but never two permission scopes.
    # The overview already enumerated this exact selection once for all modules.
    selected = selected_ids if selected_ids is not None else set(choices.values())
    previous = {name: evidence[name] for k in wanted if k not in judgments
                for name in scopes[k][1] if name in evidence and (
                    str(evidence[name].document_revision_id) not in selected
                    or str(evidence[name].section_revision_id) not in selected)}
    unresolved_inputs = set()
    if previous:
        aligned = aligned_sources(graphs, s, actor, pid, choices, previous,
                                  identical_only=True, allowed_pairs=allowed_pairs, selected_ids=selected)
        unresolved_inputs = previous.keys() - aligned.keys()
        evidence = evidence | aligned
    refs = [evidence[name] for name in names if name in evidence]
    graphs.reading.revision_rows(s, {str(r.document_revision_id) for r in refs}, metadata_only=True)
    chapters = graphs.reading.revision_rows(s, {str(r.section_revision_id) for r in refs})
    graphs.reading.preload_document_bodies(s, chapters)
    # Only the two read-only overview paths provide an exact workspace
    # handoff. Recheck visible inputs even within that version. The judgment,
    # optional annotation policy and verbatim quote checks always run below.
    identity = None
    if materials is not None:
        from .service import canonical, sha

        identity = sha(canonical([record["payload_hash"], sorted(wanted),
                                  [(k, ref.model_dump(mode="json")) for k, ref in evidence.items()]]))
    associated = {}
    try:
        if not collect and identity and identity in materials:
            linked, associated = materials[identity]
            blocked, unresolved = set(), set()
        else:
            linked, blocked, unresolved = linked_materials(
                graphs, s, actor, pid, graph, set(wanted), choices, None, record, evidence,
                source_context=associated, lookup=lookup,
            )
            if (collect and identity and not blocked and not unresolved and len(materials) < 100
                    and sum(len(v) for v in associated.values()) <= 64
                    and sum(256 + len(text) for rows in linked.values() for _, text in rows) <= 8192):
                materials[identity] = dict(linked), associated
    except DomainError as error:
        if error.code != "VKS_DEPENDENCY_UNAVAILABLE":
            raise
        return dict.fromkeys(wanted, "source_unproven")
    failures = {}
    for key, gap in wanted.items():
        if key in blocked or key in unresolved:
            failures[key] = "source_unproven"
            continue
        if allowed_pairs is not None and any(
            (str(c.document_revision_id), str(c.section_revision_id)) not in allowed_pairs
            for c, _ in linked.get(key, ())
        ):
            failures[key] = "source_unproven"
            continue
        question = questions[key]
        target, inputs = scopes[key]
        if key not in judgments and unresolved_inputs.intersection(inputs):
            failures[key] = "graph_inputs_changed"
            continue
        if hasattr(gap, "target_kind"):
            target["target_kind"] = gap.target_kind
        details = {}
        reason = _check(s, pid, key, question, target, inputs, graph, evidence, judgments.get(key),
                        proofs.get(key), linked.get(key, ()), associated.get(key, ()), details=details)
        if reason:
            failures[key] = reason
            if diagnostics is not None and details:
                diagnostics[graph.graph_key, key] = {n: details[n] for n in (
                    "missing_checks", "missing_scope_requirements", "missing_scope_indexes",
                ) if n in details}
    return failures


def _check(s, pid, key, gap, target, inputs, graph, evidence, judgment, proof, linked, context_only, *, details):
    """Reconstruct only the original bindings. Extra passages cannot repair an old answer."""
    from .graph_gap_context import inherited_observations
    from .graph_review_policy import annotation_exclusion, contains_excluded, optional_annotations, prune_annotations

    restricted = []
    members = list(proof_keys(proof))
    if judgment:
        if judgment["answerability"] != "answerable":
            return None
        if not judgment.get("members") or not judgment.get("quotes"):
            return "missing_answer"
        if not judgment.get("supplements") and compact(judgment["members"]) != proof:
            return "proof_mismatch"
        names = judgment["inputs"]
        required = set(gap.evidence_keys) | set(judgment["members"])
        optional = optional_annotations(target, required)
        absent = set(inputs) - set(names)
        ignored = set()
        for name in absent.intersection(optional):
            ref = evidence.get(name)
            if not ref:
                return "source_unproven"
            doc, section = (s.get(Revision, str(rid)) for rid in (ref.document_revision_id, ref.section_revision_id))
            # No model credentials on reads. Only a mandatory denial, valid
            # even with source access, can explain a policy-based omission.
            exclusion = annotation_exclusion(s, pid, doc, section, ref, optional, target, allow_source=True,
                                              independent=gap.evidence_keys or linked)
            if exclusion == "blocked":
                return "source_unproven"
            if exclusion:
                ignored.add(name)
                if exclusion == "restricted":
                    restricted.append(ref.claim)
        if not required.issubset(names) or not inherited_observations(graph, gap, target, absent - ignored, evidence):
            return "graph_inputs_changed"
        prune_annotations(target, absent)
    else:
        names = list(dict.fromkeys((*inputs, *members)))
    if not names or len(names) != len(set(names)) or any(k not in evidence for k in names):
        return "source_unproven"
    legacy = not judgment
    if legacy:
        judgment = {"members": members, "quotes": [evidence[k].claim for k in members], "reason": "图谱原始依据"}
    pins = {p["key"] for p in judgment.get("supplements", ())}
    aliases = {anchor_key(key, name): name for name in inputs} if pins else {}
    chapters = {(str(c.document_revision_id), str(c.section_revision_id)): text for c, text in linked}
    index = CitationIndex()
    # A pin can also be an ordinary moved source with a descriptive label.
    # Preserve only the exclusions proven when preparing this decision.
    contextual = set(judgment.get("context_only", ()))
    if contextual.difference(names) or contextual.intersection(members):
        return "proof_mismatch"
    for name in names:
        ref = evidence[name]
        # A current review pin replaces the physical chapter for both names.
        alias = anchor_key(key, name) if pins and name not in pins else None
        if alias in pins:
            ref = evidence[alias]
        pair = str(ref.document_revision_id), str(ref.section_revision_id)
        section = s.get(Revision, pair[1])
        if not section or not section.content:
            return "source_unproven"
        text = section.content
        if name in pins and name not in aliases:
            if pair not in chapters:
                return "source_unproven"
            text = chapters[pair]
        # A legacy proof stores the complete selected claim rather than a
        # model-generated excerpt. Apply the existing whole-focus contract.
        focus = (legacy and name in members) or (aliases.get(name, name) in gap.evidence_keys and alias not in pins)
        index.add(name, pair[1], text, original=section.content, document=pair[0],
                  claim=ref.claim if focus else None)
    if restricted and (not index.excerpts or contains_excluded(
        [target, index.excerpts, gap.question, gap.missing_evidence], restricted,
    )):
        return "source_unproven"
    item = cited_item(s, gap, target, index, linked, context_only)
    if item is None:
        return "quote_binding"
    if contextual:
        held = {f"C{index.inputs[name] + 1}" for name in contextual}
        item["context_only"] = sorted(held.union(item.get("context_only", ())))
    try:
        resolved = bound_quotes(item, index, judgment)
    except ReplyRejected as error:
        return error.details["citation_issue"]
    issue = validate_answer(item, judgment["quotes"], graph.menu.label, resolved, diagnostics=details)
    if issue:
        return details.get("coverage_issue", issue)
    if chapters.keys() - set(index.revisions.values()):
        return "review_inputs_expanded"
    return None
