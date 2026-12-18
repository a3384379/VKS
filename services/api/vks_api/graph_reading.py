"""Presentation quality of newly authored graph statements, never evidence validity."""

import re

from .graph_source_text import non_fact, statements


def bulk_source(text):
    # A single extracted row can be a precise rule. Never promote a table,
    # a fenced diagram or a whole multi-section passage as one assertion.
    return bool(re.search(r"(?m)^\s*(?:\x60{3}|~~~|\|?\s*:?-{2,}:?\s*\|\s*:?-{2,})", text)
                or len(re.findall(r"(?m)^ *#{1,6} +", text)) > 1
                or sum(line.count("|") >= 2 for line in text.splitlines()) > 1)


def focused_table(text, label):
    """Retain a step-specific table only if each data row names the operation."""
    lines = text.strip().splitlines()
    return (len(label) >= 3 and len(lines) >= 3 and lines[0].strip().startswith("|")
            and re.fullmatch(r"[| :\t-]+", lines[1]) and "-" in lines[1] and "|" in lines[1]
            and all(line.strip().startswith("|") and label in line and not non_fact(line)
                    for line in lines[2:]))


def source_only(text):
    return bulk_source(text) or non_fact(text) or not any(statements(text))


def check_new_notes(steps, previous=()):
    """Shared by model drafts and MCP. Grandfather unchanged historical notes."""
    from .service import DomainError

    old = {step.key: step for step in previous}
    for step in steps:
        before = old.get(step.key)
        if before == step:
            continue
        retained = {(x.kind, x.condition, x.text) for x in before.knowledge} if before else set()
        if (not before or step.action != before.action) and bulk_source(step.action):
            raise DomainError("VKS_INVALID_INPUT", "节点说明应概括当前操作与结果，整表和图表请放入关联依据。",
                              422, {"step_key": step.key, "field": "action"})
        for i, item in enumerate(step.knowledge):
            if (item.kind, item.condition, item.text) not in retained and source_only(item.text):
                raise DomainError("VKS_INVALID_INPUT", "请将原表、待确认事项或提问保留在依据中，只填写有原文支持的本步规则。",
                                  422, {"step_key": step.key, "field": "knowledge", "index": i})
