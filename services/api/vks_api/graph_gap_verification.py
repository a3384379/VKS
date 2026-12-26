"""Proof authority for structured, extractive answers. No candidate ranking here."""

import re
from collections import defaultdict

from .business_graphs import graph_gap_key
from .graph_gap_context import ReviewContext
from .graph_gap_rules import rejection, sentences
from .graph_proofs import compact, proof_keys
from .models import Revision


def _event(value):
    # A statement at the onset of an event can describe its immediate successor.
    return re.sub(r"(?:之后|之时|后|时)$", "", value)


_METHOD = re.compile(r"(.+?)(?:如何|怎样|怎么)(.+)")
_DIRECTED = re.compile(r"(?P<event>.+?)[:,]?(?:随后|然后|再|则)?(?:转入|进入|转到|执行|启动|发起)(?P<outcome>.+)")


def answers_procedure(question, quote, *, edge=None):
    """Require the method, action, object and event in the same affirmative clause."""
    query = _METHOD.fullmatch(next(sentences(question, include_questions=True), ""))
    if not query:
        return False
    scope, operation = query.groups()
    for sentence in sentences(quote):
        hit = _DIRECTED.fullmatch(sentence)
        if not hit or not _event(scope) or _event(scope) != _event(hit["event"]):
            continue
        outcome = hit["outcome"]
        if edge and (hit["event"], outcome) != (edge.condition, edge.outcome):
            continue
        method = outcome.removesuffix(operation)
        if (
            not method
            or method == outcome
            or re.search(r"[,、:]|不|禁止|不得|无需|取消|未|是否|如何|怎么|怎样", method)
        ):
            continue
        return True
    return False


def legacy_answer_supported(question, claims):
    """Recheck only automatic method claims. Named snapshots keep their frozen status."""
    if not _METHOD.fullmatch(next(sentences(question, include_questions=True), "")):
        return True
    return all(answers_procedure(question, quote) for quote in claims)


def verify_projected(session, graph, candidates):
    """Require a formal edge backed by the same original source as the answer."""
    if not candidates:
        return {}
    paths = ReviewContext(graph)
    evidence = {ref.key: ref.claim for ref in graph.evidence}
    refs = {ref.key: ref for ref in graph.evidence}
    sections = {}

    def original(key):
        rid = str(refs[key].section_revision_id)
        if rid not in sections:
            sections[rid] = session.get(Revision, rid).content
        return sections[rid]

    edges = defaultdict(list)
    for edge in graph.transitions:
        if edge.kind == "conditional":
            for key in edge.evidence_keys:
                edges[edge.from_step, key].append(edge)
    verified = {}
    for gap in graph.gaps:
        key = graph_gap_key(graph.graph_key, gap)
        if key not in candidates:
            continue
        members = [
            ref
            for ref in proof_keys(candidates[key])
            if any(
                answers_procedure(gap.question, evidence[ref], edge=edge)
                for edge in edges.get((gap.target_key, ref), ())
            )
        ]
        if not members:
            continue
        context, inputs = paths.scope(gap)
        if any(evidence[k] not in original(k) for k in members):
            continue
        if not rejection(
            gap.question, [evidence[k] for k in members], missing=gap.missing_evidence, target=context, passages=[original(k) for k in inputs]
        ):
            verified[key] = compact(members)
    return verified
