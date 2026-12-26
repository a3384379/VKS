"""Separate current proof, superseded judgments and recheck triggers."""

from .business_graph_contracts import GraphAssessmentState, GraphConflict, ReviewEvent
from .graph_proofs import visible_proof
from .models import now

# Older versions remain in the immutable commit log. Carry only recent
# transition metadata, never the model's reply or historical source text.
HISTORY_LIMIT = 16


def archive(record, key, judgment, change):
    event = ReviewEvent(
        answerability=judgment["answerability"],
        change=change,
        recorded_at=now(),
        first_issue=judgment.get("first_issue"),
    )
    history = record.setdefault("review_history", {}).setdefault(key, [])
    history.append({"event": event.model_dump(), "inputs": judgment["inputs"]})
    del history[:-HISTORY_LIMIT]


def carry_history(before, after):
    """Follow the permanent question identity across edits, never the row position."""
    from collections import Counter

    old = before.get("gap_ids", {})
    prior_count = Counter(old.values())
    incoming = Counter(after["gap_ids"].values())
    previous = {identity: key for key, identity in old.items()}
    for key, identity in after["gap_ids"].items():
        if not identity or incoming[identity] != 1 or prior_count[identity] > 1:
            continue
        prior = previous.get(identity)
        if prior is None:
            continue
        if history := before.get("review_history", {}).get(prior):
            after.setdefault("review_history", {})[key] = list(history)
        old = before.get("gap_judgments", {}).get(prior)
        if old and key not in after.get("gap_judgments", {}):
            reason = "scope_changed" if prior != key else "proof_changed"
            archive(after, key, old, reason)
            if key not in after.get("auto_resolved_gaps", {}) and key not in after.get("gap_proof_sets", {}):
                after.setdefault("gap_reviews", {})[key] = reason


def project_history(gap, record, evidence, judgment):
    events = record.get("review_history", {}).get(gap.key, [])
    for entry in events:
        if visible_proof(entry["inputs"], evidence):
            gap.review_history.append(ReviewEvent.model_validate(entry["event"]))
    if not judgment and events and visible_proof(events[-1]["inputs"], evidence):
        latest = events[-1]["event"]
        if latest["change"] != "reassessed" and gap.status != "已核实":
            gap.assessment_state = GraphAssessmentState(
                origin="service_model",
                answerability=latest["answerability"],
                validity="stale",
            )
    if judgment and visible_proof(judgment["inputs"], evidence):
        gap.first_issue = judgment.get("first_issue")
        if conflict := judgment.get("conflict"):
            pair = GraphConflict.model_validate(conflict)
            # A logical key can be rebound on a later revision. Never expose
            # historical text merely because that key is still readable.
            for source in (pair.cited, pair.opposing):
                if source.target_path and source.evidence_key is None:
                    continue
                ref = evidence.get(source.evidence_key)
                if not ref or (str(ref.document_revision_id), str(ref.section_revision_id)) != (
                    str(source.document_revision_id), str(source.section_revision_id)
                ):
                    return
            gap.review_conflict = pair


def decision_reason(judgment):
    return {
        "answerable": None,
        "conflicting": "conflicting_proofs",
        "insufficient": "missing_answer",
        "unknown": "undetermined",
    }[judgment["answerability"]]
