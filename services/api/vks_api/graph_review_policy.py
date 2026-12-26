"""Review-time filtering of optional generated annotations, never source permissions."""

import re

from .graph_source_text import non_fact

_GENERATED = re.compile(r"evolution-[a-f0-9]{64}")


def annotations(context):
    yield from context.get("knowledge", ())
    for path in context.get("paths", ()):
        for side in ("source", "destination", "transition"):
            yield from annotations(path[side])


def prune_annotations(context, excluded):
    if "knowledge" in context:
        context["knowledge"] = [k for k in context["knowledge"] if k.get("evidence_key") not in excluded]
    for path in context.get("paths", ()):
        for side in ("source", "destination", "transition"):
            prune_annotations(path[side], excluded)


def optional_annotations(context, required):
    # A generated ID alone is not evidence of an optional attachment.
    return {item["evidence_key"]: item["text"] for item in annotations(context)
            if _GENERATED.fullmatch(item.get("evidence_key") or "") and item["evidence_key"] not in required
            and item.get("kind") not in {"permission", "precondition", "rule"}}


def noisy_annotation(text, context):
    if non_fact(text):
        return True
    scope = re.search(r"(?:仅|只)(?:适用|用于|限于)于?([^，。；;]+)", text)
    return bool(scope and context.get("label") and context["label"] not in scope[1])


def contains_excluded(value, excluded):
    if isinstance(value, str):
        return any(text and text in value for text in excluded)
    if isinstance(value, dict):
        return any(contains_excluded(v, excluded) for v in value.values())
    if isinstance(value, list):
        return any(contains_excluded(v, excluded) for v in value)
    return False


def annotation_exclusion(s, pid, doc, section, ref, optional, context, *, allow_source, independent):
    """A denied chapter may only be omitted if it is an optional, exact annotation."""
    from .business_graph_supplements import GraphSupplements

    if not doc or not section or doc.project_id != pid or section.project_id != pid:
        return "blocked"
    note = optional.get(ref.key) == ref.claim
    if not all(GraphSupplements._may_send(s, pid, row, allow_source) for row in (doc, section)):
        return "restricted" if note and independent else "blocked"
    return "noise" if note and noisy_annotation(ref.claim, context) else None
