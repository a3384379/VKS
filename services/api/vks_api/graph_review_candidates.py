"""Find reusable passages inside one question's already authorized evidence.

These are navigation hints, never evidence bindings, model results or verdicts.
Neither the candidate finder nor the scan report fetches another revision.
"""

import re
from heapq import nlargest

from ._graph_timing import _EVENT
from .graph_answer_coverage import _REQUEST_SCOPE, _anchors, requirements
from .graph_gap_rules import classify
from .graph_proofs import answers_supported
from .graph_review_citations import CitationError, Support, resolve
from .graph_review_policy import noisy_annotation
from .graph_source_text import heading

_LIMIT = 8
# Prefer no hint over selecting a similarly named object under another
# trigger. The actual coverage checker verifies full events independently.
_TRIGGER = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]{2}")
_NAVIGATION = re.compile(r"\[[^\]]+\]\(|^(?:\*\*[^*]+\*\*|__[^_]+__)$")
_GENERIC = {
    "资料",
    "规则",
    "提供",
    "信息",
    "结果",
    "对应",
    "该项",
    "项目",
    "实际",
    "具体",
    "相关",
    "当前",
    "核对",
    "范围",
    "要求",
    "说明",
    "补充",
    "业务",
    "依据",
    "验证",
    "未提",
    "待补",
}


def scope_instruction(item):
    """Version the stricter instruction only for explicitly scoped questions."""
    if any(_REQUEST_SCOPE.search(item.get(field, "")) for field in ("question", "missing")):
        return (
            "问题或缺失描述已限定适用范围。逐项核对该范围内的业务对象、触发条件、口径和时点。"
            "有明确适用依据时可用规则和配置作答。只说明一般规则、其他环境或其他对象不能证明本题。"
            "要求实际结果时须有对应原始依据。"
        )
    return ""


def _ranked(item, subject, facets):
    # Whole lines preserve conditions and negation. No joining across source
    # spans, no shortening to fit a citation and no graph-target text as proof.
    focused = {f["quote"] for f in item.get("focus", ())}
    timings = [
        (need.subject, _TRIGGER.match(need.scope), need.scope[-1:])
        for need in requirements(item["question"])
        if need.kind == "timing" and need.subject
    ]
    for i, text in enumerate(item["excerpts"]):
        if f"C{i + 1}" in item.get("context_only", ()):
            continue
        if timings:
            label = text.casefold()
            topics = [(name, trigger, order) for name, trigger, order in timings if trigger is None or trigger[0] in label]
            if not topics:
                continue
        offset = 0
        for line in text.splitlines(keepends=True):
            quote = line.strip()
            start = offset + len(line) - len(line.lstrip())
            offset += len(line)
            if (
                not 8 <= len(quote) <= 400
                or quote in focused
                or heading(quote)
                or _NAVIGATION.search(quote)
                or quote in (item["question"], item.get("missing"))
            ):
                continue
            normalized = quote.casefold()
            if timings:
                # One chapter can describe several workflows. A trigger on
                # another line must never override this line's explicit event.
                event = _EVENT.match(normalized.lstrip("-*# "))
                if not any(
                    name in normalized and (
                        not event or not trigger or (trigger[0] in event["name"] and order == event["order"])
                    )
                    for name, trigger, order in topics
                ):
                    continue
            words = _anchors(normalized)
            hits = subject & words
            if not hits or (len(hits) < 2 and len(subject) > 1 and not facets & words):
                continue
            if noisy_annotation(quote, item.get("target", {})) or not answers_supported([quote]):
                continue
            fact = classify(quote)
            if not fact.business or not (fact.operation or fact.quantity or facets & words):
                continue
            score = (bool(facets & words), len(hits), len(facets & words), fact.operation)
            yield score, i, start, quote


def _locations(item):
    subject = _anchors(item.get("question", "").casefold()) - _GENERIC
    if not subject or not item.get("target") or "missing" not in item:
        return
    facets = _anchors(item["missing"].casefold()) - _GENERIC
    # Cap expensive occurrence checks independently of the mandatory inputs.
    ranked = nlargest(_LIMIT * 4, _ranked(item, subject, facets), key=lambda row: row[0])
    seen = set()
    for _, i, start, quote in ranked:
        if quote in seen:
            continue
        chapter = f"C{i + 1}"
        try:
            resolved = resolve(item, [Support(evidence_id=chapter, fact=quote, quote=quote)])
        except CitationError:
            continue
        seen.add(quote)
        yield chapter, start, start + len(quote), resolved
        if len(seen) == _LIMIT:
            return


def passage_hints(item):
    """Positions only, local to the existing wire chapters. No new citation IDs."""
    return [[chapter, start, end] for chapter, start, end, _ in _locations(item)]


def candidate_summary(item, index):
    """Scan-only locators in the actual selected section, without private text."""
    if index.excerpts != item["excerpts"] or index.focus != item.get("focus", []):
        return []
    rows = []
    for chapter, _, _, resolved in _locations(item):
        ((_, position, quote),) = resolved
        try:
            (member,) = index.members(resolved)
        except CitationError:
            continue
        pair = index.revisions.get(member)
        if not pair or index.inputs.get(member) != position or index.chapters.get(pair[1]) != position:
            continue
        original = index.originals.get(position, index.excerpts[position])
        start = original.find(quote)
        if start < 0 or original.find(quote, start + 1) >= 0:
            continue
        rows.append(
            {
                "chapter": chapter,
                "evidence_key": member,
                "document_revision_id": pair[0],
                "section_revision_id": pair[1],
                "start": start,
                "end": start + len(quote),
            }
        )
    return rows
