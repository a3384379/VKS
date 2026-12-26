"""Deferred startup checks share spare maintenance slots. Never enqueue a model job."""

import logging
from dataclasses import dataclass, replace
from time import monotonic

from sqlalchemy import select

from .ai_gateway import ModelPolicy
from .materials import StudioWorkspace
from .models import Idempotency
from .reading import ReadingService

log = logging.getLogger(__name__)
_REASONS = {"inflight", "model_policy_unavailable", "changed", "lock_conflict"}
_MAX_RECHECKS = 5


@dataclass(frozen=True)
class _Pending:
    project: str
    workspace: str
    reasons: frozenset[str]
    due: float
    delay: int = 5
    checks: int = 0
    slots: frozenset[str] = frozenset()
    waits: int = 0

    def later(self, **changes):
        if self.waits >= 16:
            log.warning("Deferred review recovery waiting limit reached")
            return None
        delay = min(self.delay * 2, 300)
        return replace(self, waits=self.waits + 1, delay=delay, due=monotonic() + delay, **changes)


def _reasons(report):
    if not report.get("deferred") or report.get("errors") or report.get("incomplete"):
        return frozenset()
    # An uncertain send alone cannot become retryable by waiting.
    return frozenset(name for name in _REASONS if report.get(name))


def _recheck(service, item):
    from .graph_review_maintenance import reconcile_reviews

    try:
        if service.stop.is_set():
            return
        with ReadingService(service).db() as s:
            workspace = s.get(StudioWorkspace, item.project)
            if not workspace or workspace.analysis_set_id != item.workspace:
                return
            if item.slots and item.reasons == {"inflight"}:
                held = set(s.scalars(select(Idempotency.key).filter_by(
                    project_id=item.project, operation="graph.gaps.inflight",
                ).where(Idempotency.key.in_(item.slots))))
                if held == item.slots:
                    return item.later()
            if "model_policy_unavailable" in item.reasons:
                policy = s.scalar(select(ModelPolicy.settings).filter_by(project_id=item.project)) or {}
                if not (policy.get("enabled") and policy.get("allow_external") and policy.get("model_id")):
                    return item.later()
        if service.stop.is_set():
            return
        # Rebuild authorization, live inputs and provenance. The startup scan
        # supplies only the scope and wait reason, never a write plan.
        result = reconcile_reviews(service, project_id=item.project, expected_analysis_set_id=item.workspace, apply=True)
        reasons = _reasons(result)
        if reasons and item.checks + 1 < _MAX_RECHECKS:
            return item.later(reasons=reasons, checks=item.checks + 1, slots=frozenset())
        log.info("Deferred graph review recovery %s", result)
    except Exception:
        log.exception("Deferred graph review recovery stopped")


class ReviewRetry:
    """One consumer per dispatcher. Restart always rebuilds the queue from live state."""

    def __init__(self):
        self.collecting = True
        self.pending = {}
        self.running = None

    def record(self, pid, counts, *, aid, slots=()):
        if self.collecting and (reasons := _reasons(counts)):
            self.pending[pid] = _Pending(pid, aid, reasons, monotonic() + 5, slots=frozenset(slots))

    def dispatch(self, service, submit):
        if self.collecting or not (self.pending or self.running):
            return
        with service.pipeline_lock:
            if service.stop.is_set():
                return
            active = service.maintenance_futures
            if self.running:
                pid, future = self.running
                if not future.done():
                    return
                self.running = None
                if active.get(pid) is future:
                    del active[pid]
                if not future.cancelled() and (next_item := future.result()):
                    self.pending[pid] = next_item
            if len(active) >= 2:
                return
            now = monotonic()
            for pid, item in self.pending.items():
                if item.due <= now and pid not in active:
                    self.running = pid, submit(service, pid, _recheck, service, item)
                    del self.pending[pid]
                    return
