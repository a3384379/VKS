"""Build one authorized ordered input for graph review and background evaluation."""

from typing import NamedTuple

from .business_graph_supplements import GraphSupplements
from .business_graphs import BusinessGraphService
from .graph_gap_review import GapReview, prepare
from .graph_review_authority import _receipts
from .graph_review_citations import proof_passages
from .graph_review_comparison import context_hash
from .graph_review_recovery import historical_decision, recoverable
from .graph_review_supplements import context_chapters, linked_materials
from .knowledge_assessments import _ref_signature, model_fingerprint
from .knowledge_evidence import _embed_fingerprint, _selected_scope, validate_evidence_ref
from .knowledge_views import resolve_view_selection
from .knowledge_workbench_contracts import EvidenceRef
from .models import Entity, Revision
from .service import DomainError, canonical, sha


class MaintenanceInput(NamedTuple):
    items: list
    material: dict
    context: str
    binding: str
    menu: str
    prior: dict


def _missing():
    return DomainError("VKS_INVALID_EVIDENCE", "无法完整核对图谱问题及其必需依据，已停止自动评估", 422)


def _chapter(service, s, actor, pid, scope, doc_id, sid, excerpt, settings, allowed):
    if allowed is not None and (doc_id not in allowed[0] or sid not in allowed[1]):
        raise _missing()
    doc, section = (s.get(Revision, rid) for rid in (doc_id, sid))
    if not all(row and row.project_id == pid and service._visible_revision(s, actor, pid, row)
               and GraphSupplements._may_send(s, pid, row, settings["allow_source"]) for row in (doc, section)):
        raise _missing()
    if (not excerpt or len(excerpt) > 24000 or section.content.count(excerpt) != 1
            or "**资料原文** ·" in excerpt or "**引用更新** ·" in excerpt):
        raise _missing()
    analysis, release, _ = _selected_scope(service, s, actor, pid, scope)
    entity = s.get(Entity, doc.entity_id)
    start = section.content.index(excerpt)
    span = {"start": start, "end": start + len(excerpt)}
    source = EvidenceRef(
        document_id=entity.id, document_revision_id=doc.id, document_key=entity.stable_key,
        section_revision_id=section.id, section_key=s.get(Entity, section.entity_id).stable_key,
        content_sha256=section.semantic_content_sha256,
        composite_content_fingerprint=_embed_fingerprint(service, s, actor, analysis, release, entity, doc, section),
        source_scope=scope, scope_relation="root", source_span={**span, "unit": "unicode_codepoint"}, quote=excerpt,
    ).model_dump(mode="json", exclude_none=True)
    validate_evidence_ref(service, s, actor, pid, source)
    return {"item_id": sha(canonical(source)), "source": source, "quote": excerpt,
            "quote_range": {"basis": "section_unicode_codepoints", **span},
            "retrieval_origin": "direct", "reference_ids": []}


def assemble(service, s, actor, pid, aid, release, graph, gap, pack, extras, settings, *, view, autonomous):
    graphs = BusinessGraphService(service)
    key = gap.key
    if graphs._selected_graphs(s, actor, pid, None, aid):
        form = GapReview(analysis_set_id=aid, graph_key=graph, gap_ids=[gap.gap_id])
        prepared = prepare(graphs, s, actor, pid, form, settings)
        item = prepared[2].get(key)
        if (not item or item["question"] != gap.question or item["missing"] != gap.missing_evidence
                or prepared[1]["gap_ids"].get(key) != gap.gap_id):
            raise _missing()
        if recoverable(prepared[1], key) and historical_decision(graphs, s, actor, pid, form, prepared, key):
            return None
        prior = prepared[0][key][-1]
        index = prepared[3][key]
        business_scope = prepared[0][key][:3]
        menu = business_scope[1].label
    else:
        # Non-versioned installations have only the authorized named graph.
        # Require every path input in that graph, still selected in the draft.
        from .business_graphs import graph_gap_key
        from .graph_gap_context import ReviewContext
        from .graph_review_citations import CitationIndex

        loaded = graphs._load(s, actor, pid, release, graph, include_impacts=True)
        if not loaded:
            raise _missing()
        model, visible = loaded[4].graph, loaded[4].evidence
        matches = [g for g in model.gaps if graph_gap_key(graph, g) == key]
        if len(matches) != 1:
            raise _missing()
        business_scope = model.title, model.menu, model.default_scenario_key
        prior = {"status": gap.status}
        menu = model.menu.label
        target, required = ReviewContext(model).scope(matches[0])
        index = CitationIndex()
        for name in required:
            if name not in visible:
                raise _missing()
            ref = visible[name]
            chapter = s.get(Revision, str(ref.section_revision_id))
            index.add(name, chapter.id, chapter.content, document=ref.document_revision_id, claim=ref.claim)
        linked, blocked, unresolved = linked_materials(
            graphs, s, actor, pid, model, {key}, loaded[2], settings, {}, visible,
        )
        if blocked or unresolved:
            raise _missing()
        for citation, excerpt in linked.get(key, ()):
            if citation.key in index.inputs:
                raise _missing()
            index.add(citation.key, citation.section_revision_id, excerpt, document=citation.document_revision_id)
        item = {"question": gap.question, "missing": gap.missing_evidence, "target": target, "focus": index.focus}
        associated = {(str(c.document_revision_id), str(c.section_revision_id)) for c, _ in linked.get(key, ())}
        restricted = context_chapters(s, dict.fromkeys(index.revisions.values()), associated)
        if restricted:
            item["context_only"] = restricted
    allowed = None
    if view:
        _, docs, sections, _ = resolve_view_selection(service, s, actor, pid, {"analysis_set_id": aid, **view})
        allowed = set(docs), set(sections)
    chapters = {}
    for name, position in index.inputs.items():
        pair = index.revisions[name]
        if chapters.setdefault(position, pair) != pair:
            raise _missing()
    items = [_chapter(service, s, actor, pid, pack["scope"], *chapters[i], text, settings, allowed)
             for i, text in enumerate(index.excerpts)]
    for extra in extras:
        ref = extra["source"]
        if allowed is not None and (
            extra.get("outside_view") or ref["document_revision_id"] not in allowed[0]
            or ref.get("section_revision_id") not in allowed[1]
        ):
            raise _missing()
        if extra["quote"] != ref.get("quote"):
            raise _missing()
        if any(ref["document_revision_id"] == other["source"]["document_revision_id"]
               and ref.get("section_revision_id") == other["source"].get("section_revision_id")
               and extra["quote"] in other["quote"] for other in items):
            continue
        items.append(extra)
    if (not items or len(items) > 40 or len({i["item_id"] for i in items}) != len(items)
            or sum(len(e["quote"]) for e in items) > 24000):
        raise _missing()
    material = dict(item, key="q1" if autonomous else key, excerpts=[e["quote"] for e in items])
    # Retrieval cannot turn a pending or foreign chapter into support by
    # supplying a second excerpt without its heading. Preserve the graph
    # context hash for comparison and check the extended input on reuse.
    allowed_pairs = {pair for i, pair in chapters.items() if f"C{i + 1}" not in item.get("context_only", ())}
    pairs = [(x["source"]["document_revision_id"], x["source"].get("section_revision_id")) for x in items]
    restricted = context_chapters(s, pairs, allowed_pairs)
    if restricted:
        material["context_only"] = restricted
    context = context_hash(item, gap.gap_id, business_scope)
    # A selection counter, pack UUID, retrieval score or unrelated edit is
    # not a new model input. Reauthorize exact sources at every use.
    # A result saved before a later verdict must not become the newest
    # independent decision again. Input-only deduplication still vetoes a send.
    frontier = _receipts(s, pid, graph, key)
    binding = sha(canonical([actor.id, aid, graph, key, context, material, model_fingerprint(settings),
                             [_ref_signature(i["source"]) for i in items], prior, frontier]))
    return MaintenanceInput(items, material, context, binding, menu, prior)


def eligible_citations(saved, built):
    from .assessment_diagnostics import _selected_quotes

    selected = _selected_quotes(saved)
    if selected is None or len(selected) != len(built.items):
        return False
    restricted = built.material.get("context_only", ())
    return all(not quotes or f"C{i}" not in restricted for i, quotes in enumerate(selected, 1))


def original_context(service, s, actor, pid, sources, passages, positions):
    """Check the enclosing statements locally. Never send the expanded text to the model."""
    if positions is None:
        return passages, None
    originals = list(passages)
    offsets = {}
    # Reuse authorized selections only within this invocation.
    scopes = {}
    for chapter, _ in positions:
        if chapter in offsets:
            continue
        source = sources[chapter]
        span = source.get("source_span")
        if not span:
            # An unanchored legacy excerpt cannot disambiguate other occurrences.
            return passages, None
        doc, section = validate_evidence_ref(service, s, actor, pid, source, scopes=scopes)
        content = (section or doc).content
        if not passages[chapter] or content[span["start"]:span["end"]] != passages[chapter]:
            raise _missing()
        originals[chapter] = content
        offsets[chapter] = span["start"]
    return originals, [(chapter, offsets[chapter] + start) for chapter, start in positions]


def receipt_positions(saved, passages):
    """Use only a unique, previously validated item binding and exact occurrence."""
    from .assessment_diagnostics import _selected_quotes

    selected = _selected_quotes(saved)
    if selected is None or len(selected) > len(passages):
        return None
    positions = {}
    for chapter, group in enumerate(selected):
        for quote in group:
            passage = passages[chapter]
            start = passage.find(quote)
            if (saved["used_evidence"][chapter]["quote"] != passage or quote in positions
                    or start < 0 or passage.find(quote, start + 1) >= 0):
                return None
            positions[quote] = (chapter, start)
    return [positions[q["quote"]] for q in saved["receipt"]["quotes"]]


def latest_for_reuse(service, s, actor, pid, aid, graph, gap):
    """Consult the newest receipt only. Never fall back through a tie or an unreadable result."""
    from sqlalchemy import select

    from .knowledge_assessments import ASSESSMENT_KIND, _project_receipt, _receipt_question, _stored_receipt
    from .models import Artifact

    rows = s.execute(select(Artifact.id, Artifact.created_at).where(
        Artifact.project_id == pid, Artifact.kind == ASSESSMENT_KIND,
        Artifact.metadata_json["graph_key"].as_string() == graph,
        Artifact.metadata_json["gap_key"].as_string() == gap.key,
    ).order_by(Artifact.created_at.desc()).limit(2)).all()
    if not rows:
        return None
    if len(rows) == 2 and rows[0].created_at == rows[1].created_at:
        raise _missing()
    rid = rows[0].id
    current = _project_receipt(service, s, actor, pid, rid)
    if current["origin"] != "service_model" or current["validity"] != "current":
        return None
    record = _stored_receipt(service, s, actor, pid, rid)
    if record.get("input_scope", {}).get("analysis_set_id") != aid:
        return None
    original, _ = _receipt_question(service, s, actor, pid, record)
    if (not original.gap_id or original.gap_id != gap.gap_id or original.question != gap.question
            or original.missing_evidence != gap.missing_evidence):
        return None
    return current


def _answer_covered(service, s, actor, pid, question, saved, sources, target, texts, restricted):
    """Validate the selected quotations against their authorized original occurrences."""
    from .assessment_diagnostics import _selected_quotes
    from .graph_gap_rules import rejection

    selected = _selected_quotes(saved)
    if (selected is None or len(selected) != len(sources)
            or any(quotes and f"C{i}" in restricted for i, quotes in enumerate(selected, 1))):
        return False
    passages = proof_passages({"excerpts": texts, "context_only": restricted})
    positions = receipt_positions(saved, passages)
    if positions is None:
        return False
    passages, positions = original_context(service, s, actor, pid, sources, passages, positions)
    return not rejection(question.question, [q["quote"] for q in saved["receipt"]["quotes"]],
                         missing=question.missing_evidence, target=target, passages=passages,
                         quote_positions=positions)


def _receipt_pairs(service, s, sources, required=()):
    """Hydrate authorized chapter content as a batch, without opening the sender's evidence pack."""
    from .reading import ReadingService

    pairs = [(r["document_revision_id"], r.get("section_revision_id")) for r in sources]
    pairs.extend((str(ref.document_revision_id), str(ref.section_revision_id)) for ref in required)
    reading = ReadingService(service)
    reading.revision_rows(s, {doc for doc, _ in pairs}, metadata_only=True)
    chapters = reading.revision_rows(s, {sid for _, sid in pairs if sid})
    reading.preload_document_bodies(s, chapters)
    return pairs


def validate_prepared_answer(service, s, actor, pid, question, saved, sources, prepared):
    """The prefix was bound to every current input by the write-authority check."""
    key = question.key
    item, index = prepared[2][key], prepared[3][key]
    authorized = {pair for k, pair in index.revisions.items()
                  if f"C{index.inputs[k] + 1}" not in item.get("context_only", ())}
    pairs = _receipt_pairs(service, s, sources)
    restricted = set(context_chapters(s, pairs, authorized)).union(item.get("context_only", ()))
    target = {**item["target"], "menu": prepared[0][key][1].label}
    return _answer_covered(service, s, actor, pid, question, saved, sources, target,
                           [r["quote"] for r in sources], restricted)


def validate_named_answer(service, s, actor, pid, question, saved, sources, data):
    """Use only the named graph and authorized sources, never another principal's private pack."""
    from .graph_material import graph_evidence

    key = question.key
    if not data or key not in data[3]:
        return False
    _, menu, _, scopes, visible = data
    context, required = scopes[key]
    if any(k not in visible for k in required):
        return False
    pairs = _receipt_pairs(service, s, sources, (visible[k] for k in required))
    # Graph material must belong to this question's authorized subtree.
    linked = set()
    if any(graph_evidence(s.get(Revision, r["document_revision_id"])) for r in sources):
        graph = saved["receipt"]["subject"]["graph_key"]
        graphs = BusinessGraphService(service)
        loaded = graphs._load(s, actor, pid, saved["graph_release_id"], graph, include_impacts=True)
        if not loaded:
            return False
        links, blocked, unresolved = linked_materials(
            graphs, s, actor, pid, loaded[4].graph, {key}, loaded[2], {"allow_source": False}, {}, visible,
        )
        if blocked or unresolved:
            return False
        linked = {(str(c.document_revision_id), str(c.section_revision_id)) for c, _ in links.get(key, ())}
    restricted = context_chapters(s, pairs, linked)
    texts = [r["quote"] for r in sources]
    texts.extend(s.get(Revision, str(visible[k].section_revision_id)).content for k in required)
    return _answer_covered(service, s, actor, pid, question, saved, sources, {**context, "menu": menu.label},
                           texts, restricted)


def validate_document_receipt(service, s, actor, pid, aid, subject, gap, receipt, view, autonomous):
    """Revalidate a document-only maintenance rule without searching or evaluating again."""
    from .assessment_diagnostics import _selected_quotes
    from .graph_gap_review import gap_model_config
    from .knowledge_assessments import _stored_receipt, graph_question, matches_model_inputs
    from .knowledge_evidence import require_current_evidence_pack

    release, graph, key = subject
    question, supporting = graph_question(service, s, actor, pid, *subject)
    if (gap.question != question.question or gap.missing_evidence != question.missing_evidence
            or gap.gap_id != question.gap_id or receipt["subject"] != {"graph_key": graph, "gap_key": key}):
        return False
    if receipt["answerability"] != "answerable":
        return receipt["origin"] == "external_agent"
    saved = _stored_receipt(service, s, actor, pid, receipt["assessment_id"])
    if _selected_quotes(saved) is None or saved.get("input_scope", {}).get("analysis_set_id") != aid:
        return False
    if receipt["origin"] == "service_model":
        if receipt.get("actor_id") != actor.id or not saved.get("review_context"):
            return False
        config = gap_model_config(service, actor, pid, session=s, background=True)
        pack = require_current_evidence_pack(service, s, actor, pid, receipt["quotes"][0]["pack_id"])
        built = assemble(service, s, actor, pid, aid, release, graph, question, pack, pack["items"],
                         config, view=view, autonomous=autonomous)
        if (not built or built.prior.get("gap_judgments") or built.prior["status"] == "已核实"
                or built.context != saved["review_context"] or not eligible_citations(saved, built)
                or not matches_model_inputs(
                    service, s, actor, pid, receipt, question, supporting, built.items, config)):
            return False
        return _answer_covered(
            service, s, actor, pid, question, saved, [i["source"] for i in built.items],
            {**built.material["target"], "menu": built.menu}, built.material["excerpts"],
            built.material.get("context_only", ()),
        )
    sources = saved["used_evidence"]
    if view:
        _, docs, sections, _ = resolve_view_selection(service, s, actor, pid, {"analysis_set_id": aid, **view})
        if any(r["document_revision_id"] not in docs or r.get("section_revision_id") not in sections
               for r in [*sources, *supporting]):
            return False
    graphs = BusinessGraphService(service)
    data = GraphSupplements(graphs)._graph(s, actor, pid, release, graph, contexts=True)
    return validate_named_answer(service, s, actor, pid, question, saved, sources, data)
