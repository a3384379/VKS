"""Local provenance for ordering independent receipts against graph decisions."""

from sqlalchemy import select

from .models import Artifact
from .service import canonical, sha
from .versioning.graphs import GRAPH_WORKSPACE


def _receipts(s, pid, graph, gap):
    from .knowledge_assessments import ASSESSMENT_KIND

    # Visibility must not make an intervening verdict disappear. Never return
    # independent IDs to a caller or put them in the portable graph.
    rows = s.execute(select(Artifact.id, Artifact.sha256).where(
        Artifact.project_id == pid, Artifact.kind == ASSESSMENT_KIND,
        Artifact.metadata_json["graph_key"].as_string() == graph,
        Artifact.metadata_json["gap_key"].as_string() == gap,
    ).order_by(Artifact.id))
    return [tuple(row) for row in rows]


def _binding(record, key):
    return sha(canonical([record["project_id"], record["graph_key"], key,
                          record["gap_ids"][key], record["gap_judgments"][key]]))


def record_origins(s, pid, analysis_id, record, judged_keys, sequence, policy=None):
    """A receipt already visible under the project lock precedes this decision.

    Save a commitment to the complete observed set. Comparing that set later
    handles tied clocks, concurrent uncommitted receipts and backdated rows.
    A replay or recovery must never advance this frontier.
    """
    graph = record["graph_key"]
    observed = {key: _receipts(s, pid, graph, key) for key in judged_keys}
    return {graph: {key: {
        "analysis_set_id": analysis_id, "sequence": sequence, "binding": _binding(record, key),
        "frontier": sha(canonical(observed[key])),
        "observed": [sha(canonical(pair)) for pair in observed[key]],
        **({"policy": policy} if policy else {}),
    } for key in observed}}


def _legacy_origin(s, tree, pid, aid, record, key, source_ref, *, observed=None):
    """Locate the original graph judgment via a continuous, exact chain of changes."""
    from .versioning.models import CommitChange, ProjectCommit

    if not source_ref or tree.record(source_ref) != record:
        return None
    graph = record["graph_key"]
    digest = _binding(record, key)
    changes = select(CommitChange, ProjectCommit).join(
        ProjectCommit, ProjectCommit.id == CommitChange.commit_id,
    ).where(CommitChange.project_id == pid, CommitChange.collection == "graphs",
            CommitChange.stable_id == graph).order_by(CommitChange.sequence.desc())
    started = False
    for change, commit in s.execute(changes):
        if not started and change.after_ref != source_ref:
            continue
        started = True
        if (change.after_ref != source_ref or not change.before_ref or commit.restore_source_id
                or commit.analysis_set_id != aid or commit.sequence != change.sequence or commit.project_id != pid):
            return None
        if observed is not None:
            observed[source_ref] = commit.sequence
        source_ref = change.before_ref
        before = tree.record(source_ref)
        if (before.get("project_id") != pid or before.get("graph_key") != graph
                or before.get("gap_ids", {}).get(key) != record["gap_ids"][key]):
            return None
        if key in before.get("gap_judgments", {}) and _binding(before, key) == digest:
            continue
        # A replay, import or a restoration of a lost answer cannot make that
        # answer younger. Without the original commit the order is unknown.
        # A proof_changed flag also describes a first assessment after direct
        # evidence was added. Only archived judgments can have been restored.
        archived = before.get("review_history", {}).get(key, ())
        if commit.kind != "graph.gap_status" or (archived and archived[-1]["event"]["change"] == "proof_changed"):
            return None
        return commit.sequence
    return None


def _legacy_block(s, tree, pid, aid, record, key, source_ref, receipts, *, orders=None):
    """A release bounds a receipt from below. An observed pin bounds it from above."""
    from .models import Release
    from .versioning.models import CommitChange, ProjectCommit

    observed = {}
    sequence = _legacy_origin(s, tree, pid, aid, record, key, source_ref, observed=observed)
    pending = {rid for rid, _ in receipts}
    if orders is not None:
        orders.update(dict.fromkeys(pending, "order_unproven"))
    graph = record["graph_key"]
    releases = select(Artifact.id, ProjectCommit.sequence, Release.root_hash).select_from(Artifact).join(
        Release, Release.id == Artifact.snapshot_id,
    ).join(
        ProjectCommit, ProjectCommit.id == Release.commit_id,
    ).where(Artifact.id.in_(pending), Artifact.project_id == pid, Release.project_id == pid,
            ProjectCommit.project_id == pid, ProjectCommit.root_hash == Release.root_hash)
    if sequence is None:
        # An ambiguous original write cannot authorize a repair. A receipt
        # based on a snapshot that already selected the same decision still
        # proves a later verdict, even if the first write cannot be located.
        refs = {}
        if observed:
            for rid, seq, root in s.execute(releases):
                if root not in refs:
                    refs[root] = tree.find(pid, root, "graphs", graph)
                ref = refs[root]
                if ref in observed and observed[ref] <= seq:
                    if orders is None:
                        return "later_receipt"
                    orders[rid] = "later_receipt"
                    pending.remove(rid)
        return "later_receipt" if len(pending) < len(receipts) else "order_unproven"
    # Resolve all receipts against a single immutable history walk. A later
    # verdict blocks recovery, even if another receipt can be proved earlier.
    later = set(s.scalars(releases.where(ProjectCommit.sequence >= sequence)))
    if later:
        if orders is None:
            return "later_receipt"
        orders.update(dict.fromkeys(later, "later_receipt"))
        pending -= later
        if not pending:
            return "later_receipt"
    changes = select(CommitChange.after_ref, ProjectCommit.root_hash).join(
        ProjectCommit, ProjectCommit.id == CommitChange.commit_id,
    ).where(CommitChange.project_id == pid, CommitChange.collection == "workspace",
            CommitChange.stable_id == GRAPH_WORKSPACE, CommitChange.sequence < sequence,
            ProjectCommit.project_id == pid, ProjectCommit.analysis_set_id == aid,
            ProjectCommit.sequence == CommitChange.sequence).order_by(CommitChange.sequence.desc())
    for marker_ref, root in s.execute(changes):
        if not marker_ref:
            break
        entry = tree.record(marker_ref).get("review_pins", {}).get(graph, {})
        rid = entry.get("assessment_pins", {}).get(key, {}).get("assessment_id")
        if rid not in pending:
            continue
        ref = tree.find(pid, root, "graphs", graph)
        source = tree.record(ref) if ref else {}
        if (source.get("project_id") != pid or source.get("graph_key") != graph
                or source.get("revision_id") != entry.get("revision_id")
                or source.get("gap_ids", {}).get(key) != record["gap_ids"][key]):
            if orders is None:
                return "order_unproven"
            pending.remove(rid)
            continue
        if orders is not None:
            orders[rid] = "before"
        pending.remove(rid)
        if not pending:
            break
    if later:
        return "later_receipt"
    if pending or (orders is not None and "order_unproven" in orders.values()):
        return "order_unproven"
    return None


def review_origin(marker, graph, key):
    """Only an absent origin is legacy. A malformed marker cannot establish order."""
    origins = marker.get("review_origins", {})
    if not isinstance(origins, dict):
        return {}
    group = origins.get(graph, {})
    if not isinstance(group, dict):
        return {}
    if key not in group:
        return None
    return group[key] if isinstance(group[key], dict) else {}


def authority_block(s, tree, root, pid, aid, record, key, source_ref, *, receipts=None, legacy_orders=None):
    """Bind the marker to the original commit, not just an equal graph payload."""
    from .versioning.models import CommitChange, ProjectCommit

    graph = record["graph_key"]
    if receipts is None:
        receipts = _receipts(s, pid, graph, key)
    marker = tree.record(tree.find(pid, root, "workspace", GRAPH_WORKSPACE))
    origin = review_origin(marker, graph, key)
    if origin is None:
        if receipts:
            return _legacy_block(s, tree, pid, aid, record, key, source_ref, receipts, orders=legacy_orders)
        return None
    if (origin.get("analysis_set_id") != aid or origin.get("binding") != _binding(record, key)
            or type(origin.get("sequence")) is not int or not 0 < origin["sequence"] < 2**63
            or not origin.get("frontier")):
        return "order_unproven"
    row = s.execute(select(CommitChange.after_ref, ProjectCommit.root_hash).join(
        ProjectCommit, ProjectCommit.id == CommitChange.commit_id,
    ).where(
        CommitChange.project_id == pid, CommitChange.collection == "graphs", CommitChange.stable_id == graph,
        CommitChange.sequence == origin["sequence"], ProjectCommit.sequence == CommitChange.sequence,
        ProjectCommit.analysis_set_id == aid, ProjectCommit.project_id == pid,
        ProjectCommit.kind == "graph.gap_status", ProjectCommit.restore_source_id.is_(None),
    )).one_or_none()
    if not row or not row.after_ref or tree.find(pid, row.root_hash, "graphs", graph) != row.after_ref:
        return "order_unproven"
    original_marker = tree.find(pid, row.root_hash, "workspace", GRAPH_WORKSPACE)
    if not original_marker or review_origin(tree.record(original_marker), graph, key) != origin:
        return "order_unproven"
    source = tree.record(row.after_ref)
    if key not in source.get("gap_judgments", {}) or _binding(source, key) != origin["binding"]:
        return "order_unproven"
    if "observed" in origin:
        observed = origin["observed"]
        if not isinstance(observed, list) or not all(isinstance(d, str) for d in observed):
            return "order_unproven"
        seen = set(observed)
        original = [r for r in receipts if sha(canonical(r)) in seen]
        if ([sha(canonical(r)) for r in original] != observed or sha(canonical(original)) != origin["frontier"]):
            return "order_unproven"
    if origin["frontier"] != sha(canonical(receipts)):
        # A digest-only marker also changes when a prior receipt disappears.
        # Only a verified subset above proves that new receipts were added.
        return "later_receipt" if receipts and "observed" in origin else "order_unproven"
    return None
