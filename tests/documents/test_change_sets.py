"""Service and transaction regressions for VKS 4.1 document change sets."""

import pytest
from sqlalchemy import event, func, select
from vks_api.document_change_set_models import DocumentChangeSet
from vks_api.document_change_sets import ChangeSetService
from vks_api.documents import digest
from vks_api.models import Analysis, Revision
from vks_api.project_tools import ProjectTools
from vks_api.service import DomainError, canonical

from tests.documents import test_reference_core
from tests.documents.test_reference_core import documents, install, reference_query, write_doc
from tests.interactive import test_materials

workspace = test_reference_core.workspace
materials = test_materials.materials


def _version(workspace):
    service, _, _, aid, _ = workspace
    with service.Session() as s:
        return s.get(Analysis, aid).selection_version


def _write(workspace, document, markdown):
    service, actor, _, _, _ = workspace
    old = service.get_document(actor, document["entity_id"], document["entity_revision_id"])
    return {
        "document_id": document["entity_id"],
        "base_revision_id": document["entity_revision_id"],
        "expected_body_sha256": digest(old["markdown"]),
        "row_version": old["row_version"],
        "markdown": markdown,
        "reason": "合成变更",
    }


def _scope(workspace, writes, *, mode="dependency_groups"):
    return {
        "analysis_set_id": workspace[3],
        "expected_selection_version": _version(workspace),
        "mode": mode,
        "writes": writes,
    }


def _apply(plan):
    return {
        "plan_fingerprint": plan["plan_fingerprint"],
        "expected_selection_version": plan["base_selection_version"],
        "mode": plan["mode"],
    }


def _record_count(service, model):
    with service.Session() as s:
        return s.scalar(select(func.count()).select_from(model))


def test_prepare_apply_replay_and_compensating_revisions(workspace):
    service, actor, pid, _, _ = workspace
    install(workspace, {
        "source.md": "# Source\n\nSee [Rule](rules.md#Rule).",
        "rules.md": "# Rules\n\n## Rule\n\nVersion one.",
        "independent.md": "# Independent\n\nSeparate.",
    })
    old = documents(workspace)
    change = ChangeSetService(service)
    input_data = _scope(workspace, [
        _write(workspace, old["Source"], "# Source\n\nRevised [Rule](rules.md#Rule)."),
        _write(workspace, old["Rules"], "# Rules\n\n## Rule\n\nVersion two."),
        _write(workspace, old["Independent"], "# Independent\n\nDifferent."),
    ])
    before = _record_count(service, Revision)
    plan = change.prepare(actor, pid, input_data, "prepare")
    assert _version(workspace) == input_data["expected_selection_version"]
    assert _record_count(service, Revision) == before
    assert {frozenset(group["document_ids"]) for group in plan["dependency_groups"]} == {
        frozenset([old["Source"]["entity_id"], old["Rules"]["entity_id"]]),
        frozenset([old["Independent"]["entity_id"]]),
    }
    page = change.read(actor, pid, plan["change_set_id"], offset=1, limit=1)
    assert page["write_total"] == 3 and page["next_write_offset"] == 2
    assert page["writes"][0]["document_id"] == old["Rules"]["entity_id"]
    result = change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
    assert result["state"] == "applied"
    assert sorted(len(item["new_revision_ids"]) for item in result["receipts"]) == [1, 2]
    assert _version(workspace) == input_data["expected_selection_version"] + 2
    current = documents(workspace)
    occurrences = reference_query(workspace, current["Source"], direction="outgoing")["items"]
    assert any(row["target_document_revision_id"] == current["Rules"]["entity_revision_id"] for row in occurrences)
    assert change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply") == result
    assert change.prepare(actor, pid, input_data, "prepare") == plan
    assert _record_count(service, DocumentChangeSet) == 1
    with pytest.raises(DomainError, match="相同幂等键"):
        change.prepare(actor, pid, input_data | {"mode": "atomic"}, "prepare")

    undo_request = {
        "expected_selection_version": _version(workspace),
        "plan_fingerprint": plan["plan_fingerprint"],
    }
    reverse = change.revert(actor, pid, plan["change_set_id"], undo_request, "revert")
    assert reverse["reverts_change_set_id"] == plan["change_set_id"]
    assert change.revert(actor, pid, plan["change_set_id"], undo_request, "revert") == reverse
    restored = change.apply(actor, pid, reverse["change_set_id"], _apply(reverse), "restore")
    assert restored["state"] == "applied"
    for name, row in documents(workspace).items():
        assert row["entity_revision_id"] not in {old[name]["entity_revision_id"], current[name]["entity_revision_id"]}
        restored_doc = service.get_document(actor, row["entity_id"], row["entity_revision_id"])
        old_doc = service.get_document(actor, old[name]["entity_id"], old[name]["entity_revision_id"])
        assert restored_doc["markdown"] == old_doc["markdown"]
    assert change.read(actor, pid, plan["change_set_id"])["receipts"] == result["receipts"]
    assert change.revert(actor, pid, plan["change_set_id"], undo_request, "revert") == reverse


def test_change_set_page_authorizes_all_members_in_bulk(workspace):
    service, actor, pid, _, _ = workspace
    install(workspace, {f"doc{index}.md": f"# Document {index}\n\nOriginal." for index in range(20)})
    writes = [
        _write(workspace, doc, f"# {title}\n\nUpdated.")
        for title, doc in documents(workspace).items()
    ]
    change = ChangeSetService(service)
    counts = []
    for size in (2, 20):
        plan = change.prepare(actor, pid, _scope(workspace, writes[:size]), f"bulk-{size}")
        statements = []

        def record(_connection, _cursor, sql, *_, captured=statements):
            captured.append(sql)

        event.listen(service.engine, "before_cursor_execute", record)
        try:
            page = change.read(actor, pid, plan["change_set_id"], limit=1)
        finally:
            event.remove(service.engine, "before_cursor_execute", record)
        assert page["write_total"] == size and len(page["writes"]) == 1
        counts.append(len(statements))
    assert counts[1] <= counts[0] + 1


def test_restore_conflict_provides_exact_comparison_without_overwriting(workspace):
    service, actor, pid, _, _ = workspace
    install(workspace, {"rule.md": "# Rule\n\nOriginal."})
    original = documents(workspace)["Rule"]
    change = ChangeSetService(service)
    plan = change.prepare(
        actor, pid, _scope(workspace, [_write(workspace, original, "# Rule\n\nBatch update.")]), "prepare",
    )
    change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
    applied = documents(workspace)["Rule"]
    undo_baseline = _version(workspace)
    external = ProjectTools(service).save_document(
        actor, pid, write_doc(workspace, applied, "# Rule\n\nIndependent edit."), "outside",
    )
    with pytest.raises(DomainError) as error:
        change.revert(actor, pid, plan["change_set_id"], {
            "plan_fingerprint": plan["plan_fingerprint"], "expected_selection_version": undo_baseline,
        }, "revert")
    assert error.value.status == 412
    assert error.value.details["recovery"] == [{
        "group_id": plan["dependency_groups"][0]["group_id"], "document_id": original["entity_id"],
        "applied_revision_id": applied["entity_revision_id"], "restore_revision_id": original["entity_revision_id"],
        "current_revision_id": external["entity_revision_id"],
    }]
    assert _record_count(service, DocumentChangeSet) == 1
    assert documents(workspace)["Rule"]["entity_revision_id"] == external["entity_revision_id"]


def test_large_change_set_diff_pages_preserve_exact_utf8_content(workspace):
    service, actor, pid, _, _ = workspace
    before = "# Large\n\n" + ("旧内容“测试”\\\n" * 9000)
    after = "# Large\n\n" + ("新内容“测试”\\\n" * 9000)
    install(workspace, {"large.md": before, "small.md": "# Small\n\nUnrelated."})
    docs = documents(workspace)
    large = docs["Large"]
    change = ChangeSetService(service)
    request = _scope(workspace, [
        _write(workspace, large, after),
        _write(workspace, docs["Small"], "# Small\n\nEdited."),
    ])
    plan = change.prepare(actor, pid, request, "prepare")
    page = change.read(actor, pid, plan["change_set_id"], offset=0, limit=1)
    assert len(canonical(page).encode()) < 128 * 1024
    assert page["diffs"][0]["content_paged"]
    assert page["writes"][0]["markdown"] is None
    assert page["next_write_offset"] == 1
    small = change.read(actor, pid, plan["change_set_id"], offset=page["next_write_offset"], limit=1)
    assert small["writes"][0]["document_id"] == docs["Small"]["entity_id"] and small["next_write_offset"] is None
    for part, expected in (("before", before), ("after", after)):
        offset = 0
        fragments = []
        while offset is not None:
            fragment = change.contents(actor, pid, plan["change_set_id"], large["entity_id"], part, offset)
            assert fragment["offset"] == offset and fragment["total_chars"] == len(expected)
            assert fragment["content_sha256"] == digest(expected)
            assert len(canonical(fragment).encode()) < 128 * 1024
            fragments.append(fragment["content"])
            offset = fragment["next_offset"]
        assert len(fragments) > 1 and "".join(fragments) == expected
    result = change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
    updated = documents(workspace)["Large"]
    assert result["state"] == "applied"
    assert service.get_document(actor, large["entity_id"], updated["entity_revision_id"])["markdown"] == after


@pytest.mark.parametrize("mode", ["dependency_groups", "atomic"])
def test_conflict_rolls_back_dependency_group_and_respects_mode(workspace, mode):
    service, actor, pid, _, _ = workspace
    install(workspace, {
        "a.md": "# A\n\n[Rule](b.md#Rule).",
        "b.md": "# B\n\n## Rule\n\nOld.",
        "c.md": "# C\n\nSeparate.",
    })
    old = documents(workspace)
    change = ChangeSetService(service)
    plan = change.prepare(actor, pid, _scope(workspace, [
        _write(workspace, old["A"], "# A\n\nModified [Rule](b.md#Rule)."),
        _write(workspace, old["B"], "# B\n\n## Rule\n\nNew."),
        _write(workspace, old["C"], "# C\n\nModified."),
    ], mode=mode), "prepare")
    ProjectTools(service).save_document(
        actor, pid, write_doc(workspace, old["B"], "# B\n\n## Rule\n\nConcurrently changed."), "outside",
    )
    outside_version = _version(workspace)
    if mode == "atomic":
        with pytest.raises(DomainError) as problem:
            change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
        assert problem.value.status == 412
        assert _version(workspace) == outside_version
        assert documents(workspace)["C"]["entity_revision_id"] == old["C"]["entity_revision_id"]
    else:
        receipt = change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
        assert receipt["state"] == "partially_applied" and len(receipt["reprepare_group_ids"]) == 1
        assert {item["status"] for item in receipt["receipts"]} == {"applied", "conflict"}
        selected = documents(workspace)["C"]
        assert "Modified." in service.get_document(actor, selected["entity_id"], selected["entity_revision_id"])["markdown"]
    assert documents(workspace)["A"]["entity_revision_id"] == old["A"]["entity_revision_id"]
    selected = documents(workspace)["B"]
    assert "Concurrently changed." in service.get_document(actor, selected["entity_id"], selected["entity_revision_id"])["markdown"]


def test_cancel_prepared_plan_produces_durable_receipt(workspace):
    service, actor, pid, _, _ = workspace
    install(workspace, {"a.md": "# A\n\nRoot."})
    old = documents(workspace)["A"]
    change = ChangeSetService(service)
    plan = change.prepare(actor, pid, _scope(workspace, [_write(workspace, old, "# A\n\nChanged.")]), "prepare")
    cancelled = change.cancel(actor, pid, plan["change_set_id"], "cancel")
    assert cancelled["state"] == "cancelled"
    assert cancelled["receipts"][0]["status"] == "cancelled"
    assert change.cancel(actor, pid, plan["change_set_id"], "cancel") == cancelled
    assert change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply") == cancelled
    assert _version(workspace) == plan["base_selection_version"]


def test_large_job_keeps_all_weak_dependencies_in_one_small_set(workspace):
    from vks_api.document_change_set_contracts import ChangeSetBatch
    from vks_api.document_change_set_jobs import enqueue_change_set_job

    service, actor, pid, _, _ = workspace
    files = {f"{idx:02}.md": f"# Doc {idx:02}\n\nValue {idx:02}." for idx in range(21)}
    files["00.md"] += "\n\n[Last](20.md)."
    install(workspace, files)
    docs = documents(workspace)
    writes = [
        _write(workspace, docs[f"Doc {idx:02}"], files[f"{idx:02}.md"] + "\n\nNew value.")
        for idx in range(21)
    ]
    form = ChangeSetBatch.model_validate(_scope(workspace, writes) | {"generation": "batch_job"})
    accepted = enqueue_change_set_job(service, actor, pid, form, "batch-job")
    service.process_job(accepted["job_id"])
    job = service.get_job(actor, accepted["job_id"])
    assert job["state"] == "succeeded", job
    assert _version(workspace) == form.expected_selection_version
    changes = ChangeSetService(service)
    plans = [changes.read(actor, pid, rid) for rid in job["result"]["change_set_ids"]]
    assert len(plans) == 2
    assert all(plan["write_total"] <= 20 and plan["origin_run_id"] == accepted["job_id"] for plan in plans)
    pair = {docs[f"Doc {i:02}"]["entity_id"] for i in (0, 20)}
    assert pair in [set(g["document_ids"]) for plan in plans for g in plan["dependency_groups"]]
    for index, plan in enumerate(plans):
        result = changes.apply(actor, pid, plan["change_set_id"], _apply(plan), f"apply-{index}")
        assert result["state"] == "applied"
    assert sum(len(plan["dependency_groups"]) for plan in plans) == 20


def test_prepare_job_details_hide_results_after_source_access_changes(materials):
    from vks_api.document_change_set_contracts import ChangeSetBatch
    from vks_api.document_change_set_jobs import enqueue_change_set_job
    from vks_api.models import Artifact

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    work = service, owner, pid, aid, manager
    install(work, {"rule.md": "# Rule\n\nOriginal."})
    doc = documents(work)["Rule"]
    token = service.create_token(owner, pid, {
        "name": "Plan editor", "scopes": ["knowledge:read", "knowledge:edit"],
    })["token"]
    editor = service.authenticate(token, "token")
    body = _scope(work, [_write(work, doc, "# Rule\n\nDraft update.")])
    form = ChangeSetBatch.model_validate({**body, "generation": "batch_job"})
    job = enqueue_change_set_job(service, editor, pid, form, "prepare-then-restrict")
    service.process_job(job["job_id"])
    url = f"/api/v1/jobs/{job['job_id']}"
    headers = {"Authorization": f"Bearer {token}"}
    available = web.get(url, headers=headers)
    assert available.is_success, available.text
    [plan_id] = available.json()["data"]["result"]["change_set_ids"]
    with service.db() as s:
        revision = s.get(Revision, doc["revision_id"])
        s.get(Artifact, revision.artifact_id).sensitivity = "confidential"
    restricted = web.get(url, headers=headers)
    assert restricted.is_success, restricted.text
    data = restricted.json()["data"]
    assert data["diagnostics_restricted"] and data["result_refs"] == []
    assert "result" not in data and "issue_count" not in data and plan_id not in restricted.text


def test_group_receipts_recover_after_interruption_and_live_idempotency(workspace, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from vks_api.models import KnowledgeOriginEvent

    service, actor, pid, _, _ = workspace
    install(workspace, {"a.md": "# A\n\nOld A.", "b.md": "# B\n\nOld B."})
    docs = documents(workspace)
    change = ChangeSetService(service)
    plan = change.prepare(actor, pid, _scope(workspace, [
        _write(workspace, docs["A"], "# A\n\nNew A."),
        _write(workspace, docs["B"], "# B\n\nNew B."),
    ]), "prepare")
    original = change._apply_group
    attempts = []

    def interrupt(*args):
        attempts.append(True)
        if len(attempts) == 2:
            raise RuntimeError("simulated interruption")
        return original(*args)

    monkeypatch.setattr(change, "_apply_group", interrupt)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
    intermediate = change.read(actor, pid, plan["change_set_id"])
    assert intermediate["state"] == "applying" and len(intermediate["receipts"]) == 1
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                ChangeSetService(service).apply, actor, pid, plan["change_set_id"], _apply(plan), "apply",
            )
            for _ in range(2)
        ]
        results = [future.result(timeout=10) for future in futures]
    assert results[0] == results[1] and results[0]["state"] == "applied"
    assert len(results[0]["receipts"]) == 2
    with service.Session() as s:
        events = s.scalar(select(func.count()).select_from(KnowledgeOriginEvent).where(
            KnowledgeOriginEvent.inputs_json["change_set_id"].as_string() == plan["change_set_id"],
        ))
    assert events == 2
    assert _version(workspace) == plan["base_selection_version"] + 2


def test_apply_rechecks_session_between_independent_group_commits(workspace, monkeypatch):
    service, actor, pid, _, _ = workspace
    install(workspace, {"a.md": "# Alpha\n\nFirst.", "b.md": "# Beta\n\nSecond."})
    docs = documents(workspace)
    change = ChangeSetService(service)
    plan = change.prepare(actor, pid, _scope(workspace, [
        _write(workspace, docs["Alpha"], "# Alpha\n\nNew first."),
        _write(workspace, docs["Beta"], "# Beta\n\nNew second."),
    ]), "prepare")
    project_group = change._project_group

    def revoke_before_second_commit(s, caller, record, analysis, group):
        projected = project_group(s, caller, record, analysis, group)
        if record.execution_json["receipts"]:
            service.logout(actor)
        return projected

    monkeypatch.setattr(change, "_project_group", revoke_before_second_commit)
    with pytest.raises(DomainError) as revoked:
        change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
    assert revoked.value.status == 401
    _, new_session = service.login(service.bootstrap_token)
    partial = change.read(new_session, pid, plan["change_set_id"])
    assert partial["state"] == "applying" and len(partial["receipts"]) == 1
    resumed = ChangeSetService(service).apply(new_session, pid, plan["change_set_id"], _apply(plan), "apply")
    assert resumed["state"] == "applied" and len(resumed["receipts"]) == 2
    assert resumed["receipts"][0] == partial["receipts"][0]


@pytest.mark.parametrize("restriction", ["allow_external", "allow_platform_llm", "confidential", "trace", "source"])
def test_project_model_material_limits_remain_binding(workspace, restriction):
    from vks_api.business_graph_supplements import GraphSupplements
    from vks_api.document_change_set_jobs import provenance_entry
    from vks_api.models import Artifact

    service, actor, pid, _, _ = workspace
    install(workspace, {"rule.md": "# Rule\n\nOriginal policy"})
    doc = documents(workspace)["Rule"]
    with service.db() as session:
        row = session.get(Revision, doc["entity_revision_id"])
        artifact = session.get(Artifact, row.artifact_id)
        if restriction == "confidential":
            artifact.sensitivity = "confidential"
        else:
            flag = {"trace": "requires_trace_read", "source": "requires_source_read"}.get(restriction)
            artifact.metadata_json = {**artifact.metadata_json, (flag or restriction): bool(flag)}
        assert not GraphSupplements._may_send(session, pid, row, False)
        with pytest.raises(DomainError) as exc:
            provenance_entry(service, session, actor, pid, row, {"allow_source": False})
        assert exc.value.code == "VKS_FORBIDDEN"


@pytest.mark.parametrize("automatic", [True, False])
def test_model_job_creates_applyable_plan_with_checkpoint_and_provenance(workspace, monkeypatch, automatic):
    import json

    from vks_api import ai_gateway
    from vks_api.document_change_set_contracts import ChangeSetAI
    from vks_api.document_change_set_jobs import enqueue_change_set_job
    from vks_api.knowledge_evidence import EvidenceCollect, collect_evidence
    from vks_api.models import Artifact, Job

    service, actor, pid, aid, _ = workspace
    install(workspace, {
        "alpha.md": "# Alpha\n\n初始资料。",
        "rules.md": "# Rules\n\npermit-synthetic 精确更新规则。",
    })
    docs = documents(workspace)
    with service.db() as s:
        s.add(ai_gateway.ModelPolicy(
            project_id=pid, settings=ai_gateway.PolicyInput(
                enabled=True, allow_external=True, model_id="synthetic", max_input_tokens=8000,
            ).model_dump(),
        ))
        for doc in docs.values():
            artifact = s.get(Artifact, s.get(Revision, doc["entity_revision_id"]).artifact_id)
            meta = dict(artifact.metadata_json)
            if automatic:
                meta.pop("allow_platform_llm", None)
            else:
                meta["allow_platform_llm"] = True
            artifact.metadata_json = meta
    request = EvidenceCollect(
        analysis_set_id=aid, question="permit-synthetic", reference_depth=0, page_size=3,
    ).model_dump(mode="json", exclude_none=True)
    pack = None if automatic else collect_evidence(service, actor, pid, request)
    prompts = []

    def respond(_config, body):
        prompt = json.loads(body["input"][1]["content"])
        prompts.append(prompt)
        proposal = {"acknowledged_reference_ids": [], "writes": [{
            "document_id": docs["Alpha"]["entity_id"],
            "markdown": "# Alpha\n\n模型示例新增内容。",
            "reason": "已引用准确材料",
            "evidence_ids": [prompt["evidence"][0]["evidence_id"]],
        }]}
        return {
            "status": "completed", "usage": {"input_tokens": 300, "output_tokens": 40},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(proposal)}]}],
        }

    monkeypatch.setattr(ai_gateway, "request_model", respond)
    form = ChangeSetAI.model_validate({
        "generation": "existing_ai_job", "analysis_set_id": aid,
        "expected_selection_version": _version(workspace), "instruction": "依据「permit-synthetic」生成修订",
        **({"evidence_pack_ids": [pack["pack_id"]]} if pack else {}), "document_ids": [docs["Alpha"]["entity_id"]],
    })
    accepted = enqueue_change_set_job(service, actor, pid, form, "generate")
    service.process_job(accepted["job_id"])
    job = service.get_job(actor, accepted["job_id"])
    assert job["state"] == "succeeded", job
    assert len(prompts) == 1
    assert prompts[0]["documents"][0]["markdown"] == "# Alpha\n\n初始资料。"
    with service.db() as s:
        row = s.get(Job, accepted["job_id"])
        row.state = "queued"
        row.stage = "RECOVERED"
    service.process_job(accepted["job_id"])
    assert len(prompts) == 1
    job = service.get_job(actor, accepted["job_id"])
    plan = ChangeSetService(service).read(actor, pid, job["result"]["change_set_id"])
    assert plan["origin_run_id"] == accepted["job_id"]
    cited, = plan["diffs"][0]["cited_sources"]
    assert "permit-synthetic" in cited["quote"] and cited["document_id"] == docs["Rules"]["entity_id"]
    assert plan["writes"][0]["markdown"] == "# Alpha\n\n模型示例新增内容。"
    applied = ChangeSetService(service).apply(actor, pid, plan["change_set_id"], _apply(plan), "apply-model")
    assert applied["state"] == "applied"
    with service.db() as s:
        new = s.get(Revision, applied["receipts"][0]["new_revision_ids"][0])
        provenance = s.get(Artifact, new.artifact_id).metadata_json["input_revision_provenance"]
        assert {entry["revision_id"] for entry in provenance} >= {
            docs["Alpha"]["entity_revision_id"], docs["Rules"]["entity_revision_id"],
        }


@pytest.mark.parametrize("generation", [
    "provided", "provided_intent", "saved_intent", "batch_intent", "existing_ai_job", "acknowledgements_only",
])
def test_exact_acknowledgement_checks_final_target_and_preserves_receipt_history(workspace, monkeypatch, generation):
    import json
    from types import SimpleNamespace

    from vks_api import ai_gateway, knowledge_assessments
    from vks_api.document_change_set_contracts import ChangeSetAI, ChangeSetBatch
    from vks_api.document_change_set_jobs import enqueue_change_set_job
    from vks_api.documents import parse_sections
    from vks_api.knowledge_evidence import EvidenceCollect, collect_evidence
    from vks_api.models import Artifact, uid

    service, owner, pid, aid, manager = workspace
    ack_only = generation == "acknowledgements_only"
    model_job = generation == "existing_ai_job" or ack_only
    files = {
        "a.md": "# Host\n\n说明参照[规范](b.md#Rule)。",
        "b.md": "# Target\n\n## Rule\n\nunique-guard 原有说明。",
    }
    if ack_only:
        files["second.md"] = "# Other host\n\n[采用同一规则](b.md#Rule)。"
    install(workspace, files)
    docs = documents(workspace)
    if model_job:
        with service.db() as s:
            s.add(ai_gateway.ModelPolicy(
                project_id=pid, settings=ai_gateway.PolicyInput(
                    enabled=True, allow_external=True, model_id="synthetic",
                ).model_dump(),
            ))
            for doc in docs.values():
                artifact = s.get(Artifact, s.get(Revision, doc["entity_revision_id"]).artifact_id)
                artifact.metadata_json = dict(artifact.metadata_json, allow_platform_llm=True)
    credential = service.create_token(owner, pid, {
        "name": "合成依据提交器", "scopes": ["knowledge:read", "knowledge:edit", "analysis:run"],
    })
    actor = service.authenticate(credential["token"], "token")
    old = reference_query(workspace, docs["Host"], direction="outgoing")["items"][0]
    evidence_scope = (
        {"release_id": manager.checkpoint(owner, pid, aid, "Evidence saved version", "evidence-version")["id"]}
        if generation == "saved_intent" else {"analysis_set_id": aid}
    )
    pack = collect_evidence(service, actor, pid, EvidenceCollect(
        **evidence_scope, question="unique-guard", reference_depth=0,
    ).model_dump(mode="json", exclude_none=True))
    evidence = next(row for row in pack["items"] if row["source"].get("section_revision_id") == old["target_section_revision_id"])
    monkeypatch.setattr(
        knowledge_assessments,
        "graph_question",
        lambda *_: (
            SimpleNamespace(question="如何处理？", missing_evidence="更新说明"),
            [{"document_revision_id": docs["Target"]["entity_revision_id"], "section_revision_id": old["target_section_revision_id"]}],
        ),
    )
    with service.db() as s:
        assessment = knowledge_assessments.save_assessment(service, s, actor, pid, {
            "graph_release_id": uid(), "graph_key": "graph", "gap_key": "gap", "pack_id": pack["pack_id"],
            "answerability": "answerable", "reason": "可定位至所选条目", "evaluator_version": "synthetic",
            "quotes": [{"pack_id": pack["pack_id"], "item_id": evidence["item_id"], "quote": evidence["quote"]}],
        })
    final = files["b.md"] if ack_only else "# Target\n\n## Rule\n\nunique-guard 更新说明。"
    target_hash = digest(parse_sections(final, "Target")[1]["content"])
    action = {
        "source_document_id": docs["Host"]["entity_id"],
        "op": "acknowledge_content", "reference_id": old["reference_id"],
        "expected_source_declaration_sha256": old["source_declaration_sha256"],
        "expected_target_before": evidence["source"],
        "expected_target_after": {
            "document_id": docs["Target"]["entity_id"], "section_key": old["target_section_key"],
            "content_sha256": target_hash, "composite_content_fingerprint": target_hash,
        },
        "assessment_id": assessment["assessment_id"],
        "reason": "已处理这个准确目标",
    }
    operations = [action]
    if ack_only:
        [other] = reference_query(workspace, docs["Other host"], direction="outgoing")["items"]
        operations.append(dict(
            action, source_document_id=docs["Other host"]["entity_id"], reference_id=other["reference_id"],
            expected_source_declaration_sha256=other["source_declaration_sha256"],
        ))
    request = _scope(workspace, [
        _write(workspace, docs["Host"], "# Host\n\n更新后说明参照[规范](b.md#Rule)。"),
        _write(workspace, docs["Target"], final),
    ]) | {"reference_operations": [action]}
    change = ChangeSetService(service)
    if generation != "saved_intent":
        with pytest.raises(DomainError) as error:
            bad_target = {**action["expected_target_after"], "content_sha256": "f" * 64}
            change.prepare(actor, pid, {**request, "reference_operations": [{**action, "expected_target_after": bad_target}]}, "bad")
        assert error.value.status == 412
    if generation == "provided":
        plan = change.prepare(actor, pid, request, "prepare")
    elif not model_job:
        intent = {
            key: action[key] for key in ("source_document_id", "reference_id", "assessment_id", "reason")
        }
        selected = (request | {"reference_operations": [], "acknowledgement_intents": [intent]})
        if generation in {"provided_intent", "saved_intent"}:
            plan = change.prepare(actor, pid, selected, "prepare-intent")
        else:
            form = ChangeSetBatch.model_validate({**selected, "generation": "batch_job"})
            queued = enqueue_change_set_job(service, actor, pid, form, "prepare-batch-intent")
            service.process_job(queued["job_id"])
            job = service.get_job(actor, queued["job_id"])
            assert job["state"] == "succeeded", job
            plan = change.read(actor, pid, job["result"]["change_set_id"])
        [exact] = plan["reference_operations"]
        assert exact["expected_target_after"] == action["expected_target_after"]
        assert exact["expected_source_declaration_sha256"] == action["expected_source_declaration_sha256"]
    else:
        def respond(_config, body):
            prompt = json.loads(body["input"][1]["content"])
            assert prompt["acknowledgement_candidates"] == [{
                "reference_id": operation["reference_id"], "source_document_id": operation["source_document_id"],
                "target_quote": evidence["source"]["quote"], "reason": operation["reason"],
            } for operation in operations]
            proposal = {
                "acknowledged_reference_ids": [operation["reference_id"] for operation in operations],
                "writes": [] if ack_only else [{
                    "document_id": docs["Target"]["entity_id"], "markdown": final, "reason": "更新正文",
                    "evidence_ids": [prompt["evidence"][0]["evidence_id"]],
                }],
            }
            return {
                "status": "completed", "usage": {"input_tokens": 300, "output_tokens": 40},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(proposal)}]}],
            }

        monkeypatch.setattr(ai_gateway, "request_model", respond)
        form = ChangeSetAI.model_validate({
            "generation": "existing_ai_job", "analysis_set_id": aid, "expected_selection_version": _version(workspace),
            "instruction": "处理已确认的目标引用", "document_ids": [row["entity_id"] for row in docs.values()],
            "evidence_pack_ids": [pack["pack_id"]], "automatic_acknowledgement": "handled_exact_targets",
            "reference_operations": operations,
        })
        accepted = enqueue_change_set_job(service, actor, pid, form, "generate-exact")
        service.process_job(accepted["job_id"])
        job = service.get_job(actor, accepted["job_id"])
        assert job["state"] == "succeeded", job
        plan = change.read(actor, pid, job["result"]["change_set_id"])
        host = next(item for item in plan["writes"] if item["document_id"] == docs["Host"]["entity_id"])
        assert host["markdown"] is None
    result = change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply")
    assert result["state"] == "applied"
    assert result["acknowledged_references"] == [operation["reference_id"] for operation in operations]
    head = documents(workspace)["Host"]
    [ref] = reference_query(workspace, head, direction="outgoing")["items"]
    assert ref["content_status"] == "unchanged"
    assert ref["target_content_sha256"] == target_hash
    assert change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply") == result


def test_new_chapter_identities_are_independent_across_parallel_drafts(workspace):
    from vks_api.knowledge import KnowledgeService

    service, actor, pid, aid, manager = workspace
    install(workspace, {"a.md": "# A\n\nOriginal."})
    second = KnowledgeService(service).clone(actor, pid, aid, "Alternate draft", "clone")["id"]
    draft = (service, actor, pid, second, manager)
    shared = documents(workspace)["A"]
    body = "# A\n\nOriginal.\n\n## New chapter\n\nNew section."
    change = ChangeSetService(service)
    receipts = []
    for item, key in [(workspace, "original"), (draft, "clone")]:
        plan = change.prepare(actor, pid, _scope(item, [_write(item, shared, body)]), key)
        receipts.append(change.apply(actor, pid, plan["change_set_id"], _apply(plan), "apply-" + key))
    first, second = [result["receipts"][0]["new_revision_ids"][0] for result in receipts]
    left = service.get_document(actor, shared["entity_id"], first)
    right = service.get_document(actor, shared["entity_id"], second)
    assert left["markdown"] == right["markdown"] == body
    assert left["sections"][-1]["entity_id"] != right["sections"][-1]["entity_id"]


@pytest.mark.parametrize("restricted_at_write", [True, False])
def test_assessment_derived_markdown_keeps_source_permissions(workspace, monkeypatch, restricted_at_write):
    from types import SimpleNamespace

    from vks_api import knowledge_assessments
    from vks_api.knowledge_evidence import EvidenceCollect, collect_evidence
    from vks_api.knowledge_maintenance_run import _append_assessment
    from vks_api.models import Artifact, uid

    service, owner, pid, aid, _ = workspace
    quote = "The exact violet-receipt rule."
    install(workspace, {"source.md": "# Source\n\n" + quote, "runbook.md": "# Runbook\n\nExisting."})
    docs = documents(workspace)
    source, runbook = docs["Source"], docs["Runbook"]
    with service.db() as s:
        source_artifact = s.get(Revision, source["entity_revision_id"]).artifact_id
        if restricted_at_write:
            s.get(Artifact, source_artifact).sensitivity = "confidential"
        target_artifact = s.get(Artifact, s.get(Revision, runbook["entity_revision_id"]).artifact_id)
        target_artifact.metadata_json = dict(target_artifact.metadata_json, allow_platform_llm=True)

    def principal(name, *scopes):
        token = service.create_token(owner, pid, {"name": name, "scopes": ["knowledge:read", "knowledge:edit", *scopes]})
        return service.authenticate(token["token"], "token")

    writer = principal("Evidence writer", "source:read")
    reader = principal("Limited reader")
    assert service.get_document(reader, runbook["entity_id"], runbook["entity_revision_id"])["markdown"]
    pack = collect_evidence(service, writer, pid, EvidenceCollect(
        analysis_set_id=aid, question="violet-receipt", reference_depth=0,
    ).model_dump(mode="json", exclude_none=True))
    item = next(row for row in pack["items"] if quote in row["quote"])
    source_ref = item["source"]
    monkeypatch.setattr(knowledge_assessments, "graph_question", lambda *_: (
        SimpleNamespace(question="What is the rule?", missing_evidence="Receipt rule"),
        [{
            "document_revision_id": source_ref["document_revision_id"],
            "section_revision_id": source_ref.get("section_revision_id"),
        }],
    ))
    with service.db() as s:
        receipt = knowledge_assessments.save_assessment(service, s, writer, pid, {
            "graph_release_id": uid(), "graph_key": "graph", "gap_key": "gap", "pack_id": pack["pack_id"],
            "answerability": "answerable", "reason": "Use the current rule.", "evaluator_version": "synthetic",
            "quotes": [{"pack_id": pack["pack_id"], "item_id": item["item_id"], "quote": quote}],
        })

    write = _write(workspace, runbook, _append_assessment("# Runbook\n\nExisting.", receipt))
    write["assessment_ids"] = [receipt["assessment_id"]]
    change = ChangeSetService(service)
    plan = change.prepare(writer, pid, _scope(workspace, [write]), "prepare-assessment")
    result = change.apply(writer, pid, plan["change_set_id"], _apply(plan), "apply-assessment")
    [revision_id] = result["receipts"][0]["new_revision_ids"]
    assert quote in service.get_document(writer, runbook["entity_id"], revision_id)["markdown"]
    if not restricted_at_write:
        assert quote in service.get_document(reader, runbook["entity_id"], revision_id)["markdown"]
        with service.db() as s:
            s.get(Artifact, source_artifact).sensitivity = "confidential"
    with pytest.raises(DomainError) as error:
        service.get_document(reader, runbook["entity_id"], revision_id)
    assert error.value.status == 404
