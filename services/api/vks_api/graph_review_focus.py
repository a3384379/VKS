"""Organize already authorized quotations; ordering never establishes proof."""

import re

from .graph_answer_coverage import _anchors

_TRACE = re.compile(r"\d{1,2}:\d{2}|\d{4}[-年/]\d{1,2}|\d{4,}|日志|实测|响应|实录|SQL", re.IGNORECASE)
_MISSING = re.compile(
    r"缺少|缺失|缺乏|没有|不存在|未(?:见|含|提供|给出|说明|记录|覆盖|包含|显示|找到)|仍缺|尚缺|无对应"
)
_GENERIC = {"资料", "提供", "说明", "相关", "结果", "对应", "当前", "没有", "缺少", "需要", "证据", "信息", "规则"}


def prioritized(item):
    """Move the latest relevant chapter groups forward, retaining C/E identities."""
    focus = item.get("focus")
    if not focus:
        return item
    subject = _anchors(item["question"] + " " + item.get("missing", ""))
    scores = {}
    for position, ref in enumerate(focus):
        text, chapter = ref["quote"], ref["chapter"]
        overlap = len(subject & _anchors(text))
        score = (bool(overlap and _TRACE.search(text)), bool(overlap), position)
        scores[chapter] = max(scores.get(chapter, ()), score)
    ordered = sorted(focus, key=lambda ref: scores[ref["chapter"]], reverse=True)
    return {"key": item["key"], "question": item["question"], "focus": ordered} | {
        k: v for k, v in item.items() if k != "focus"
    }


def overlooked(item, decision):
    """A denial overlapping direct passages warrants inspection, never approval."""
    if decision["answerability"] != "insufficient":
        return []
    match = _MISSING.search(decision["reason"])
    if not match:
        return []
    clause = re.split(r"[。；;]", decision["reason"][match.end() :], maxsplit=1)[0]
    denied = _anchors(clause) - _GENERIC
    refs = []
    for ref in item.get("focus", ()):
        if ref["chapter"] in item.get("context_only", ()):
            continue
        if any(quote in ref["quote"] for quote in decision["quotes"]):
            continue
        hits = denied & _anchors(ref["quote"])
        if len(hits) >= 2 or (hits and _TRACE.search(ref["quote"])):
            refs.append(ref["id"])
    # Bound only the pointer list in the follow-up, never the original evidence.
    return refs[:12]
