"""Give an authorized Studio window one durable graph-analysis step at a time."""

from sqlalchemy import select

from .chatgpt_plan import current_selection
from .graph_evolution_extraction import model_config
from .graph_evolution_models import GraphEvolutionChapter, GraphEvolutionModelFlight, GraphEvolutionRun
from .models import Credential, Job, now
from .service import DomainError, canonical, future, sha

WINDOW_LEASE_SECONDS = 210


def window_id(actor, token):
    if not actor.human or not actor.credential_id or token is None:
        raise DomainError("VKS_INVALID_SCOPE", "请在已授权的 Studio 窗口开始模型分析", 409)
    return sha(str(token))


def window_config(s, actor, pid, scope):
    credentials = s.get(Credential, scope["credential_id"], populate_existing=True)
    if (
        credentials is None or credentials.kind != "session" or credentials.actor_id != actor.id
        or credentials.revoked or credentials.expires_at <= now()
    ):
        raise DomainError("VKS_FORBIDDEN", "原 Studio 登录已失效", 403)
    selected = current_selection(actor, pid)
    if not selected:
        raise DomainError("VKS_CHATGPT_RECONNECT", "请在原 Studio 窗口恢复本次分析所用的 Codex 授权", 409)
    return model_config(s, pid, selected)


def recover_model_claim(s, flight):
    from .ai_gateway import ModelLedger, ModelUsage

    usage = s.scalar(select(ModelUsage).where(ModelUsage.id == flight.usage_id).with_for_update())
    if usage and usage.state == "reserved":
        ledger = s.scalar(select(ModelLedger).where(ModelLedger.id == usage.ledger_id).with_for_update())
        ledger.reserved_tokens -= usage.reservation_tokens
        ledger.reserved_cost_micro -= usage.reservation_cost_micro
        if flight.sent:
            ledger.spent_tokens += usage.reservation_tokens
            ledger.spent_cost_micro += usage.reservation_cost_micro
            usage.input_tokens = usage.reservation_tokens
            usage.cost_micro = usage.reservation_cost_micro
        usage.state = "uncertain" if flight.sent else "not_sent"


def recover_model_flights(s, run_id):
    flights = s.scalars(select(GraphEvolutionModelFlight).where(GraphEvolutionModelFlight.run_id == run_id))
    for flight in flights:
        chapter = s.get(GraphEvolutionChapter, (run_id, flight.section_id))
        recover_model_claim(s, flight)
        if flight.sent:
            flight.uncertain = True
            if chapter.state == "model_inflight":
                chapter.state = "outcome_unknown"
                chapter.error_code = "VKS_MODEL_OUTCOME_UNKNOWN"
        else:
            if chapter.state == "model_inflight":
                chapter.state = "queued"
            s.delete(flight)
    s.flush()


def pending_chapters(s, run_id):
    return s.scalar(select(GraphEvolutionChapter.section_id).where(
        GraphEvolutionChapter.run_id == run_id, GraphEvolutionChapter.state.in_(("queued", "model_inflight")),
    ).limit(1))


def park_window_job(s, job):
    run_id = job.input_json["run_id"]
    recover_model_flights(s, run_id)
    if job.cancel_requested:
        job.state, job.stage = "cancelled", "CANCELLED"
    elif pending_chapters(s, run_id):
        job.state, job.stage = "paused", "WAITING_WINDOW"
    else:
        job.state, job.stage = "succeeded", "COMPLETE"
        job.result_json = {"run_id": run_id}
    job.lease_until = None
    job.updated_at = now()


def window_step(scan, actor, pid, identity, token, key):
    from .graph_evolution_runs import ScanWorker, require_run_enabled

    require_run_enabled()
    window_hash = window_id(actor, token)
    with scan.evolution.authoring.generator._write_session(pid) as s:
        run = scan.row(s, actor, pid, identity, owned=True)
        scope = run.scope.get("window")
        if not scope or (scope["id"], scope["credential_id"]) != (window_hash, actor.credential_id):
            raise DomainError("VKS_FORBIDDEN", "请在最初开始分析的 Studio 窗口继续", 403)
        config = window_config(s, actor, pid, scope)
        if sha(canonical(config)) != run.scope["config_hash"]:
            raise DomainError("VKS_VERSION_CONFLICT", "当前模型或资料外发设置已变化，请重新开始分析", 412)

        job = s.scalar(select(Job).where(Job.id == run.job_id).with_for_update())
        claimed = False

        def claim():
            nonlocal claimed
            if job.state in ("running", "cancelling"):
                if job.lease_until and job.lease_until > now():
                    return {"attempt": None}
                park_window_job(s, job)
            if not pending_chapters(s, run.id):
                return {"attempt": None}
            job.state, job.stage = "running", "EXTRACTING"
            job.attempt += 1
            job.cancel_requested = False
            job.error_json = {}
            job.updated_at = now()
            job.lease_until = future(WINDOW_LEASE_SECONDS)
            claimed = True
            return {"attempt": job.attempt}

        receipt = scan.service.idem(s, actor, pid, "graph.evolution.window.step", key, {"id": run.id}, claim)
        job_id, run_id = job.id, run.id
    if claimed:
        from .graph_scan_metrics import measure_scan

        try:
            with measure_scan(scan.service, "window", receipt["attempt"]):
                ScanWorker(scan, pid, run_id, job_id, receipt["attempt"], window=True).prepare()
        finally:
            with scan.service.db() as s:
                job = s.scalar(select(Job).where(Job.id == job_id).with_for_update())
                run = s.get(GraphEvolutionRun, run_id)
                if run and job and run.job_id == job.id and job.attempt == receipt["attempt"] and job.state in ("running", "cancelling"):
                    park_window_job(s, job)
    return scan.read(actor, pid, identity)
