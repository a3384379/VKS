"""Run the actual watch queue with controlled phase boundaries and failures."""

import pytest
from sqlalchemy import select
from vks_api import knowledge_document_review, knowledge_prototype_review, knowledge_reference_review
from vks_api.document_change_sets import ChangeSetService
from vks_api.knowledge_maintenance_models import KnowledgeMaintenanceRun as Run
from vks_api.models import Job, KnowledgeOriginEvent, now
from vks_api.service import DomainError

from tests.documents import test_knowledge_maintenance as k
from tests.documents.test_maintenance_recovery import setup

materials = k.materials
pilot = k.pilot
use_test_data_directory = k.use_test_data_directory


def _drain(service, jid):
    states = []
    for _ in range(12):
        k.reconcile(service)
        k.execute_job(service, jid)
        with service.db() as s:
            job = s.get(Job, jid)
            assert job.state == "succeeded", job.error_json
            row = s.get(Run, job.input_json["run_id"])
            state = row.checkpoint_json
            states.append(state)
            if not state.get("continuation"):
                return states
            event = s.get(KnowledgeOriginEvent, state["continuation"])
            assert event.inputs_json["once"]
            event.created_at = now()
        k.dispatch_events(service)
        with service.db() as s:
            jid = s.scalar(select(Run.job_id).where(Run.event_id == state["continuation"]))
            assert jid
    pytest.fail("unbounded watch continuation")


@pytest.mark.parametrize("failure", ["none", "limit", "stalled", "conflict"])
def test_reference_and_prototype_sweep(pilot, monkeypatch, failure):
    (service, *_), jid, _ = setup(pilot, monkeypatch, "check")
    order = []

    def references(executor, actor, pid, aid, origin, event, config, step):
        order.append("reference")
        attempt = order.count("reference")
        if failure == "limit":
            raise DomainError("VKS_LIMIT_EXCEEDED", "local document", 413)
        if failure == "conflict":
            raise DomainError("VKS_VERSION_CONFLICT", "stale selection", 412)
        if attempt > 1:
            with executor.reader.db() as s:
                _, run, *_ = executor._fence(s)
                assert run.checkpoint_json["reference_choices"] == {"saved": {"target": "test"}}
            assert event.inputs_json["prototype_tried"] == ["blocked"]
            assert event.inputs_json["prototype_failures"] == {"blocked": "NO_DIRECT_ANSWER"}
            assert event.inputs_json["renewal_attempts"] == {"blocked": {"corrected": True}}
        if attempt == 4 and failure != "stalled":
            executor._change(lambda s, j, r, a, c, cp: cp.pop("reference_choices"))
            return None, False
        executor._change(lambda s, j, r, a, c, cp: cp.update(
            reference_cursor="same" if failure == "stalled" else str(attempt),
            reference_choices={"saved": {"target": "test"}},
        ))
        return None, True

    def prototypes(executor, actor, pid, aid, version, step):
        order.append("prototype")
        if order.count("prototype") != 1:
            return False
        executor._change(lambda s, j, r, a, c, cp: cp.update(
            prototype_tried=["blocked"], prototype_failures={"blocked": "NO_DIRECT_ANSWER"},
            renewal_attempts={"blocked": {"corrected": True}},
            pending_snapshot=True, snapshot_version=version,
        ))
        executor._record_step(step("save_explanation"))
        return True

    monkeypatch.setattr(knowledge_reference_review, "review_references", references)
    monkeypatch.setattr(knowledge_prototype_review, "maintain_prototype", prototypes)
    monkeypatch.setattr(knowledge_document_review, "document_plan", lambda *args: order.append("document"))
    states = _drain(service, jid)
    last = states[-1]
    if failure == "conflict":
        assert order == ["reference"] and last["state"] == "conflict"
        return
    assert order[-1] == "document" and order.count("document") == 1
    assert not last.get("pending_snapshot")
    assert last["totals"]["save_snapshot"] == last["totals"]["save_explanation"] == 1
    if failure == "limit":
        assert order == ["reference", "prototype", "prototype", "document"]
        assert last["attention"]
    elif failure == "stalled":
        assert any(step.get("code") == "NO_PROGRESS" for state in states for step in state.get("steps", []))
    else:
        assert order == ["reference", "prototype", "reference", "prototype", "reference", "reference", "document"]


def test_last_document_change_rechecks_prototype_without_reopening_graph_or_documents(pilot, monkeypatch):
    (service, *_), jid, _ = setup(pilot, monkeypatch, "check")
    seen, calls = [], []

    def model(config, body):
        calls.append(1)
        return k.response_for({"decisions": [{"key": "q1", "answerability": "answerable",
                              "reason": "Exact answer", "quotes": [k.QUOTE]}]}, config["protocol"], (32, 32), ())

    monkeypatch.setattr(k.ai_gateway, "request_model", model)
    monkeypatch.setattr(knowledge_prototype_review, "maintain_prototype",
                        lambda executor, actor, pid, aid, version, step: seen.append(version))
    monkeypatch.setattr(knowledge_prototype_review, "verify_prototypes",
                        lambda *args: {"remaining_bindings": int(len(seen) == 1)})
    states = _drain(service, jid)
    assert len(states) == len(seen) == 2 and seen[0] < seen[1]
    assert len(calls) == states[-1]["totals"]["discover"] == 1
    assert states[-1]["totals"]["remaining_bindings"] == 0


@pytest.mark.parametrize("oversized", [False, True])
def test_document_limit_does_not_consume_later_question_or_misattribute_receipt(pilot, monkeypatch, oversized):
    owner, service, aid, pid, *_ = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    k.install(ws, {
        "first.md": "# First\n\n## Visible question?\n\nTODO",
        "second.md": "# Second\n\n## Visible question?\n\nTODO",
        "proof.md": "# Visible question\n\n" + k.QUOTE,
    })
    k.test_business_graph_gap_ai.configure(service, pid)
    from vks_api.knowledge_autopilot import control
    from vks_api.knowledge_maintenance_contracts import AutopilotCommand

    status = control(service, owner, pid, aid,
                     AutopilotCommand(operation="check", analysis_set_id=aid, expected_version=0), str(k.uuid4()))
    calls = []
    initial = {doc["entity_revision_id"] for doc in k.documents(ws).values()}
    original = ChangeSetService.prepare
    if oversized:
        from vks_api.documents import MAX_DRAFT_BYTES

        escaped = iter(["a" * (MAX_DRAFT_BYTES + 1), k.QUOTE])
        monkeypatch.setattr("vks_api.knowledge_maintenance_run._markdown_text", lambda text: next(escaped))

    def bounded(self, actor, project, payload, *args, **kwargs):
        calls.append(payload["writes"][0]["base_revision_id"])
        if not oversized and len(calls) == 1:
            raise DomainError("VKS_LIMIT_EXCEEDED", "oversized document", 413)
        return original(self, actor, project, payload, *args, **kwargs)

    monkeypatch.setattr(ChangeSetService, "prepare", bounded)
    monkeypatch.setattr(k.ai_gateway, "request_model", lambda config, body: k.response_for(
        {"decisions": [{"key": "q1", "answerability": "answerable", "reason": "Exact", "quotes": [k.QUOTE]}]},
        config["protocol"], (32, 32), (),
    ))
    [state] = _drain(service, status["recent"][0]["job_id"])
    assert state["attention"] and state["model_calls"] == 2
    assert len(calls) == len(set(calls)) == (1 if oversized else 2)
    assert sum(step.get("code") == "VKS_LIMIT_EXCEEDED" for step in state["steps"]) == 1
    current = {doc["entity_revision_id"] for doc in k.documents(ws).values()}
    assert initial - current == {calls[-1]} and state["new_revision_ids"][0] in current
    with service.db() as s:
        doc = s.get(k.Revision, state["new_revision_ids"][0])
        assert k.QUOTE in doc.content and doc.entity_id == s.get(k.Revision, calls[-1]).entity_id


@pytest.mark.parametrize("notes", [True, False])
def test_graph_batches_restore_checked_receipts_and_never_reuse_mutated_targets(monkeypatch, notes):
    from types import SimpleNamespace

    from vks_api import knowledge_graph_batches as batches

    state, attempts, rejected = {}, [], []
    executor = SimpleNamespace(
        service=None, pending_graph=None, assessment_gaps={f"a{i}": f"gap{i}" for i in range(4)},
        _record_step=rejected.append, _change=lambda fn: fn(None, None, None, None, None, state),
    )
    writes = [
        {"base_revision_id": f"base{i}", "document_id": f"d{i}", "assessment_ids": [f"a{i}"], "markdown": "body"}
        for i in range(4)
    ]
    operations = [{"source_document_id": w["document_id"], "expected_target_before": {
        "source_scope": {"selection_version": 1}, "document_revision_id": "target",
    }} for w in writes]
    payload = {"writes": writes, **({} if notes else {"reference_operations": operations})}
    origin = {"origin_run_id": str(k.uuid4())}

    def prepare(self, actor, pid, batch, key, *, origin):
        assert len(key) <= 128
        ids = [w["document_id"] for w in batch["writes"]]
        if not notes:
            assert [op["source_document_id"] for op in batch["reference_operations"]] == ids
        attempts.append((key, ids))
        if len(ids) > 2 or "d0" in ids:
            raise DomainError("VKS_LIMIT_EXCEEDED", "dependency limit", 413)
        return {"write_total": len(ids)}

    monkeypatch.setattr(ChangeSetService, "prepare", prepare)
    plan, chosen = batches.prepare_graph_writes(executor, None, "pid", payload, origin, notes=notes)
    assert len(rejected) == 1 and rejected[0]["code"] == "VKS_LIMIT_EXCEEDED"
    assert chosen == {"base1"} and plan == {"write_total": 1}
    assert len({key for key, _ in attempts}) == len(attempts)
    pending = executor.pending_graph = state["graph_remainder"]
    assert pending["assessments"] == {"a2": "gap2", "a3": "gap3"} and "body" not in str(pending)
    restored = []

    def current(service, session, actor, pid, aid):
        restored.append(aid)
        return {"origin": "service_model", "subject": {"graph_key": "graph", "gap_key": aid}}

    monkeypatch.setattr(batches, "require_current_assessment", current)
    monkeypatch.setattr(batches, "list_issues", lambda *args, gap_key, **kwargs: [
        ("release", "graph", SimpleNamespace(gap_id="gap" + gap_key[1:]))
    ])
    config = SimpleNamespace(conditions=SimpleNamespace(assessment_origin=["service_model"]))
    decisions, issues = batches.restore_graph_writes(executor, None, None, "pid", "aid", config, pending)
    assert len(decisions) == len(issues) == 2 and restored == ["a2", "a3"]
    operations[2]["expected_target_before"]["source_scope"]["selection_version"] = 2
    plan, chosen = batches.prepare_graph_writes(executor, None, "pid", payload, origin, notes=notes)
    assert chosen == {"base2", "base3"} and plan["write_total"] == 2
    if notes:
        writes[2]["markdown"] = "different"
    else:
        operations[2]["expected_target_before"]["document_revision_id"] = "different"
    with pytest.raises(DomainError) as stale:
        batches.prepare_graph_writes(executor, None, "pid", payload, origin, notes=notes)
    assert stale.value.code == "VKS_EVIDENCE_STALE"
    pending["assessments"]["a2"] = "replaced"
    with pytest.raises(DomainError) as moved:
        batches.restore_graph_writes(executor, None, None, "pid", "aid", config, pending)
    assert moved.value.code == "VKS_EVIDENCE_STALE"


def test_graph_split_rechecks_each_pending_gap_then_returns_to_document_queue(pilot, monkeypatch):
    from types import SimpleNamespace

    from vks_api import knowledge_graph_batches as batches
    from vks_api import knowledge_graph_notes as notes
    from vks_api import knowledge_maintenance_run as maintenance

    (service, *_), jid, _ = setup(pilot, monkeypatch, "check")
    order = []
    issues = []
    decisions = {}
    for key in ("first", "second"):
        evidence = SimpleNamespace(document_revision_id=key, section_revision_id="section-" + key)
        gap = SimpleNamespace(key=key, gap_id="gap-" + key, question="Question", target_key=key, evidence=[evidence])
        issues.append(("release", "graph", gap))
        decisions[key] = {
            "assessment_id": key, "origin": "service_model", "answerability": "answerable", "validity": "current",
            "subject": {"graph_key": "graph", "gap_key": key},
        }

    def assess(*args):
        key = args[-1][2].key
        order.append(("evaluate", key))
        return decisions[key]

    def chapter(service, session, actor, pid, aid, evidence, selected):
        key = evidence.document_revision_id
        row = SimpleNamespace(id=key, entity_id="entity-" + key, content="# Question", metadata_json={})
        part = SimpleNamespace(id="section-" + key, entity_id="part-" + key, content=row.content)
        return row, part

    def prepare(self, actor, pid, batch, key, *, origin):
        if len(batch["writes"]) > 1:
            raise DomainError("VKS_LIMIT_EXCEEDED", "combined dependency limit", 413)
        [write] = batch["writes"]
        order.append(("prepare", write["base_revision_id"]))
        return {"change_set_id": str(k.uuid4())}

    monkeypatch.setattr(maintenance, "list_issues", lambda *args, **kwargs: issues)
    monkeypatch.setattr(batches, "list_issues", lambda *args, gap_key, **kwargs: [
        issue for issue in issues if issue[2].key == gap_key
    ])
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_blocked_sources", lambda *args: set())
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_assessment", assess)
    monkeypatch.setattr(notes, "chapter_for", chapter)
    monkeypatch.setattr(notes, "excerpt_lines", lambda *args: ["Checked evidence"])
    monkeypatch.setattr(notes, "body_hash", lambda doc: "checked")
    for module in (batches, notes):
        monkeypatch.setattr(module, "require_current_assessment", lambda *args: decisions[args[-1]])
    monkeypatch.setattr(ChangeSetService, "prepare", prepare)
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_apply",
                        lambda self, *args, **kwargs: self._complete(state="completed"))
    monkeypatch.setattr(knowledge_document_review, "document_plan", lambda *args: order.append(("document", None)))
    first, second, last = _drain(service, jid)
    assert order == [("evaluate", "first"), ("evaluate", "second"), ("prepare", "first"),
                     ("prepare", "second"), ("document", None)]
    for state, key in ((first, "first"), (second, "second")):
        [change] = state["note_changes"]
        assert change["base"] == key and list(state["note_hashes"]) == [change["key"]]
    assert not last.get("graph_remainder") and not last.get("continuation")


def test_graph_skips_oversized_single_sources_before_schema_and_checks_exact_limit(monkeypatch):
    from types import SimpleNamespace

    from vks_api.documents import MAX_DRAFT_BYTES
    from vks_api.knowledge_graph_batches import prepare_graph_writes

    rejected, checked = [], []
    executor = SimpleNamespace(service=None, pending_graph=None, _record_step=rejected.append)
    texts = ["a" * (MAX_DRAFT_BYTES + 1), "字" * (MAX_DRAFT_BYTES // 3 + 1), "b" * MAX_DRAFT_BYTES, "ok"]
    payload = {"writes": [{"document_id": str(i), "base_revision_id": str(i), "markdown": text}
                          for i, text in enumerate(texts)]}

    def prepare(self, actor, pid, batch, key, *, origin):
        checked.extend(w["markdown"] for w in batch["writes"])
        return {"write_total": len(batch["writes"])}

    monkeypatch.setattr(ChangeSetService, "prepare", prepare)
    plan, chosen = prepare_graph_writes(executor, None, "pid", payload, {"origin_run_id": str(k.uuid4())})
    assert [step["code"] for step in rejected] == ["VKS_LIMIT_EXCEEDED"] * 2
    assert plan["write_total"] == 2 and chosen == {"2", "3"} and checked == texts[2:]


@pytest.mark.parametrize("cursor", ["", "document-id.section-id"])
def test_prototype_yield_preserves_document_page_and_consumes_last_item_once(pilot, monkeypatch, cursor):
    from vks_api import knowledge_maintenance_run as maintenance

    (service, *_), jid, _ = setup(pilot, monkeypatch, "check")
    pages, documents, prototypes = [], [], []

    def graph(*args, offset, **kwargs):
        pages.append(offset)
        return []

    def document(executor, *args):
        with executor.reader.db() as s:
            _, run, *_ = executor._fence(s)
            event = s.get(KnowledgeOriginEvent, run.event_id)
            incoming = event.inputs_json.get("after_document")
        documents.append(incoming)
        if len(documents) == 1:
            executor._change(lambda s, j, r, a, c, cp: cp.update(after_document=cursor, prototype_first=True))
        else:
            # The last consumed item deliberately has no outgoing cursor.
            executor._change(lambda s, j, r, a, c, cp: cp.update(prototype_first=True))
        executor._record_step({"action": "review_statement", "state": "completed"})

    def prototype(executor, actor, pid, aid, version, step):
        prototypes.append(version)
        if len(prototypes) == 2:
            executor._change(lambda s, j, r, a, c, cp: cp.update(prototype_tried=["waiting"]))
            executor._record_step(step("prototype", "waiting_input", code="UNVERIFIED_RULE"))
        elif len(prototypes) == 3:
            executor._change(lambda s, j, r, a, c, cp: cp.update(pending_snapshot=True, snapshot_version=version))
            executor._record_step(step("save_explanation"))
            return True
        return False

    monkeypatch.setattr(maintenance, "list_issues", graph)
    monkeypatch.setattr(knowledge_document_review, "document_plan", document)
    monkeypatch.setattr(knowledge_prototype_review, "maintain_prototype", prototype)
    states = _drain(service, jid)
    assert pages == [0] and documents == [None, cursor] and len(prototypes) == 5
    assert [state["after_document"] for state in states[:3]] == [cursor] * 3
    assert states[3]["prototype_only"] and "after_document" not in states[3]
    assert states[-1]["totals"]["save_snapshot"] == 1 and not states[-1].get("continuation")


def test_prototype_before_next_graph_page_keeps_offset_and_final_document(pilot, monkeypatch):
    from types import SimpleNamespace

    from vks_api import knowledge_maintenance_run as maintenance

    (service, *_), jid, _ = setup(pilot, monkeypatch, "check")
    pages, documents, prototypes, assessed = [], [], [], []
    issues = [("release", "graph", SimpleNamespace(key=str(i), gap_id=str(i))) for i in range(9)]

    def graph(*args, offset, **kwargs):
        pages.append(offset)
        return issues[offset:]

    def assess(executor, *args):
        assessed.append(args[-1][2].key)
        if len(assessed) == 1:
            executor._change(lambda s, j, r, a, c, cp: cp.update(prototype_first=True))

    def prototype(executor, actor, pid, aid, version, step):
        prototypes.append(version)
        if len(prototypes) == 2:
            executor._change(lambda s, j, r, a, c, cp: cp.update(prototype_tried=["waiting"]))
        return False

    monkeypatch.setattr(maintenance, "list_issues", graph)
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_blocked_sources", lambda *args: set())
    monkeypatch.setattr(maintenance.MaintenanceExecutor, "_assessment", assess)
    monkeypatch.setattr(knowledge_document_review, "document_plan", lambda *args: documents.append(True))
    monkeypatch.setattr(knowledge_prototype_review, "maintain_prototype", prototype)
    states = _drain(service, jid)
    assert pages == [0, 8] and assessed == [str(i) for i in range(9)]
    assert documents == [True] and states[1]["next_offset"] == 8 and not states[-1].get("continuation")


def test_real_document_scan_does_not_resubmit_rejected_reply_after_prototype_turn(pilot, monkeypatch):
    from vks_api.graph_review_citations import ReplyRejected

    owner, service, aid, pid, *_, mutate = k._fixture(pilot)
    ws = service, owner, pid, aid, k.test_materials.MaterialService(service)
    k.install(ws, {
        name + ".md": "# " + name + "\n\n" + "\n\n".join(
            f"## 退款核对规则 {i}\n\n{rule}" for i in range(9)
        )
        for name, rule in (("经办人", "押金必须在离场后七日内退款。"), ("复核人", "经办人必须保留原始退款回执。"))
    })
    k.test_business_graph_gap_ai.configure(service, pid)
    calls, prototypes = [], []

    def model(service, actor, pid, gaps, **kwargs):
        [entry] = gaps
        calls.append(entry["question"])
        if len(calls) == 1:
            # This response cannot be cached as an authoritative answer.
            raise ReplyRejected("missing", "missing citation")
        return {"q1": {"answerability": "answerable", "_resolved": [
            ("q1", i, excerpt.strip().splitlines()[-1]) for i, excerpt in enumerate(entry["excerpts"])
        ]}}

    def prototype(executor, actor, pid, aid, version, step):
        prototypes.append(version)
        if len(prototypes) == 2:
            executor._change(lambda s, j, r, a, c, cp: cp.update(prototype_tried=["rejected"]))
            executor._record_step(step("prototype", "waiting_input", code="UNVERIFIED_RULE"))
        return False

    monkeypatch.setattr(knowledge_document_review, "evaluate_gap_materials", model)
    monkeypatch.setattr(knowledge_prototype_review, "maintain_prototype", prototype)
    status = k._data(mutate("/autopilot", {"operation": "check", "analysis_set_id": aid, "expected_version": 0}))
    states = _drain(service, status["recent"][0]["job_id"])
    keys = [key for state in states for key in state.get("evaluation_calls", {}) if key.startswith("document.")]
    assert len(calls) == len(set(calls)) == len(keys) == len(set(keys)) == 9
    assert states[0]["after_document"] == states[1]["after_document"]
    assert len(prototypes) == 4 and states[-2]["prototype_only"]
    assert states[-1]["task_calls"] == 9 and not states[-1].get("continuation")
