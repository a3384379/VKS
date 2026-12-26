"""Bind an operation to its authorized workspace, question and result projection."""

from .service import canonical, sha


def scope(form):
    # The enclosing idempotency row already binds the actor and project.
    return {"analysis_set_id": str(form.analysis_set_id), "graph_key": form.graph_key,
            "gap_ids": list(form.gap_ids)}


def matches_scope(row, form):
    saved = row.response_json.get("scope")
    if saved:
        return (saved["analysis_set_id"] == str(form.analysis_set_id)
                and saved["graph_key"] == form.graph_key
                and (not form.gap_ids or list(form.gap_ids) == saved["gap_ids"]))
    # Legacy scope can only be proved by the original payload. Do not use
    # the caller's graph to project a receipt from an arbitrary operation.
    payload = form.model_dump(mode="json", exclude={"status_only", "resume_token"})
    return row.payload_hash == sha(canonical(payload))


def semantic_prior(record, key, gap):
    """A snapshot can populate a missing cache without changing live state."""
    stored = record.get("gap_statuses", {}).get(key)
    history = record.get("review_history", {}).get(key, ())
    return {
        "gap_key": key,
        "status": gap.status,
        "conflicting_cache": stored if stored != gap.status else None,
        "assessment": gap.assessment_state.model_dump(mode="json") if gap.assessment_state else None,
        "last_event": history[-1] if history else None,
        **{field: record.get(field, {}).get(key) for field in (
            "gap_ids", "gap_judgments", "auto_resolved_gaps", "gap_proof_sets", "gap_reviews", "gap_invalidations",
        )},
    }


def projection(gap):
    # No mutable progress note, positions, workspace version or full view.
    # Bind the result separately: review itself changes status and citations.
    visible = gap.model_dump(mode="json", include={
        "gap_id", "key", "question", "missing_evidence", "target_key", "target_kind", "evidence",
        "status", "verification_evidence", "assessment_state", "review_detail", "review_reason", "review_conflict",
    })
    if gap.review_history:
        visible["last_event"] = gap.review_history[-1].model_dump(mode="json")
    return sha(canonical(visible))


def matches_item(bindings, gap):
    entry = bindings.get(gap.gap_id)
    return bool(entry and gap.key == entry["gap_key"]
                and projection(gap) == entry.get("result_digest", entry["scope_digest"]))


def visible_items(view, data):
    return {gap.gap_id for module in view.modules for gap in module.gaps
            if matches_item(data.get("bindings", {}), gap)}


def restoration_digest(prepared, config, key, decision):
    """Only the exact historical verdict over the same model input can satisfy a pause."""
    from dataclasses import asdict

    from fastapi.encoders import jsonable_encoder

    deps, record, requests, indexes, supplements, _ = prepared
    title, menu, scenario, documents, refs, prior = deps[key]
    digest = [key, record["gap_ids"][key], title, menu, scenario, sorted(documents), refs, prior["last_event"],
              requests[key], asdict(indexes[key]), list(indexes[key].inputs.items()), supplements.get(key),
              config, decision]
    return sha(canonical(jsonable_encoder(digest)))


def restored(graphs, s, actor, pid, form, binding, prepared, config, gap):
    from .graph_proofs import compact, proof_map
    from .graph_review_comparison import assess_authority

    key = gap.key
    expected = binding.get("restore_digest")
    if not expected or gap.status != "已核实" or key not in prepared[2]:
        return False
    record = prepared[1]
    decision = record.get("gap_judgments", {}).get(key)
    if (not decision or not decision.get("members") or decision["answerability"] != "answerable"
            or proof_map(record).get(key) != compact(decision["members"])
            or restoration_digest(prepared, config, key, decision) != expected):
        return False
    aid = str(form.analysis_set_id)
    selected = graphs._selected_graphs(s, actor, pid, None, aid)
    if not selected:
        return False
    tree, root = selected
    ref = tree.find(pid, root, "graphs", record["graph_key"])
    return bool(ref and tree.record(ref) == record and not assess_authority(
        graphs, s, actor, pid, aid, selected, record, key, ref, prepared))


def context_digest(prepared, key):
    """Chapter and evidence labels are positional inside one specific model input."""
    from dataclasses import asdict

    from fastapi.encoders import jsonable_encoder

    _, _, requests, indexes, supplements, _ = prepared
    index = indexes[key]
    return sha(canonical(jsonable_encoder([
        requests[key], list(index.inputs.items()), asdict(index), supplements.get(key),
    ])))


def authorized_bindings(graphs, s, actor, pid, form, view, data, prepare, *, prepared=None):
    """Rebuild rejected and written references under current visibility, without sending."""
    from .business_graph_gap_ai import gap_model_config
    from .service import DomainError

    bindings = data.get("bindings", {})
    visible = visible_items(view, data)
    candidates = {k for k, entry in data.get("reviews", {}).items()
                  if entry["outcome"] in ("written", "rejected", "unconfirmed", "failed") or entry.get("model_calls")}
    candidates.update(data.get("citation_diagnostics", {}))
    candidates.update(data.get("paused", {}).get("remaining", {}))
    candidates.update(data.get("restored", ()))
    selected = candidates & visible
    allowed = {k: bindings[k] for k in visible - selected}
    if not selected:
        return allowed
    query = form.model_copy(update={"gap_ids": sorted(selected)})
    try:
        config = gap_model_config(graphs.links.service, actor, pid, session=s)
        current = prepare(graphs, s, actor, pid, query, config, view=view)
    except DomainError as exc:
        if exc.status < 500 or exc.code == "VKS_MODEL_NOT_CONFIGURED":
            return allowed
        raise
    if prepared is not None:
        prepared.update(dict.fromkeys(selected, current))
    for identity in selected:
        binding = bindings[identity]
        key = binding["gap_key"]
        if key in current[2] and context_digest(current, key) == binding.get("context_digest"):
            allowed[identity] = binding
    return allowed


def current_authority(graphs, s, actor, pid, form, data, bindings, prepared):
    """Apply the same proof rules to recovery, resume and status-only reads."""
    from .graph_review_comparison import assess_authority

    aid = str(form.analysis_set_id)
    selected = graphs._selected_graphs(s, actor, pid, None, aid)
    if not selected:
        return False
    tree, root = selected
    ref = tree.find(pid, root, "graphs", form.graph_key)
    if not ref:
        return False
    record = tree.record(ref)
    decisions = {k for k, v in data.get("reviews", {}).items() if v["outcome"] == "written"}
    decisions.update(data.get("restored", ()))
    for identity in decisions:
        key = bindings[identity]["gap_key"]
        current = prepared.get(identity)
        if (not current or current[1] != record or key not in current[2]
                or record.get("gap_ids", {}).get(key) != identity or key not in record.get("gap_judgments", {})
                or assess_authority(graphs, s, actor, pid, aid, selected, record, key, ref, current)):
            return False
    return bool(decisions)
