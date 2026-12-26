"""Offline, model-free reconciliation of archived decisions in live graph selections."""

import logging
from collections import Counter, defaultdict
from copy import deepcopy
from itertools import batched

from sqlalchemy import select

from .assessment_inheritance import history_links, review_index, review_pins, with_history
from .business_graph_gap_ai import gap_model_config
from .business_graph_generation import GraphGenerator
from .business_graphs import BusinessGraphService
from .graph_gap_review import GapReview, prepare
from .graph_proofs import compact, proof_map
from .graph_review_identity import review_selection
from .graph_review_recovery import historical_decision, recoverable
from .identity import UserIdentity
from .jobs import current_actor
from .materials import StudioWorkspace
from .models import Artifact, Idempotency, Project
from .service import DomainError, canonical, sha
from .versioning.graphs import update_graph_workspace

log = logging.getLogger(__name__)


def _owner(service, s, pid):
    project = s.get(Project, pid)
    if (not project or project.status != "active" or project.owner_id != service.owner_id
            or not s.get(UserIdentity, service.owner_id)):
        raise DomainError("VKS_FORBIDDEN", "工作区不属于当前实例所有者", 403)
    actor = current_actor(service, service.owner_id, pid, s)
    for scope in ("knowledge:read", "knowledge:edit"):
        service.require(s, actor, pid, scope)
    return actor


def _busy(s, pid, record):
    slots = s.execute(select(Idempotency.operation, Idempotency.key, Idempotency.payload_hash).where(
        Idempotency.project_id == pid, Idempotency.operation.in_(("graph.gaps.inflight", "graph.gaps.uncertain"))))
    blocked = {}
    for operation, slot, payload in slots:
        if operation == "graph.gaps.uncertain":
            blocked[payload] = "uncertain_send"
        else:
            blocked.setdefault(slot, "inflight")
    if not blocked:
        return {}
    return {gap: reason for gap, identity in record.get("gap_ids", {}).items()
            for value in (identity, gap) if (reason := blocked.get(sha(canonical([record["graph_key"], value]))))}


def _business_error(exc, counts, n=1):
    if exc.code not in {"VKS_INVALID_EVIDENCE", "VKS_TARGET_UNAVAILABLE", "VKS_NOT_FOUND",
                        "VKS_CONTENT_PRUNED", "VKS_FORBIDDEN", "VKS_INVALID_SCOPE"}:
        raise exc
    counts[exc.code] += n


def _inspect(graphs, s, actor, pid, aid, record, keys, counts, busy):
    service = graphs.links.service
    graph = record["graph_key"]
    approved = {}
    if not keys:
        return approved
    try:
        config = gap_model_config(service, actor, pid, session=s)
    except DomainError as exc:
        if exc.code != "VKS_MODEL_NOT_CONFIGURED":
            raise
        counts["model_policy_unavailable"] += len(keys)
        counts["deferred"] += len(keys)
        return approved
    pending = []
    identities = record["gap_ids"]
    frequency = Counter(identities.values())
    for key in keys:
        identity = identities[key]
        if frequency[identity] != 1:
            counts["ambiguous_identity"] += 1
        elif key in busy:
            counts[busy[key]] += 1
            counts["deferred"] += 1
        else:
            pending.append(key)

    def batch(group):
        try:
            form = GapReview(analysis_set_id=aid, graph_key=graph, gap_ids=[identities[k] for k in group])
            prepared = prepare(graphs, s, actor, pid, form, config)
        except DomainError as exc:
            # A stale or inaccessible question may block a multi-question prepare.
            if exc.code in {"VKS_OBJECT_CORRUPT", "VKS_STORAGE_ERROR"}:
                raise
            if len(group) > 1:
                for key in group:
                    batch([key])
            else:
                _business_error(exc, counts)
            return
        if prepared[1] != record:
            counts["changed"] += len(group)
            counts["deferred"] += len(group)
            return
        for key in group:
            if key not in prepared[2]:
                counts["unavailable"] += 1
                continue
            try:
                decision = historical_decision(graphs, s, actor, pid, form, prepared, key, diagnostics=counts)
            except DomainError as exc:
                _business_error(exc, counts)
                continue
            if decision:
                approved[key] = decision
            else:
                counts["unproven"] += 1

    for group in batched(pending, 120):
        batch(group)
    return approved


def _apply(graphs, pid, aid, record, approved, links, backfill=None):
    """Fence the selection and repeat authorization and evidence checks under the writer lock."""
    service = graphs.links.service
    with GraphGenerator(graphs)._write_session(pid) as s:
        actor = _owner(service, s, pid)
        selected = graphs._selected_graphs(s, actor, pid, None, aid)
        if not selected:
            return 0, 0
        tree, root = selected
        ref = tree.find(pid, root, "graphs", record["graph_key"])
        if not ref or tree.record(ref) != record:
            return 0, 0
        if backfill:
            normalized = review_selection(service, s, pid, record)
            if normalized.get("gap_ids") != backfill or _busy(s, pid, normalized):
                return 0, 0
        busy = _busy(s, pid, record)
        checked = _inspect(graphs, s, actor, pid, aid, record, approved, Counter(), busy)
        index = review_index(tree, pid, root)
        fresh = history_links(service, s, actor, pid, record, index, exclude=busy) if links else {}
        linked = {k: pin for k, pin in links.items() if fresh.get(k) == pin and k not in checked}
        entries = with_history(index, record, linked) if linked else {}
        repaired = deepcopy(normalized if backfill else record)
        identities = []
        for key, decision in checked.items():
            if decision != approved[key]:
                continue
            proof = compact(decision["members"])
            field = "auto_resolved_gaps" if isinstance(proof, str) else "gap_proof_sets"
            repaired.setdefault(field, {})[key] = proof
            repaired.setdefault("gap_judgments", {})[key] = decision
            for field in ("gap_reviews", "gap_statuses"):
                repaired.get(field, {}).pop(key, None)
            identities.append(record["gap_ids"][key])
        if not identities and not linked and not backfill:
            return 0, 0
        receipt = update_graph_workspace(service, s, pid, actor.id, [repaired] if identities or backfill else [],
                                         review_entries=entries, kind="graph.review.restore")
        if not receipt or receipt.get("no_op"):
            raise DomainError("VKS_VERSION_CONFLICT", "工作区已变化，未恢复历史判断", 412)
        service.audit(s, actor, pid, "graph.review.restore", record["revision_id"],
                      metadata={"gap_ids": identities, "history_linked": len(linked), "identity_only": bool(backfill),
                                "commit_id": receipt["commit_id"], "model_calls": 0})
        check = {
            "graph": record["graph_key"], "root": receipt["root_hash"],
            "record": sha(canonical(repaired)), "entries": {k: sha(canonical(v)) for k, v in entries.items()},
        }
        s.add(Idempotency(project_id=pid, actor_id=actor.id, operation="graph.restore.check",
                          key=receipt["commit_id"], payload_hash=sha(canonical(check)), response_json=check))
    _verify_commit(graphs, pid, receipt["commit_id"])
    return (1 if backfill else len(identities)), len(linked)


def _verify_commit(graphs, pid, cid):
    """Persist the verification obligation with the commit. Never verify a newer head."""
    from .versioning.models import ProjectCommit
    from .versioning.state_tree import StateTree

    service = graphs.links.service
    try:
        with GraphGenerator(graphs)._write_session(pid) as s:
            _owner(service, s, pid)
            obligation = s.scalar(select(Idempotency).filter_by(
                project_id=pid, operation="graph.restore.check", key=cid, actor_id=service.owner_id))
            if not obligation:  # Another consumer has verified this immutable commit.
                return
            check = obligation.response_json
            commit = s.get(ProjectCommit, cid)
            tree = StateTree.for_read(service.objects, s)
            if (obligation.payload_hash != sha(canonical(check)) or not commit or commit.project_id != pid
                    or commit.root_hash != check["root"] or commit.kind != "graph.review.restore"):
                raise ValueError("restore commit mismatch")
            record = tree.record(tree.find(pid, commit.root_hash, "graphs", check["graph"]))
            index = review_index(tree, pid, commit.root_hash)
            if (sha(canonical(record)) != check["record"] or any(
                    sha(canonical(index.get(k))) != digest for k, digest in check["entries"].items())):
                raise ValueError("restore selection mismatch")
            s.delete(obligation)
    except Exception as error:
        raise DomainError("VKS_RESTORE_UNVERIFIED", "恢复已提交，回读未确认，已暂停后续写入", 409) from error


def _candidates(record, counts):
    proofs = proof_map(record)
    ids = record.get("gap_ids", {})
    judgments = record.get("gap_judgments", {})
    keys = set(ids) | set(proofs) | set(judgments)
    for field in ("gap_reviews", "gap_invalidations", "gap_statuses", "review_history"):
        keys.update(record.get(field, {}))
    counts["questions_checked"] += len(keys)
    candidates = []
    anomalies = set()
    for key in sorted(keys):
        review = record.get("gap_reviews", {}).get(key)
        if key in record.get("gap_invalidations", {}):
            reason = "invalidated"
        elif key in judgments:
            decision = judgments[key]
            if (decision.get("answerability") != "answerable" or decision.get("supplements")
                    or (decision.get("members") and compact(decision["members"]) == proofs.get(key))):
                continue
            reason = "proof_mismatch"
        elif review == "scope_changed":
            reason = "scope_changed"
        elif review == "proof_changed":
            if not record.get("previous_graph_ref"):
                reason = "missing_parent"
            elif not ids.get(key):
                reason = "missing_identity"
            elif recoverable(record, key):
                candidates.append(key)
                continue
            else:
                reason = "history"
        elif key in record.get("review_history", {}) and key not in proofs:
            reason = "history"
        else:
            continue
        counts[reason] += 1
        anomalies.add(key)
    anomalies.update(candidates)
    counts["candidates"] += len(candidates)
    counts["anomalies"] += len(anomalies)
    return candidates, anomalies


def _fault(counts, exc):
    if isinstance(exc, DomainError):
        counts[exc.code] += 1
        if exc.code in {"VKS_VERSION_CONFLICT", "VKS_STATE_CONFLICT"}:
            counts["deferred"] += 1
            counts["lock_conflict"] += 1
            return
        if exc.code in {"VKS_OBJECT_CORRUPT", "VKS_STORAGE_ERROR"}:
            counts["storage_error"] += 1
    counts["errors"] += 1
    counts["incomplete"] += 1


def reconcile_reviews(service, *, apply=False, project_id=None, expect_plan=None, expected_analysis_set_id=None, repair_identities=False):
    """Rebuild each plan from authorized live selections. Do not dispatch a model."""
    from .knowledge_assessments import ASSESSMENT_KIND

    graphs = BusinessGraphService(service)
    counts = Counter(scanned=0, questions_checked=0, anomalies=0, candidates=0, eligible=0, restored=0,
                     errors=0, changed=0, history_eligible=0, history_linked=0, deferred=0, incomplete=0)
    with graphs.reading.db() as s:
        query = select(Project.id, StudioWorkspace.analysis_set_id).join(
            StudioWorkspace, StudioWorkspace.project_id == Project.id,
        ).where(Project.status == "active", Project.owner_id == service.owner_id)
        if project_id:
            query = query.where(Project.id == project_id)
        if expected_analysis_set_id is not None:
            query = query.where(StudioWorkspace.analysis_set_id == expected_analysis_set_id)
        projects = s.execute(query.order_by(Project.id)).all()
        pending_checks = s.execute(select(Idempotency.project_id, Idempotency.key).filter_by(
            actor_id=service.owner_id, operation="graph.restore.check",
        ).where(Idempotency.project_id.in_([p for p, _ in projects]))).all()
    if apply:
        for project, cid in pending_checks:
            try:
                _verify_commit(graphs, project, cid)
                counts["verified_prior"] += 1
            except DomainError as error:
                _fault(counts, error)
                counts["unverified"] += 1
                apply = False
                break
    elif pending_checks:
        counts["unverified"] += len(pending_checks)
        counts["incomplete"] += 1
    if project_id and not projects:
        counts["incomplete"] += 1
    plans = []
    roots = []
    retry = getattr(service, "review_retry", None) if apply and project_id is None else None
    deferred = defaultdict(Counter)
    waiting_slots = defaultdict(set)

    def capture(pid, before):
        if retry is not None and (counts["deferred"] > before["deferred"] or counts["incomplete"] > before["incomplete"]):
            deferred[pid].update(counts - before)

    for pid, aid in projects:
        baseline = counts.copy()
        try:
            with graphs.reading.db() as s:
                actor = _owner(service, s, pid)
                selection = graphs._selected_graphs(s, actor, pid, None, aid)
                if not selection:
                    if project_id:
                        counts["incomplete"] += 1
                    continue
                tree, root = selection
                roots.append([pid, aid, root])
                index = review_index(tree, pid, root)
                subjects = set(s.execute(select(Artifact.metadata_json["graph_key"].as_string(),
                                                Artifact.metadata_json["gap_key"].as_string()).where(
                    Artifact.project_id == pid, Artifact.kind == ASSESSMENT_KIND)).tuples())
                pending = []
                for graph, record in tree.records(pid, root, "graphs"):
                    counts["scanned"] += 1
                    if record.get("graph_key") != graph or record.get("project_id") != pid:
                        raise DomainError("VKS_OBJECT_CORRUPT", "工作区图谱归属不一致", 409)
                    if repair_identities:
                        try:
                            normalized = review_selection(service, s, pid, record)
                        except DomainError as exc:
                            if exc.code != "VKS_STATE_CONFLICT":
                                raise
                            counts["ambiguous_identity"] += 1
                            counts["incomplete"] += 1
                            continue
                        ids = normalized.get("gap_ids", {})
                        counts["questions_checked"] += len(ids)
                        if normalized != record:
                            counts["missing_identity"] += len(ids.keys() - record.get("gap_ids", {}).keys())
                            if _busy(s, pid, normalized):
                                counts["deferred"] += 1
                                continue
                            plans.append((pid, aid, record, {}, {}, ids))
                        continue
                    keys, anomalies = _candidates(record, counts)
                    pins = review_pins(index, record).get("assessment_pins", {})
                    probe = record.get("previous_graph_ref") and any(
                        (graph, k) in subjects and k not in pins and k not in record.get("gap_judgments", {})
                        for k in record.get("gap_ids", {}))
                    if keys or probe:
                        pending.append((record, keys, probe, anomalies))
        except DomainError as exc:
            _fault(counts, exc)
            continue
        except Exception as exc:
            log.exception("Could not inspect graph workspace")
            _fault(counts, exc)
            continue
        finally:
            capture(pid, baseline)
        for record, keys, probe, anomalies in pending:
            baseline = counts.copy()
            try:
                with graphs.reading.db() as s:
                    actor = _owner(service, s, pid)
                    busy = _busy(s, pid, record)
                    for key, reason in busy.items():
                        if reason == "inflight" and (key in keys or probe):
                            waiting_slots[pid].add(sha(canonical([record["graph_key"], record["gap_ids"][key]])))
                    approved = _inspect(graphs, s, actor, pid, aid, record, keys, counts, busy)
                    links = history_links(service, s, actor, pid, record, index, exclude=approved) if probe else {}
                    counts["anomalies"] += len(links.keys() - anomalies)
                    for gap in links.keys() & busy.keys():
                        del links[gap]
                        if gap not in keys:
                            counts["deferred"] += 1
                            counts[busy[gap]] += 1
                counts["eligible"] += len(approved)
                counts["history_eligible"] += len(links)
                if approved or links:
                    plans.append((pid, aid, record, approved, links))
            except DomainError as exc:
                _fault(counts, exc)
            except Exception as exc:
                log.exception("Could not reconcile graph selection")
                _fault(counts, exc)
            finally:
                capture(pid, baseline)

    digest = sha(canonical(["review-plan-v3", repair_identities, service.owner_id, project_id, roots, plans, dict(counts)]))
    counts["blocked"] = max(0, counts["anomalies"] - counts["eligible"] - counts["history_eligible"]
                             - counts["deferred"] - counts["errors"])
    if expect_plan and expect_plan != digest:
        counts["plan_mismatch"] += 1
        counts["incomplete"] += 1
    elif apply:
        for position, plan in enumerate(plans):
            baseline = counts.copy()
            try:
                restored, linked = _apply(graphs, *plan)
                if restored or linked:
                    counts["committed"] += 1
                    counts["verified"] += 1
                if repair_identities:
                    counts["identities_repaired"] += restored * len(plan[5].keys() - plan[2].get("gap_ids", {}).keys())
                    counts["deferred"] += 1 - restored
                    continue
                counts["restored"] += restored
                counts["history_linked"] += linked
                changed = len(plan[3]) + len(plan[4]) - restored - linked
                counts["changed"] += changed
                counts["deferred"] += changed
            except DomainError as exc:
                _fault(counts, exc)
                if exc.code == "VKS_RESTORE_UNVERIFIED":
                    counts["committed"] += 1
                    counts["unverified"] += 1
                    counts["skipped_after_stop"] += len(plans) - position - 1
                    break
            except Exception as exc:
                log.exception("Could not reconcile graph selection")
                _fault(counts, exc)
            finally:
                capture(plan[0], baseline)
    scopes = dict(projects) if deferred else {}
    for pid, reasons in deferred.items():
        retry.record(pid, reasons, aid=scopes[pid], slots=waiting_slots[pid])
    counts["graphs_scanned"] = counts["scanned"]
    counts["decision_eligible"] = counts["eligible"]
    counts["failed"] = counts["errors"]
    return {**counts, "plan_digest": digest}


def startup_recovery(service):
    try:
        report = reconcile_reviews(service, apply=True)
    except Exception:
        log.exception("Graph review recovery unavailable")
        return {"errors": 1}
    if report["candidates"] or report["history_eligible"] or report["errors"] or report["deferred"]:
        log.info("Graph review recovery %s", report)
    return report
