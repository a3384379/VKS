"""Exercise the actual final-body and dependency limits during background binding."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select
from vks_api import knowledge_reference_review as review
from vks_api.document_references import DocumentReferenceService
from vks_api.knowledge_autopilot import control
from vks_api.knowledge_maintenance import reconcile_watches
from vks_api.knowledge_maintenance_contracts import AutopilotCommand
from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun as Run
from vks_api.models import Job, KnowledgeOriginEvent, now
from vks_api.service import DomainError

from tests.documents import test_knowledge_maintenance as k

materials = k.materials
pilot = k.pilot
use_test_data_directory = k.use_test_data_directory


def _check(ws, version=0, operation="check"):
    service, owner, pid, aid, _ = ws
    status = control(
        service,
        owner,
        pid,
        aid,
        AutopilotCommand(
            operation=operation,
            analysis_set_id=aid,
            expected_version=version,
        ),
        str(uuid4()),
    )
    return status["recent"][0]["job_id"]


def _run(service, jid):
    for _ in range(10):
        k.reconcile(service)
        k.execute_job(service, jid)
        with service.db() as s:
            job = s.get(Job, jid)
            assert job.state == "succeeded", job.error_json
            state = s.get(Run, job.input_json["run_id"]).checkpoint_json
        yield state
        if not state.get("continuation"):
            return
        with service.db() as s:
            s.get(KnowledgeOriginEvent, state["continuation"]).created_at = now()
        k.dispatch_events(service)
        with service.db() as s:
            jid = s.scalar(select(Run.job_id).where(Run.event_id == state["continuation"]))
        assert jid
    pytest.fail("maintenance did not converge")


def _setup(pilot, monkeypatch, counts, padding=""):
    owner, service, aid, pid, *_ = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    files = {"policy.md": "# Payment policy\n\nCollect the receipt."}
    parts = []
    for i, count in enumerate(counts):
        target = "Guide 0" if i == 3 else "Payment policy"
        text = f"# Guide {i}\n\n[{target}](lost{i}.md)\n\n" + (padding[i] if isinstance(padding, list) else padding)
        for _ in range(count):
            index = len(parts)
            text += f"\n\n[section](details.md#Section{index})"
            parts.append(f"## Section{index}\n\nFact {index}.")
        files[f"guide{i}.md"] = text
    if parts:
        files["details.md"] = "# Details\n\n" + "\n\n".join(parts)
    k.install(ws, files)
    k.test_business_graph_gap_ai.configure(service, pid)
    calls = []

    def answer(config, body):
        data = json.loads(body["input"][1]["content"])
        calls.append(data["source"])
        choice = next(i["id"] for i in data["candidates"] if i["document"] == data["link"])
        return k.response_for({"candidate": choice, "reason": "Exact match."}, config["protocol"], (20, 10), ())

    monkeypatch.setattr(k.ai_gateway, "request_model", answer)
    return ws, calls


def _unresolved(ws):
    service, owner, pid, aid, _ = ws
    return DocumentReferenceService(service).check(owner, pid, {"analysis_set_id": aid})["summary"][
        "unresolved_reference_count"
    ]


def test_recover_old_overflow_and_split_actual_dependencies(pilot, monkeypatch):
    ws, calls = _setup(pilot, monkeypatch, [68, 68, 67, 67])
    service = ws[0]
    assert _unresolved(ws) == 4

    # Reproduce the historical behavior: one attempt to prepare all four
    # writes, with no checkpoint of a change set on dependency overflow.
    def previous_prepare(service, actor, pid, aid, version, run_id, origin, changes):
        review.ChangeSetService(service).prepare(
            actor,
            pid,
            {"analysis_set_id": aid, "expected_selection_version": version, "mode": "atomic", "writes": changes},
            "old." + run_id,
            origin=origin,
        )
        pytest.fail("expected dependency overflow")

    with monkeypatch.context() as patch:
        patch.setattr(review, "_prepare_batch", previous_prepare)
        patch.setattr("vks_api.knowledge_maintenance_run.continue_when_idle", lambda *args: None)
        [failed] = _run(service, _check(ws))
    assert failed["steps"][-1]["code"] == "VKS_LIMIT_EXCEEDED"
    assert len(failed["reference_choices"]) == 4
    states = list(_run(service, _check(ws, 1)))
    writes = [state for state in states if state.get("reference_writes")]
    assert [state["reference_writes"] for state in writes] == [2, 2]
    assert len(writes[0]["reference_choices"]) == 2 and not writes[1].get("reference_choices")
    assert states[-1]["totals"]["references_fixed"] == 4
    assert _unresolved(ws) == 0
    assert calls == [f"Guide {i}" for i in range(4)]


def test_individual_dependency_overflow_is_visible_and_next_source_is_repaired(pilot, monkeypatch):
    ws, calls = _setup(pilot, monkeypatch, [256, 0])
    assert _unresolved(ws) == 2
    states = list(_run(ws[0], _check(ws)))
    assert any(
        step.get("code") == "VKS_LIMIT_EXCEEDED" and step["state"] == "waiting_input"
        for state in states
        for step in state.get("steps", [])
    )
    assert states[-1]["attention"] and states[-1]["totals"]["references_fixed"] == 1
    assert _unresolved(ws) == 1
    assert calls == ["Guide 0", "Guide 1"]


def test_final_body_overflow_and_replay_after_prepare(pilot, monkeypatch):
    ws, calls = _setup(pilot, monkeypatch, [0, 0, 0, 0], "文件内容" * 45000)
    original = review._prepare_batch

    def replay(*args):
        first = original(*args)
        second = original(*args)
        assert first[0]["change_set_id"] == second[0]["change_set_id"]
        return second

    monkeypatch.setattr(review, "_prepare_batch", replay)
    states = list(_run(ws[0], _check(ws)))
    assert [state["reference_writes"] for state in states if state.get("reference_writes")] == [2, 2]
    assert _unresolved(ws) == 0
    assert calls == [f"Guide {i}" for i in range(4)]


def test_non_limit_errors_are_not_partitioned(monkeypatch):
    def reject(*args, **kwargs):
        raise DomainError("VKS_FORBIDDEN", "no access", 403)

    monkeypatch.setattr(review.ChangeSetService, "prepare", reject)
    with pytest.raises(DomainError, match="no access"):
        review._prepare_batch(None, None, None, None, 1, "run", None, [{}, {}])


def test_enabled_watch_revalidates_old_choices_and_rejects_stale_and_restricted(pilot, monkeypatch):
    ws, calls = _setup(pilot, monkeypatch, [0, 0, 0])
    service = ws[0]

    def overflow(*args):
        raise DomainError("VKS_LIMIT_EXCEEDED", "dependencies", 413)

    with monkeypatch.context() as patch:
        patch.setattr(review, "_prepare_batch", overflow)
        patch.setattr("vks_api.knowledge_maintenance_run.continue_when_idle", lambda *args: None)
        jid = _check(ws, operation="enable")
        [failed] = _run(service, jid)
    assert len(failed["reference_choices"]) == 3
    with service.db() as s:
        run = s.get(Run, s.get(Job, jid).input_json["run_id"])
        first = next(iter(failed["reference_choices"]))
        failed["reference_choices"][first]["fingerprint"] = "0" * 64
        run.checkpoint_json = failed
        s.flush()
        reconcile_watches(service, s)
        s.flush()
        event = s.scalars(
            select(KnowledgeOriginEvent).where(
                KnowledgeOriginEvent.project_id == ws[2], KnowledgeOriginEvent.kind == "watch_catchup"
            )
        ).one()
        assert event.inputs_json["reference_recovery"] == run.id
        event_id = event.id
    k.dispatch_events(service)
    with service.db() as s:
        next_jid = s.scalar(select(Run.job_id).where(Run.event_id == event_id))
    assert next_jid
    original = review._may_send

    def check_permission(s, service, actor, pid, revision, config):
        return revision.name != "Guide 1" and original(s, service, actor, pid, revision, config)

    monkeypatch.setattr(review, "_may_send", check_permission)
    states = list(_run(service, next_jid))
    assert sum(step.get("code") == "VKS_EVIDENCE_STALE" for state in states for step in state.get("steps", [])) == 2
    assert states[-1]["totals"]["references_fixed"] == 1 and states[-1]["attention"]
    assert _unresolved(ws) == 2
    assert calls == ["Guide 0", "Guide 1", "Guide 2"]


def test_one_oversized_draft_is_skipped_before_model_call(pilot, monkeypatch):
    ws, calls = _setup(pilot, monkeypatch, [0, 0], ["中文" * 170000, ""])
    assert _unresolved(ws) == 2
    states = list(_run(ws[0], _check(ws)))
    assert states[-1]["attention"] and states[-1]["totals"]["references_fixed"] == 1
    assert any(step.get("code") == "VKS_LIMIT_EXCEEDED" for state in states for step in state.get("steps", []))
    assert _unresolved(ws) == 1
    assert calls == ["Guide 1"]


def test_changed_model_policy_before_prepare_receipt_does_not_apply(pilot, monkeypatch):
    ws, calls = _setup(pilot, monkeypatch, [0])
    original = review._prepare_batch

    def change_policy(*args):
        result = original(*args)
        with ws[0].db() as s:
            policy = s.scalar(select(k.ai_gateway.ModelPolicy).where(k.ai_gateway.ModelPolicy.project_id == ws[2]))
            policy.settings = {**policy.settings, "model_id": "changed-model"}
        return result

    monkeypatch.setattr(review, "_prepare_batch", change_policy)
    [state] = _run(ws[0], _check(ws))
    assert state["state"] == "conflict" and state["steps"][-1]["code"] == "VKS_EVIDENCE_STALE"
    assert not state.get("change_set_id") and _unresolved(ws) == 1
    assert calls == ["Guide 0"]


@pytest.mark.parametrize("change", ["model", "permission"])
def test_recheck_reference_authority_during_apply(pilot, monkeypatch, change):
    ws, calls = _setup(pilot, monkeypatch, [0])
    original = review.ChangeSetService.apply

    def change_before_commit(*args, **kwargs):
        if change == "model":
            with ws[0].db() as s:
                policy = s.scalar(select(k.ai_gateway.ModelPolicy).where(k.ai_gateway.ModelPolicy.project_id == ws[2]))
                policy.settings = {**policy.settings, "model_id": "changed-model"}
        else:
            monkeypatch.setattr(review, "_may_send", lambda *args: False)
        return original(*args, **kwargs)

    monkeypatch.setattr(review.ChangeSetService, "apply", change_before_commit)
    [state] = _run(ws[0], _check(ws))
    assert state["state"] == "conflict" and not state.get("new_revision_ids")
    assert state["change_set_id"] and _unresolved(ws) == 1
    assert calls == ["Guide 0"]


@pytest.mark.parametrize("failure", ["once", "always", "timeout"])
def test_unsent_last_reference_keeps_limits_across_windows(pilot, monkeypatch, failure):
    owner, service, aid, pid, *_ = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    links = [f"Payment policy {index}" for index in range(8)]
    k.install(ws, {
        "guide.md": "# Guide\n\n" + "\n\n".join(f"[{label}](lost{i}.md)" for i, label in enumerate(links)),
        "policy.md": "# Payment policy\n\nCollect the receipt.",
    })
    k.test_business_graph_gap_ai.configure(service, pid)
    attempts = []

    def answer(config, body):
        data = json.loads(body["input"][1]["content"])
        attempts.append(data["link"])
        if attempts[-1] == links[-1] and (failure != "once" or len(attempts) == len(links)):
            error = DomainError if failure == "timeout" else k.ai_gateway.ModelNotSent
            raise error("VKS_DEPENDENCY_UNAVAILABLE", "offline", 503, retryable=True)
        choice = next(i["id"] for i in data["candidates"] if i["document"] == "Payment policy")
        return k.response_for({"candidate": choice, "reason": "Verified."}, config["protocol"], (20, 10), ())

    monkeypatch.setattr(k.ai_gateway, "request_model", answer)
    jid = _check(ws)
    windows = []
    for _ in range(12):
        k.reconcile(service)
        k.execute_job(service, jid)
        with service.db() as s:
            job = s.get(Job, jid)
            state = s.get(Run, job.input_json["run_id"]).checkpoint_json
            assert state.get("model_calls", 0) <= 8
            if job.state == "retry_wait":
                assert len(state["reference_choices"]) == 7
                job.lease_until = now()
                continue
            windows.append(state.get("model_calls", 0))
            if not state.get("continuation"):
                break
            assert job.state == "succeeded", job.error_json
            s.get(KnowledgeOriginEvent, state["continuation"]).created_at = now()
        k.dispatch_events(service)
        with service.db() as s:
            jid = s.scalar(select(Run.job_id).where(Run.event_id == state["continuation"]))
        assert jid
    else:
        pytest.fail("reference retry did not converge")
    assert attempts[:7] == links[:7] and windows[0] == 8
    assert sum(windows) == len(attempts)
    if failure == "once":
        assert attempts == [*links, links[-1]] and job.state == "succeeded"
        assert _unresolved(ws) == 0 and state["totals"]["references_fixed"] == 8
        assert state["totals"]["reference_tokens"] == 8 * 30
    else:
        assert attempts == [*links, *([links[-1]] * (3 if failure == "always" else 0))]
        assert job.state == "failed" and _unresolved(ws) == 8
