"""Split autonomous graph-backed edits only at complete document boundaries."""

from .document_change_sets import ChangeSetService
from .documents import MAX_DRAFT_BYTES
from .knowledge_assessments import require_current_assessment
from .knowledge_maintenance import list_issues
from .service import DomainError, canonical, sha


def _stale():
    return DomainError("VKS_EVIDENCE_STALE", "分批写入前图谱问题、证据或目标已变化", 412)


def restore_graph_writes(executor, s, actor, pid, aid, config, pending):
    """Rebuild from current authorised sources. Checkpoints never supply text or grant write access."""
    decisions, issues = [], []
    for identifier, expected in pending["assessments"].items():
        decision = require_current_assessment(executor.service, s, actor, pid, identifier)
        subject = decision["subject"]
        if decision["origin"] not in config.conditions.assessment_origin:
            raise _stale()
        found = list_issues(executor.service, s, actor, pid, aid, graph_key=subject["graph_key"],
                            gap_key=subject["gap_key"], limit=2, details=False)
        if len(found) != 1 or found[0][2].gap_id != expected:
            raise _stale()
        decisions.append(decision)
        issues.extend(found)
    return decisions, issues


def _write_hash(payload, write):
    # Rebuild the current scope on every pass. Retain all actual endpoint
    # identities, declarations, evidence and before/after hashes.
    operations = []
    for op in payload.get("reference_operations", ()):
        if op["source_document_id"] == write["document_id"]:
            target = dict(op["expected_target_before"])
            target.pop("source_scope", None)
            operations.append({**op, "expected_target_before": target})
    return sha(canonical([write, operations]))


def prepare_graph_writes(executor, actor, pid, payload, origin, *, notes=False):
    """Return one admissible prefix and keep only hashes and receipt identities for the rest."""
    writes = payload["writes"]
    if pending := executor.pending_graph:
        expected = pending["hashes"]
        writes = [write for write in writes if write["base_revision_id"] in expected]
        if pending["notes"] != notes or {w["base_revision_id"]: _write_hash(payload, w) for w in writes} != expected:
            raise _stale()
    # The request schema enforces a character limit before draft byte
    # validation. Isolate oversized sources without catching schema errors.
    bounded = []
    for write in writes:
        if len(write["markdown"].encode()) > MAX_DRAFT_BYTES:
            executor._record_step({"action": "prepare_document_changes", "state": "waiting_input",
                                   "code": "VKS_LIMIT_EXCEEDED"})
        else:
            bounded.append(write)
    writes = bounded
    size = len(writes)
    while writes:
        selected = writes[:size]
        ids = {w["document_id"] for w in selected}
        batch = {**payload, "writes": selected}
        if "reference_operations" in payload:
            batch["reference_operations"] = [
                op for op in payload["reference_operations"] if op["source_document_id"] in ids
            ]
        try:
            plan = ChangeSetService(executor.service).prepare(
                actor, pid, batch, "maintenance-prepare." + origin["origin_run_id"] + "." + sha(canonical(batch)),
                origin=origin,
            )
            break
        except DomainError as error:
            if error.code != "VKS_LIMIT_EXCEEDED" or error.status != 413:
                raise
            if size > 1:
                size //= 2
                continue
            executor._record_step({"action": "prepare_document_changes", "state": "waiting_input", "code": error.code})
            writes = writes[1:]
            size = len(writes)
    else:
        return None, set()

    if rest := writes[size:]:
        required = {rid for w in rest for rid in w["assessment_ids"]}
        remaining = {
            "notes": notes,
            "hashes": {w["base_revision_id"]: _write_hash(payload, w) for w in rest},
            "assessments": {rid: gap for rid, gap in executor.assessment_gaps.items() if rid in required},
        }
        if set(remaining["assessments"]) != required or not all(remaining["assessments"].values()):
            raise _stale()
        executor._change(lambda s, j, r, a, c, state: state.update(graph_remainder=remaining))
    return plan, {w["base_revision_id"] for w in selected}
