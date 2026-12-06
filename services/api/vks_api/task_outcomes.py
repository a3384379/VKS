"""Bounded counters projected from a task's already authorized result."""

FIELDS = {
    "document_reference_rebuild": ("repaired", "remaining", "checked", "resolved", "excluded"),
    "associate_all": ("saved", "reused", "failed", "insufficient", "skipped", "pending", "manual", "excluded", "processed", "total"),
    "material_migrate": ("preserved", "reattached", "pending", "processed", "total"),
    "explanation_batch": ("saved", "reused", "failed", "unprocessed", "processed", "total"),
    "reassociation_preview": ("generated", "failed", "insufficient", "pending", "processed", "total"),
    "import": ("accepted_count",),
    "import_preview": ("accepted_count",),
    "version_compare": ("total", "unavailable_domains"),
    "knowledge_change_prepare": ("prepared",),
    "knowledge_change_batch_prepare": ("prepared",),
}


def _count(value):
    return type(value) is int and value >= 0


def task_outcome_counts(kind, result):
    if kind == "document_reference_rebuild":
        repair = result.get("repair") or {}
        remaining = repair.get("remaining")
        result = {
            "repaired": repair.get("repaired_count"),
            "remaining": sum(remaining.values()) if isinstance(remaining, dict) and all(
                _count(value) for value in remaining.values()
            ) else None,
            "checked": repair.get("checked_count"),
            "resolved": repair.get("resolved_count"),
            "excluded": repair.get("excluded_count"),
        }
    elif kind in {"knowledge_change_prepare", "knowledge_change_batch_prepare"}:
        plans = result.get("change_set_ids")
        result = {"prepared": len(plans)} if isinstance(plans, list) else {}
    counts = {key: result[key] for key in FIELDS.get(kind, ()) if _count(result.get(key))}
    if kind == "associate_all" and "failed" in counts and "insufficient" in counts:
        counts.pop("pending", None)
    return counts
