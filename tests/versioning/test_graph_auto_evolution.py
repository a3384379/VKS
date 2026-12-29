"""Exercise automatic graph writes from a document import and the existing gap panel."""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import func, select
from vks_api import graph_auto_evolution
from vks_api.graph_evolution_models import GraphEvolutionChapter, GraphEvolutionFactTarget
from vks_api.graph_evolution_runs import ScanWorker
from vks_api.materials import MaterialService
from vks_api.models import Job, Revision
from vks_api.service import DomainError
from vks_api.versioning.service import VersionService

from tests.interactive import test_business_graphs, test_materials
from tests.versioning.test_fixed_library_export import accepted, data, login

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot


@pytest.fixture
def auto(pilot, request):
    raw = pilot["raw"]
    pid, aid = raw["project_id"], pilot["aid"]
    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    service.catalogue_writes = True
    pilot["path"].unlink()
    VersionService(service).save_workspace(owner, pid, {"name": "原资料", "analysis_set_id": aid}, "auto-baseline")
    step = next(row for row in raw["steps"] if row["key"] == "secret_step")
    variant = getattr(request, "param", None)
    action = "审批退款。\n" + "根据业务登记核对原交易并记录处理结果。" * 75 if variant == "large" else "审批退款"
    step.update(label="审批退款", action=action)
    if variant == "broken-effect":
        key = "data-" + "a" * 64
        raw["evidence"].append(dict(raw["evidence"][0], key="evolution-claim", claim="生成缴费记录失败"))
        raw["data_objects"].append(dict(key=key, label="缴费记录", evidence_keys=["evolution-claim"]))
        raw["effects"].append(dict(
            raw["effects"][0], key="effect-" + "a" * 64, object_key=key,
            operation="create", evidence_keys=["evolution-claim"],
        ))
    if variant == "outcome":
        raw["menu"]["label"] = "已收清收费项"
        raw["data_objects"][0]["label"] = "历史导入任务"
        raw["effects"] = raw["effects"][:1]
        raw["effects"][0].update(operation="create", step_key="secret_step")
        step.update(label="导入后核结果", action="逐行查看任务结果")
    raw["gaps"] = [{
        "target_key": "secret_step", "question": "审批退款超时后如何回查原单？",
        "missing_evidence": "审批退款超时时进入渠道回查原单", "evidence_keys": ["public"],
    }] if variant == "gap" else []
    menus = [{"graph_key": "example", "menu": raw["menu"], "source_release_id": raw["release_id"]}]
    if variant in ("handoff", "existing-effect"):
        raw["data_objects"][0]["label"] = "退款记录"
        target = deepcopy(raw)
        if variant == "existing-effect":
            raw["effects"].append({
                "key": "existing-refund-state", "step_key": "secret_step", "object_key": "amount",
                "operation": "update", "field": "状态", "condition": "审批退款通过后", "timing": "当日",
                "before": "待审批", "after": "已批准", "evidence_keys": ["public"],
            })
        target.update(graph_key="finance", title="财务对账", menu={**pilot["page"], "kind": "menu"})
        target["scenarios"] = [target["scenarios"][0]]
        target["steps"] = [row for row in target["steps"] if row["key"] in target["scenarios"][0]["step_keys"]]
        target["transitions"] = [row for row in target["transitions"] if row["key"] in target["scenarios"][0]["transition_keys"]]
        for step in target["steps"]:
            step.update(label="查看财务凭据", action="查看财务凭据")
        target_path = pilot["path"].parent / "releases" / raw["release_id"] / "finance.json"
        target_path.parent.mkdir(parents=True)
        test_business_graphs.private_json(target_path, target)
        menus.append({"graph_key": "finance", "menu": target["menu"], "source_release_id": raw["release_id"]})
    test_business_graphs.private_json(pilot["path"], raw)
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": menus,
    })
    csrf = login(web)
    base = f"/api/v5/projects/{pid}/graphs"
    if variant != "legacy":
        adopt = data(web.get(base + "/adoption"))
        data(web.post(base + "/adoption", json={"fingerprint": adopt["fingerprint"]},
                      headers={"X-CSRF-Token": csrf, "Idempotency-Key": "adopt-auto-baseline"}))
    versions = VersionService(service)
    frozen = versions.save_workspace(owner, pid, {"name": "初始退款图", "analysis_set_id": aid}, "auto-frozen")
    return pilot, pid, aid, base, csrf, versions, frozen


def import_document(auto, text, filename="refund-auto.md", *, package_id=None, with_package=False):
    pilot, pid, aid, _, _, _, _ = auto
    service, owner = pilot["service"], pilot["owner"]
    manager = MaterialService(service)
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", text, filename=filename, package_id=package_id)
    test_materials.activate(service, owner, manager, pid, aid, [package])
    with service.Session() as s:
        job_id = s.scalars(select(Job.id).where(Job.project_id == pid, Job.kind == "graph_evolution_scan",
            Job.input_json["auto_graph"]["source"].as_string() == "documents",
        ).order_by(Job.created_at.desc(), Job.id.desc())).first()
        return (job_id, package) if with_package else job_id


def scene(auto):
    pilot, _, aid, _, _, _, _ = auto
    return data(pilot["web"].get(pilot["prefix"] + "/example/scenarios/normal", params={"analysis_set_id": aid}))


def test_gap_matching_scopes_thresholds_and_reuses_prepared_text(monkeypatch):
    from types import SimpleNamespace
    from uuid import UUID

    from vks_api.business_graph_contracts import GraphGapInput
    from vks_api.graph_evolution_contracts import Passage

    def group(name, kind, quote, section):
        source = Passage(document_revision_id=UUID(int=10), section_revision_id=UUID(int=section),
                         start=0, end=len(quote), quote=quote)
        change = SimpleNamespace(kind=kind, step_key="check", scenario_key="refunds", source=source)
        return SimpleNamespace(id=name, change=change, content_sha256="a" * 64)

    graph = SimpleNamespace(graph_key="billing", gaps=[
        GraphGapInput(target_key=target, question=question, missing_evidence="xx", evidence_keys=["source"])
        for target, question in (("check", "aa bb cc dd"), ("refunds", "aa bb"), ("billing", "aa bb cc"),
                                 ("other_step", "aa bb cc dd"))
    ])
    linked = group("linked", "rule", "AA bb", 1)
    evidence = group("evidence", "evidence", "aa bb cc", 2)
    branch = group("branch", "branch", "aa bb cc", 3)
    rule = group("rule", "rule", "aa bb cc dd", 4)
    skipped = SimpleNamespace(id="scenario", change=SimpleNamespace(kind="scenario"))
    groups = [linked, evidence, branch, rule, skipped]
    key = graph_auto_evolution.graph_gap_key
    step, scene, module, _ = (key(graph.graph_key, gap) for gap in graph.gaps)
    targeted = {(scene, str(linked.change.source.section_revision_id))}
    digests, texts = [], []
    terms = graph_auto_evolution._terms

    def counted_key(graph_key, gap):
        digests.append(gap.target_key)
        return key(graph_key, gap)

    def counted_terms(value):
        texts.append(value)
        return terms(value)

    with monkeypatch.context() as patch:
        patch.setattr(graph_auto_evolution, "graph_gap_key", counted_key)
        patch.setattr(graph_auto_evolution, "_terms", counted_terms)
        assert graph_auto_evolution._matching_gaps(graph, groups, targeted) == {
            "linked": [scene], "evidence": [], "branch": [step, module], "rule": [step], "scenario": [],
        }
    assert digests == ["check", "refunds", "billing"]
    assert len(texts) == 4 + len(digests)
    assert graph_auto_evolution._reconcile(graph, groups, targeted) == {
        scene: graph_auto_evolution.evidence_for(linked).key,
        module: graph_auto_evolution.evidence_for(branch).key,
        step: sorted([graph_auto_evolution.evidence_for(group).key for group in (branch, rule)]),
    }


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_graph_progress_reuses_facts_after_reopening_and_rechecks_invalidated_maps(auto, monkeypatch):
    from sqlalchemy import text

    from vks_api.graph_read_facts import GraphReadFacts

    pilot, pid, aid, _, _, _, _ = auto
    web, service = pilot["web"], pilot["service"]
    job_id = import_document(auto, "# 审批退款\n\n审批退款超时后，进入渠道回查原单。\n")
    service.process_job(job_id)
    path = (f"/api/v3/projects/{pid}/business-graphs/gaps/overview"
            f"?analysis_set_id={aid}&summary=true&construction=true")
    assert data(web.get(path))["available_count"] == 1

    def read_facts(table):
        with service.Session() as s:
            return s.scalar(text(f"SELECT count(*) FROM {table} WHERE project=:pid"), {"pid": pid})

    assert read_facts("graph_read_selection")
    assert read_facts("graph_read_section_map")
    expected = data(web.get(path))
    observed = []
    original = GraphReadFacts.persist

    def observe(facts, s):
        observed.append((len(facts.new_selections), len(facts.new_members)))
        return original(facts, s)

    monkeypatch.setattr(GraphReadFacts, "persist", observe)
    service.engine.dispose()
    assert data(web.get(path)) == expected
    assert not observed

    with service.Session.begin() as s:
        # An administrative update invalidates complete-map proofs even if the
        # changed chapter was not cited by the current graph.
        s.execute(text("UPDATE entity_revision SET name=name WHERE project_id=:pid"), {"pid": pid})
    assert not read_facts("graph_read_section_map")
    assert data(web.get(path)) == expected
    assert observed and observed[-1][1] > 0
    assert read_facts("graph_read_section_map")


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
@pytest.mark.parametrize("construction", [False, True])
def test_graph_summary_outline_survives_reopen_and_rechecks_evidence_permissions(auto, monkeypatch, construction):
    from sqlalchemy import text
    from vks_api import business_graph_generation, graph_progress_outline

    pilot, pid, _, _, _, _, frozen = auto
    web, service = pilot["web"], pilot["service"]
    path = f"/api/v3/projects/{pid}/business-graphs/gaps/overview"
    params = {"release_id": frozen["release_id"], "summary": True, "construction": construction}
    with service.Session() as s:
        assert s.scalar(text("SELECT count(*) FROM graph_read_outline")) == 1

    full = data(web.get(path, params=params, headers=pilot["full"]))
    assert full["available_count"] == 1
    assert "private_scenario" in {row["key"] for row in full["modules"][0]["scenarios"]}

    def archive_read(*args, **kwargs):
        pytest.fail("a stored outline should suffice for a graph summary")

    service.engine.dispose()
    graph_progress_outline._decode_outline.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(business_graph_generation, "read_graph_object", archive_read)
        assert data(web.get(path, params=params, headers=pilot["full"])) == full
        restricted = data(web.get(path, params=params, headers=pilot["limited"]))
        assert "private_scenario" not in {row["key"] for row in restricted["modules"][0]["scenarios"]}
        assert restricted["gap_count"] < full["gap_count"]

    with service.Session.begin() as s:
        s.execute(text("UPDATE graph_read_outline SET body='{}'"))
    assert data(web.get(path, params=params, headers=pilot["full"])) == full
    with service.Session() as s:
        assert s.scalar(text("SELECT body FROM graph_read_outline")) != "{}"


def test_document_import_updates_formal_graph_without_manual_mapping(auto):
    pilot, pid, aid, base, csrf, versions, frozen = auto
    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    text = (
        "# 退款操作说明\n\n"
        "审批退款时必须核对原实收单。\n"
        "审批退款驳回时进入人工复核。\n"
        "审批退款通过后当日将退款记录状态由待审批更新为已批准。\n"
        "审批退款成功后不得重复发起。\n"
    )
    automatic = import_document(auto, text)
    assert automatic
    service.process_job(automatic)
    response = web.get(base + "/automatic/" + automatic)
    status = data(response)
    assert status["state"] == "applied", status
    [update] = status["updates"]
    assert update["graph_key"] == "example" and update["step_key"] == "secret_step"
    assert update["new_steps"] and update["effects"] == 1
    graph = web.get(pilot["prefix"] + "/example/scenarios/normal", params={"analysis_set_id": aid})
    current = data(graph)
    assert 0 < response.json()["meta"]["graph_updates_sequence"] <= graph.json()["meta"]["graph_read_sequence"]
    node = next(row for row in current["steps"] if row["key"] == "secret_step")
    assert node["action"] == "审批退款" and {item["kind"] for item in node["knowledge"]} >= {"rule", "idempotency"}
    assert any(row["from_step"] == "secret_step" and row["outcome"] == "人工复核" for row in current["transitions"])
    assert any((row["timing"], row["before"], row["after"]) == ("当日", "待审批", "已批准") for row in current["effects"])
    internal = data(web.get(pilot["prefix"] + "/example", params={"analysis_set_id": aid}))["source_release_id"]
    assert versions.context(owner, pid, selector="latest_saved")["release_id"] == frozen["release_id"]
    assert all(row["id"] != internal for row in MaterialService(service).library(owner, pid, aid)["versions"])
    with pytest.raises(DomainError, match="未找到"):
        versions.set_version_deleted(owner, pid, internal, True, "internal-delete")
    old = data(web.get(pilot["prefix"] + "/example/scenarios/normal", params={"release_id": frozen["release_id"]}))
    assert next(row for row in old["steps"] if row["key"] == "secret_step").get("knowledge") is None
    retry = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid},
                          headers={"Idempotency-Key": "repeat-auto", "X-CSRF-Token": csrf}))
    service.process_job(retry["id"])
    result = data(web.get(base + "/automatic/" + retry["id"]))
    assert not result["updates"], result
    assert versions.context(owner, pid)["commit_id"] == update["commit_id"]
    with service.Session() as s:
        assert s.scalar(select(GraphEvolutionFactTarget.fact_id).where(
            GraphEvolutionFactTarget.project_id == pid, GraphEvolutionFactTarget.graph_key == "example",
        ))


def test_reassessment_preserves_all_verified_evidence_on_the_same_step(auto):
    pilot, pid, aid, base, csrf, _, frozen = auto
    service, web = pilot["service"], pilot["web"]
    saved_path = pilot["prefix"] + "/example/scenarios/normal"
    saved_query = {"release_id": frozen["release_id"]}
    before = data(web.get(saved_path, params=saved_query))
    rules = [f"审批退款时必须核对第 {number} 份原实收单。" for number in range(1, 126)]
    document_job = import_document(auto, "# 审批退款\n\n" + "\n".join(rules), "example.md")
    service.cancel_job(pilot["owner"], document_job, pid=pid)
    queued = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid, "graph_keys": ["example"]},
                               headers={"Idempotency-Key": "many-step-citations", "X-CSRF-Token": csrf}))
    service.process_job(queued["id"])

    status = data(web.get(base + "/automatic/" + queued["id"]))
    assert status["state"] == "applied", status
    assert len(status["updates"]) == 1
    current = scene(auto)
    step = next(row for row in current["steps"] if row["key"] == "secret_step")
    assert {item["text"] for item in step["knowledge"]} == set(rules)
    assert len(step["evidence_keys"]) > 120
    assert {item["evidence_key"] for item in step["knowledge"]} <= set(step["evidence_keys"])
    assert data(web.get(saved_path, params=saved_query)) == before


@pytest.mark.parametrize("auto", ["large"], indirect=True)
def test_save_one_graph_with_461_changes_and_read_its_complete_history(auto):
    pilot, pid, aid, base, csrf, versions, _ = auto
    service, web, owner = pilot["service"], pilot["web"], pilot["owner"]
    blocks = [
        "\n".join(f"审批退款时必须核对第 {number} 份原实收单。" for number in range(start, min(start + 60, 462)))
        for start in range(1, 462, 60)
    ]
    document = "\n\n".join(f"## 审批退款 {index + 1}\n\n{block}" for index, block in enumerate(blocks))
    pending = import_document(auto, document, "example.md")
    service.cancel_job(owner, pending, pid=pid)
    original = versions.context(owner, pid)["commit_id"]
    run = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "preview": True,
    }, headers={"Idempotency-Key": "large-preview", "X-CSRF-Token": csrf}))
    service.process_job(run["id"])
    path = base + "/automatic/" + run["id"]
    receipt = data(web.get(path))
    assert receipt["state"] == "preview_ready", receipt
    [preview] = receipt["previews"]
    assert preview["change_count"] == 461 and preview["can_save"]
    assert versions.context(owner, pid)["commit_id"] == original
    preview_path = path + "/previews/" + preview["id"]
    full = web.get(preview_path)
    compact = web.get(preview_path, params={"summary": True})
    full_data, compact_data = data(full), data(compact)
    assert full_data["scenes"] == compact_data["scenes"]
    assert full_data["resolved_gaps"] == compact_data["resolved_gaps"]
    assert len(full_data["groups"]) == len(compact_data["groups"]) == 461
    assert len(compact.content) < len(full.content) / 3
    for before, after in zip(full_data["groups"], compact_data["groups"], strict=True):
        assert after == {
            **{key: before[key] for key in ("step_label", "document_label", "section_label")},
            "change": {key: before["change"][key] for key in ("kind", "scenario_key", "step_key")},
        }
    saved = data(web.post(path + "/previews/save", json={"preview_ids": [preview["id"]]},
        headers={"Idempotency-Key": "save-large-preview", "X-CSRF-Token": csrf}))
    assert saved["state"] == "applied", saved
    step = next(row for row in scene(auto)["steps"] if row["key"] == "secret_step")
    assert len(step["knowledge"]) == 461
    history = data(web.get(f"/api/v5/projects/{pid}/graph-evolution/facts/example", params={"analysis_set_id": aid}))
    from vks_api.graph_evolution import _decode_snapshot, _encode_snapshot
    from vks_api.graph_evolution_contracts import GraphEvolutionSnapshot
    snapshot = GraphEvolutionSnapshot.model_validate(history)
    assert len(snapshot.groups) == 461 and len(snapshot.model_dump_json().encode()) > 1024 * 1024
    compact = _encode_snapshot(snapshot)
    assert len(compact) < 1024 * 1024 and _decode_snapshot(compact) == snapshot


def test_large_graph_archive_uses_the_same_limit_at_preview_save_and_export(auto, monkeypatch):
    from vks_api import business_graphs
    from vks_api.graph_offline_replay import GraphReplayPacket

    pilot, pid, aid, base, csrf, versions, _ = auto
    service, web, owner = pilot["service"], pilot["web"], pilot["owner"]
    description = "核对原交易、入账状态、退款申请与实收记录，供财务复核，" * 18
    rules = [f"审批退款时必须核对第 {number} 份原实收单，{description}并记录处理结果。" for number in range(320)]
    document = "\n\n".join(f"## 审批退款 {start}\n\n" + "\n".join(rules[start:start + 30])
                           for start in range(0, len(rules), 30))
    service.cancel_job(owner, import_document(auto, document, "example.md"), pid=pid)
    original = versions.context(owner, pid)["commit_id"]

    def analyze(key):
        run = accepted(web.post(base + "/automatic", json={
            "analysis_set_id": aid, "graph_keys": ["example"], "preview": True,
        }, headers={"Idempotency-Key": key, "X-CSRF-Token": csrf}))
        service.process_job(run["id"])
        path = base + "/automatic/" + run["id"]
        assert versions.context(owner, pid)["commit_id"] == original
        return path, data(web.get(path))

    with monkeypatch.context() as change:
        change.setattr(business_graphs, "MAX_GRAPH_ARCHIVE_BYTES", business_graphs.MAX_GRAPH_BYTES)
        _, blocked = analyze("too-large-archive")
    assert not blocked["previews"]
    assert any(item["graph_key"] == "example" and item["kind"] == "limit" and "图谱归档" in item["message"]
               for item in blocked["review"])

    path, ready = analyze("within-archive-limit")
    [preview] = ready["previews"]
    assert preview["can_save"] and preview["change_count"] == len(rules)
    [update] = data(web.post(path + "/previews/save", json={"preview_ids": [preview["id"]]},
        headers={"Idempotency-Key": "save-large-archive", "X-CSRF-Token": csrf}))["updates"]
    step = next(row for row in scene(auto)["steps"] if row["key"] == "secret_step")
    assert {item["text"] for item in step["knowledge"]} == set(rules)

    revision = update["revision_id"]
    packet = GraphReplayPacket.model_validate(data(web.get(
        f"/api/v5/projects/{pid}/graph-evolution/revisions/{revision}/offline-package",
        params={"graph_key": "example", "commit_id": update["commit_id"]},
    )))
    assert business_graphs.MAX_GRAPH_BYTES < len(packet.graph_archive.encode()) <= business_graphs.MAX_GRAPH_ARCHIVE_BYTES
    archive, facts = packet.decode()
    assert str(archive.preview_id) == revision and archive.inputs == archive.graph.evidence
    assert len(facts.groups) == len(rules)


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_findings_require_explicit_selection_and_save_only_reviewed_changes(auto):
    pilot, pid, aid, base, csrf, versions, _ = auto
    service, web, owner = pilot["service"], pilot["web"], pilot["owner"]
    branch = "审批退款超时时进入渠道回查原单。"
    rule = "审批退款时必须核对原实收单。"
    service.cancel_job(owner, import_document(auto, f"# 审批退款\n\n{branch}\n{rule}\n", "example.md"), pid=pid)
    original = versions.context(owner, pid)["commit_id"]

    def headers(key):
        return {"Idempotency-Key": key, "X-CSRF-Token": csrf}

    run = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "analyze_only": True,
    }, headers=headers("review-gaps")))
    service.process_job(run["id"])
    path = base + "/automatic/" + run["id"]
    status = data(web.get(path))
    assert status["state"] == "analysis_ready" and not status["previews"] and not status["updates"]
    [batch] = data(web.get(path + "/findings"))
    assert batch["graph_key"] == "example" and batch["can_generate"]
    found = {row["evidence"]["quote"]: row for row in batch["findings"]}
    assert {branch, rule} <= found.keys()
    assert found[branch]["gap_keys"] and not found[branch]["review_reason"]
    saved_findings = base + "/automatic/findings"
    [last] = data(web.get(saved_findings, params={"analysis_set_id": aid, "graph_key": "example"}))
    assert [item["id"] for item in last["findings"]] == [found[branch]["id"]]
    assert data(web.get(saved_findings, params={"analysis_set_id": aid, "graph_key": "different"})) == []
    assert versions.context(owner, pid)["commit_id"] == original

    def select(idempotency, group):
        return web.post(path + "/previews", json={"selections": [{"graph_key": "example", "finding_ids": [group]}]},
                        headers=headers(idempotency))

    assert select("incorrect-finding", "0" * 64).status_code == 422
    preview_status = data(select("generate-branch-only", found[branch]["id"]))
    assert preview_status["state"] == "preview_ready" and not preview_status["updates"]
    [preview] = preview_status["previews"]
    assert data(select("generate-branch-only", found[branch]["id"]))["previews"] == [preview]
    detail = data(web.get(path + "/previews/" + preview["id"]))
    assert [group["id"] for group in detail["groups"]] == [found[branch]["id"]]
    assert versions.context(owner, pid)["commit_id"] == original

    saved = data(web.post(path + "/previews/save", json={"preview_ids": [preview["id"]]}, headers=headers("save-branch")))
    assert saved["state"] == "applied" and len(saved["updates"]) == 1
    [remaining] = data(web.get(path + "/findings"))
    assert not remaining["can_generate"]
    assert [item["id"] for item in remaining["findings"]] == [found[rule]["id"]]
    current = scene(auto)
    assert any(edge["outcome"] == "渠道回查原单" for edge in current["transitions"])
    assert not any(item["text"] == rule for step in current["steps"] for item in step.get("knowledge", []))


def test_automatic_table_extracts_complete_rows_and_applies_verified_parts(auto):
    pilot, _, _, base, _, _, _ = auto
    quote = "| 跨班 | 审批退款时必须核对班次归档清单 |"
    table = ("# 审批退款\n\n| 项目 | 规则 |\n| --- | --- |\n"
             "| 太长的一行 | 审批退款必须核对" + "甲" * 2300 + " |\n" + quote + "\n")
    job = import_document(auto, table, "long-table.md")
    pilot["service"].process_job(job)
    result = data(pilot["web"].get(base + "/automatic/" + job))
    assert result["state"] == "applied", result
    assert result["progress"]["failed"] == 1
    [update] = result["updates"]
    step = next(row for row in scene(auto)["steps"] if row["key"] == update["step_key"])
    assert any(item["text"] == quote for item in step["knowledge"])
    assert not any("甲甲" in item["text"] for item in step["knowledge"])


def test_full_workspace_reassessment_reaches_unlinked_documents(auto):
    pilot, pid, aid, base, csrf, _, _ = auto
    service, web = pilot["service"], pilot["web"]
    quote = "审批退款时必须核对公共档案中的纸质回执。"
    pending = import_document(auto, "# 通用规范\n\n" + quote + "\n", "unlinked.md")
    service.cancel_job(pilot["owner"], pending, pid=pid)
    for key, form in [("scoped", {"graph_keys": ["example"]}), ("full", {})]:
        queued = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid, **form},
                                   headers={"X-CSRF-Token": csrf, "Idempotency-Key": key}))
        service.process_job(queued["id"])
        result = data(web.get(base + "/automatic/" + queued["id"]))
        assert (result["state"] == "applied") is (key == "full")
    assert any(item["text"] == quote for row in scene(auto)["steps"] for item in row.get("knowledge", []))


def test_large_workspace_reassessment_scans_all_chapters_in_batches(auto, monkeypatch):
    from collections import deque
    from sqlalchemy import event

    pilot, pid, aid, base, csrf, _, _ = auto
    service, web = pilot["service"], pilot["web"]
    chapters = 6001
    text = "# 归档目录\n\n" + "".join(f"## 附录 {number}\n\n归档资料。\n\n" for number in range(chapters - 1))
    document_job = import_document(auto, text + "## 审批退款\n\n审批退款时必须核对原实收单。\n")
    service.cancel_job(pilot["owner"], document_job, pid=pid)

    batches, lookups = [], []
    samples = deque(maxlen=128)
    monkeypatch.setattr(service.projections, "scan_samples", samples)
    rule_batch = ScanWorker._rule_batch

    def observe(_conn, _cursor, statement, *_):
        if "FROM graph_evolution_extraction" in statement:
            lookups.append(statement)

    def record_batch(worker, section_ids):
        batches.append(len(section_ids))
        return rule_batch(worker, section_ids)

    monkeypatch.setattr(ScanWorker, "_rule_batch", record_batch)
    run = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid},
                            headers={"Idempotency-Key": "reassess-large-workspace", "X-CSRF-Token": csrf}))
    event.listen(service.engine, "before_cursor_execute", observe)
    try:
        service.process_job(run["id"])
    finally:
        event.remove(service.engine, "before_cursor_execute", observe)

    status = data(web.get(base + "/automatic/" + run["id"]))
    assert status["state"] == "applied", status
    assert len(batches) > 1 and max(batches) <= 200
    assert 0 < len(lookups) <= 2 * len(batches)
    sample, = samples
    assert sample["completed"] and sample["mode"] == "automatic" and sample["queue_ms"] >= 0
    assert sample["model_ms"] == 0 and min(sample[k] for k in ("read_ms", "validation_ms", "write_ms")) > 0
    assert sum(sample[k + "_ms"] for k in ("read", "validation", "model", "write", "other")) == pytest.approx(
        sample["elapsed_ms"]
    )
    with service.Session() as s:
        processed = s.scalar(select(func.count()).select_from(GraphEvolutionChapter).where(
            GraphEvolutionChapter.run_id == run["id"], GraphEvolutionChapter.state.in_(("analyzed", "reused")),
        ))
    assert processed >= chapters
    step = next(row for row in scene(auto)["steps"] if row["key"] == "secret_step")
    assert any(item["text"] == "审批退款时必须核对原实收单。" for item in step["knowledge"])


@pytest.mark.parametrize("auto", ["handoff"], indirect=True)
def test_scoped_reassessment_reads_named_supplements_and_updates_selected_graphs(auto):
    pilot, pid, aid, base, csrf, _, _ = auto
    service, web = pilot["service"], pilot["web"]
    import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n", "example.md")
    pending = import_document(auto, "# 财务对账\n\n财务对账查看财务凭据 secret_step 时必须核对结算账户。\n", "finance.md")
    service.cancel_job(pilot["owner"], pending, pid=pid)

    def analyze(keys, idem):
        queued = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid, "graph_keys": keys},
                                   headers={"Idempotency-Key": idem, "X-CSRF-Token": csrf}))
        assert queued["graph_keys"] == sorted(keys) and queued["progress"] is None
        service.process_job(queued["id"])
        result = data(web.get(base + "/automatic/" + queued["id"]))
        assert result["timing"]["started_at"] and result["timing"]["updated_at"]
        assert result["progress"]["total"] == result["progress"]["processed"] > 0
        with service.Session() as s:
            paths = {row.get("relative_path", "") for row in s.scalars(select(Revision.locator).join(
                GraphEvolutionChapter, Revision.id == GraphEvolutionChapter.document_revision_id,
            ).where(GraphEvolutionChapter.run_id == queued["id"], GraphEvolutionChapter.state != "removed"))}
        return {item["graph_key"] for item in result["updates"]}, {Path(path).name for path in paths}

    updated, files = analyze(["example"], "example-only")
    assert updated == {"example"} and "example.md" in files and "finance.md" not in files
    updated, files = analyze(["finance", "example"], "two-selected")
    assert updated == {"finance"} and {"finance.md", "example.md"} <= files


@pytest.mark.parametrize("auto", ["handoff"], indirect=True)
def test_manual_batch_keeps_formal_graphs_until_selected_previews_are_saved(auto):
    pilot, pid, aid, base, csrf, versions, _ = auto
    service, web, owner = pilot["service"], pilot["web"], pilot["owner"]
    refund = "审批退款时必须核对原实收单。"
    finance = "财务对账查看财务凭据 secret_step 时必须核对结算账户。"
    import_document(auto, f"# 审批退款\n\n{refund}\n", "example.md")
    pending = import_document(auto, f"# 财务对账\n\n{finance}\n", "finance.md")
    service.cancel_job(owner, pending, pid=pid)
    original = versions.context(owner, pid)["commit_id"]

    def headers(key):
        return {"Idempotency-Key": key, "X-CSRF-Token": csrf}

    started = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example", "finance"], "preview": True,
    }, headers=headers("review-batch")))
    service.process_job(started["id"])
    path = base + "/automatic/" + started["id"]
    ready = data(web.get(path))
    assert ready["state"] == "preview_ready" and not ready["updates"], ready
    assert versions.context(owner, pid)["commit_id"] == original
    items = {row["graph_key"]: row["id"] for row in ready["previews"] if row["can_save"]}
    assert items.keys() == {"example", "finance"}
    diagnosis = f"/api/v5/projects/{pid}/graph-evolution/proposals/{items['example']}"
    assert web.get(diagnosis).status_code == 404
    assert web.post(diagnosis + "/rebase", json={}, headers=headers("rebase-preview")).status_code == 404
    for key, quote in (("example", refund), ("finance", finance)):
        detail = data(web.get(path + "/previews/" + items[key]))
        assert detail["scenes"] and any(group["change"]["source"]["quote"] == quote for group in detail["groups"])
        assert all(group["after"] for group in detail["groups"])
    assert not any(item["text"] == refund for row in scene(auto)["steps"] for item in row.get("knowledge", []))

    save = path + "/previews/save"
    first = data(web.post(save, json={"preview_ids": [items["example"]]}, headers=headers("save-one")))
    assert first["state"] == "preview_ready"
    assert [row["graph_key"] for row in first["updates"]] == ["example"]
    assert any(item["text"] == refund for row in scene(auto)["steps"] for item in row.get("knowledge", []))
    finance_path = pilot["prefix"] + "/finance/scenarios/normal"
    assert not any(row.get("knowledge") for row in data(web.get(finance_path, params={"analysis_set_id": aid}))["steps"])
    assert data(web.post(save, json={"preview_ids": [items["example"]]}, headers=headers("save-one"))) == first

    last = data(web.post(save, json={"preview_ids": [items["finance"]]}, headers=headers("save-other")))
    assert last["state"] == "applied" and {row["graph_key"] for row in last["updates"]} == {"example", "finance"}
    assert data(web.get(path + "/previews/" + items["finance"]))["scenes"]


def test_manual_preview_refuses_a_changed_graph_without_overwriting_it(auto):
    from tests.interactive.test_business_graph_authoring import authoring, save, writer

    pilot, pid, aid, base, csrf, versions, _ = auto
    service, web, owner = pilot["service"], pilot["web"], pilot["owner"]
    pending = import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n", "example.md")
    service.cancel_job(owner, pending, pid=pid)
    run = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "preview": True,
    }, headers={"Idempotency-Key": "preview-before-edit", "X-CSRF-Token": csrf}))
    service.process_job(run["id"])
    path = base + "/automatic/" + run["id"]
    [preview] = data(web.get(path))["previews"]
    info = data(web.get(pilot["prefix"] + "/example", params={"analysis_set_id": aid}))
    headers = writer(pilot)
    context = authoring(pilot, headers, info["source_release_id"])
    assert save(pilot, headers, context, {**context["graph"], "title": "才保存的正式图谱"}).is_success
    original = versions.context(owner, pid)["commit_id"]
    response = web.post(path + "/previews/save", json={"preview_ids": [preview["id"]]},
                        headers={"Idempotency-Key": "save-stale", "X-CSRF-Token": csrf})
    assert response.status_code == 412, response.text
    assert not data(web.get(path))["updates"]
    assert versions.context(owner, pid)["commit_id"] == original


def test_same_scope_conflict_leaves_other_safe_changes_applied(auto):
    pilot, _, _, base, csrf, _, _ = auto
    first = import_document(auto, "# 人工复核\n\n审批退款超时时进入人工复核。\n", "manual-review.md")
    job = import_document(auto, "# 审批退款\n\n"
        "审批退款超时时进入自动查询。\n审批退款时必须核对原实收单。\n", "auto-query.md")
    assert first == job
    pilot["service"].process_job(job)
    state = data(pilot["web"].get(base + "/automatic/" + job))
    assert state["state"] == "applied", state
    [conflict] = [item for item in state["review"] if item["choice_id"]]
    assert any("人工复核" in quote for quote in conflict["quotes"])
    assert any("自动查询" in quote for quote in conflict["quotes"])
    assert any("核对原实收单" in item["text"] for row in scene(auto)["steps"] for item in row.get("knowledge", []))
    assert not any(row["outcome"] in {"人工复核", "自动查询"} for row in scene(auto)["transitions"])

    selected = next(option for option, quote in zip(conflict["choices"], conflict["quotes"], strict=True) if "人工复核" in quote)
    queued = accepted(pilot["web"].post(base + "/automatic/" + job + "/resolve",
        json={"choice_id": conflict["choice_id"], "option": selected},
        headers={"Idempotency-Key": "choose-real-conflict", "X-CSRF-Token": csrf}))
    pilot["service"].process_job(queued["id"])
    finished = data(pilot["web"].get(base + "/automatic/" + queued["id"]))
    assert finished["state"] == "applied", finished
    assert any(row["outcome"] == "人工复核" for row in scene(auto)["transitions"])


def test_separate_applicability_keeps_both_branches(auto):
    pilot, _, _, base, _, _, _ = auto
    import_document(auto, "# 线上退款\n\n审批退款线上渠道超时时进入自动查询。\n", "online.md")
    job = import_document(auto, "# 线下退款\n\n审批退款线下渠道超时时进入人工复核。\n", "offline.md")
    pilot["service"].process_job(job)
    state = data(pilot["web"].get(base + "/automatic/" + job))
    assert state["state"] == "applied", state
    assert not [item for item in state["review"] if item["kind"] == "conflict"]
    assert {row["outcome"] for row in scene(auto)["transitions"]} >= {"自动查询", "人工复核"}


@pytest.mark.parametrize("auto", ["legacy"], indirect=True)
def test_legacy_graph_is_adopted_by_an_ordinary_document_event(auto):
    pilot, _, _, base, _, _, _ = auto
    web, service = pilot["web"], pilot["service"]
    adoption = data(web.get(base + "/adoption"))
    assert adoption["eligible"] == 1
    job = import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n")
    service.process_job(job)
    update = data(web.get(base + "/automatic/" + job))
    assert update["state"] == "applied", update
    assert next(row for row in scene(auto)["steps"] if row["key"] == "secret_step")["knowledge"]


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_gap_closes_only_after_formal_branch_and_evidence_are_readable(auto, monkeypatch):
    pilot, _, aid, base, _, _, frozen = auto
    web, service = pilot["web"], pilot["service"]
    overview = pilot["prefix"] + "/gaps/overview"
    query = {"analysis_set_id": aid}
    [initial] = scene(auto)["gaps"]
    assert initial["status"] == "未补资料"
    quote = "4. 审批退款超时时进入渠道回查原单。"
    job = import_document(auto, f"# 渠道回查\n\n{quote}\n")
    assert scene(auto)["gaps"] == [initial]
    assert data(web.get(overview, params=query))["closed_gap_count"] == 0

    service.process_job(job)

    status = data(web.get(base + "/automatic/" + job))
    assert status["state"] == "applied", status
    assert status["updates"][0]["resolved_gaps"] == [initial["key"]]
    current = scene(auto)
    assert current["gaps"][0]["status"] == "已核实"
    edge = next(row for row in current["transitions"] if row["outcome"] == "渠道回查原单")
    assert edge["condition"] == "审批退款超时时"
    assert any(row["key"] in edge["evidence_keys"] and row["claim"] == quote
               for row in current["evidence"])
    latest = data(web.get(overview, params=query))
    assert latest["gap_count"] == 0 and latest["closed_gap_count"] == 1
    assert latest["modules"][0]["gaps"][0]["auto_updated"]

    from vks_api.versioning.state_tree import StateTree

    original_records = StateTree.records

    def scoped_records(tree, project, root, collection):
        assert collection != "entities", "Graph overview must not read unrelated historical revisions"
        yield from original_records(tree, project, root, collection)

    previews = test_business_graphs.PrototypePreviews
    index_builds = []
    registered = previews._registered_pages

    def count_index(self, session, package):
        index_builds.append(package["revision_id"])
        return registered(self, session, package)

    with monkeypatch.context() as scoped:
        scoped.setattr(previews, "_registered_pages", count_index)
        # The earlier graph read may have warmed the full historical selection.
        scoped.setattr(service, "_snapshot_facts", {})
        scoped.setattr(StateTree, "records", scoped_records)
        summary = data(web.get(overview, params={**query, "summary": True, "construction": True}))
        assert summary["closed_gap_count"] == 1 and summary["gap_count"] == 0
        [module] = summary["modules"]
        assert module["dependency_status"] == "current"
        assert module["scenarios"]
    assert len(index_builds) == 1
    assert data(web.get(overview, params={"release_id": frozen["release_id"]}))["closed_gap_count"] == 0


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_snapshot_authoring_retains_unchanged_proofs_and_rejects_pending_evidence(auto):
    from tests.interactive.test_business_graph_authoring import authoring, save, writer

    pilot, pid, aid, _, _, versions, _ = auto
    service, owner = pilot["service"], pilot["owner"]
    text = "# 渠道回查\n\n4. 审批退款超时时进入渠道回查原单。\n"
    job, package = import_document(auto, text, with_package=True)
    service.process_job(job)
    assert scene(auto)["gaps"][0]["status"] == "已核实"
    saved = versions.save_workspace(owner, pid, {"name": "核实后", "analysis_set_id": aid}, "checked")
    headers = writer(pilot)
    context = authoring(pilot, headers, saved["release_id"])
    edited = {**context["graph"], "title": "仅修改标题"}
    response = save(pilot, headers, context, edited)
    assert response.is_success, response.text
    assert data(save(pilot, headers, context, edited)) == data(response)
    assert scene(auto)["gaps"][0]["status"] == "已核实"

    job = import_document(auto, text.replace("进入", "禁止进入"), package_id=package["package_id"])
    service.cancel_job(owner, job, pid=pid)
    changed = versions.save_workspace(owner, pid, {"name": "原文修订", "analysis_set_id": aid}, "changed")
    draft = authoring(pilot, headers, changed["release_id"])
    [candidate] = draft["pending_evidence"].values()
    assert "禁止进入" in candidate["claim"]
    assert draft["save_blockers"]
    failure = save(pilot, headers, draft, draft["graph"])
    assert failure.status_code == 422
    assert set(failure.json()["error"]["details"]["evidence_keys"]) == set(draft["pending_evidence"])
    assert authoring(pilot, headers, saved["release_id"])["graph"] == edited


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_verify_graph_save_in_workspace_without_changing_frozen_gaps(auto):
    from tests.interactive.test_business_graph_authoring import authoring, save, writer

    pilot, pid, aid, _, csrf, versions, frozen = auto
    web, prefix = pilot["web"], pilot["prefix"]
    headers = writer(pilot)
    rid = frozen["release_id"]
    scope = {"release_id": rid}
    old = authoring(pilot, headers, rid)
    assert len(old["graph"]["gaps"]) == 1
    updated = {**old["graph"], "gaps": []}
    stored = data(save(pilot, headers, old, updated))
    check = stored["workspace_check"]
    assert check["analysis_set_id"] == aid and check["graph_key"] == "example"
    assert check["open_gap_count"] == check["closed_gap_count"] == 0
    assert data(save(pilot, headers, old, updated)) == stored == authoring(pilot, headers, rid)

    snapshot = data(web.get(prefix + "/gaps/overview", params=scope))
    assert snapshot["gap_count"] == 1
    assert snapshot["modules"][0]["workspace_check"] == check
    plan = prefix + "/improvement-plan"
    report = data(web.post(plan, json={**scope, "graph_key": "example"}, headers={"X-CSRF-Token": csrf}))
    assert report["modules"][0]["workspace_check"] == check
    assert report["modules"][0]["counts"]["evidence_needed"] == 1
    params = {key: check[key] for key in ("analysis_set_id", "graph_key")}
    live = data(web.post(plan, json=params, headers={"X-CSRF-Token": csrf}))
    assert "evidence_needed" not in live["modules"][0]["counts"]
    new = versions.save_workspace(pilot["owner"], pid, {"name": "复查", "analysis_set_id": aid}, "verify")
    assert data(web.get(prefix + "/gaps/overview", params={"release_id": new["release_id"]}))["gap_count"] == 0


def test_document_revision_enriches_the_same_step_and_reanchors_old_evidence(auto):
    pilot, _, _, base, _, _, _ = auto
    web, service = pilot["web"], pilot["service"]
    original = "# 退款操作说明\n\n## 核对单据\n\n审批退款时必须核对原实收单。\n"
    first, package = import_document(auto, original, with_package=True)
    service.process_job(first)
    before = scene(auto)
    old_proof = next(row for row in before["evidence"] if "必须核对原实收单" in row["claim"])
    second = import_document(auto, original + "\n## 驳回后续操作\n\n审批退款驳回时进入人工复核。\n",
                             package_id=package["package_id"])
    assert second != first
    service.process_job(second)
    status = data(web.get(base + "/automatic/" + second))
    assert status["state"] == "applied", status
    after = scene(auto)
    assert sum(row["label"] == "审批退款" for row in after["steps"]) == 1
    assert any(row["from_step"] == "secret_step" and row["outcome"] == "人工复核" for row in after["transitions"])
    evidence = next(row for row in after["evidence"] if row["key"] == old_proof["key"])
    assert evidence["document_revision_id"] != old_proof["document_revision_id"]
    assert evidence["claim"] == old_proof["claim"]


def test_automatic_analysis_uses_local_evidence_even_with_a_configured_model(auto, monkeypatch):
    from vks_api import ai_gateway
    from vks_api.graph_evolution_models import GraphEvolutionRun

    pilot, pid, aid, base, csrf, versions, _ = auto
    service, web, owner = pilot["service"], pilot["web"], pilot["owner"]
    quote = "审批退款时必须核对原实收单。"
    def model(*_args, **_kwargs):
        pytest.fail("automatic graph analysis must not send a model request")

    monkeypatch.setattr(ai_gateway, "request_model", model)
    with service.db() as s:
        s.add(ai_gateway.ModelPolicy(project_id=pid, settings={
            "enabled": True, "allow_external": True, "allow_source": True, "model_id": "fixture",
        }))
    job = import_document(auto, "# 审批退款\n\n" + quote + "\n")
    service.process_job(job)
    first = data(web.get(base + "/automatic/" + job))
    assert first["updates"], first
    # A user-requested analysis checks all readable chapters once. An unchanged repeat reuses that scope.
    checked = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid},
                        headers={"Idempotency-Key": "check-project", "X-CSRF-Token": csrf}))
    service.process_job(checked["id"])
    assert not data(web.get(base + "/automatic/" + checked["id"]))["updates"]
    retry = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid},
                          headers={"Idempotency-Key": "repeat-model-input", "X-CSRF-Token": csrf}))
    service.process_job(retry["id"])
    result = data(web.get(base + "/automatic/" + retry["id"]))
    assert not result["updates"]
    with service.Session() as s:
        assert s.get(GraphEvolutionRun, retry["id"]).scope["form"]["engine"] == "rules"
        counts = dict(s.execute(select(GraphEvolutionChapter.state, func.count()).where(
            GraphEvolutionChapter.run_id == retry["id"],
        ).group_by(GraphEvolutionChapter.state)).all())
        assert counts == {"reused": result["progress"]["total"]}
    assert versions.context(owner, pid)["commit_id"] == first["updates"][0]["commit_id"]


def test_resuming_an_old_automatic_model_scan_requires_a_new_local_task(auto):
    from vks_api.graph_evolution_models import GraphEvolutionRun

    pilot, pid, _, base, _, _, _ = auto
    job = import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n")
    with pilot["service"].db() as s:
        s.add(GraphEvolutionRun(id=job, job_id=job, project_id=pid, actor_id=pilot["owner"].id,
                                scope_hash="0" * 64, scope={"form": {"engine": "model"}}))
    pilot["service"].process_job(job)
    status = data(pilot["web"].get(base + "/automatic/" + job))
    assert status["state"] == "needs_attention" and not status["updates"], status
    assert "重新发起本地分析" in status["review"][0]["message"]


@pytest.mark.parametrize("auto", ["existing-effect"], indirect=True)
def test_cross_module_handoff_uses_the_published_graph_and_existing_entity(auto):
    pilot, _, _, base, _, _, _ = auto
    web, service = pilot["web"], pilot["service"]
    job = import_document(auto, "# 退款与财务交接\n\n"
                          "审批退款通过后将退款记录交接给财务对账。\n"
                          "审批退款通过后当日将退款记录状态由待审批更新为已批准。\n")
    service.process_job(job)
    status = data(web.get(base + "/automatic/" + job))
    assert status["state"] == "applied", status
    current = scene(auto)
    assert any((row["target_graph_key"], row["target_scenario_key"]) == ("finance", "normal") for row in current["impacts"])
    assert [row["key"] for row in current["data_objects"] if row["label"] == "退款记录"] == ["amount"]
    [effect] = [row for row in current["effects"] if row["after"] == "已批准"]
    assert effect["key"] == "existing-refund-state" and effect["object_key"] == "amount"
    assert "public" in effect["evidence_keys"] and len(effect["evidence_keys"]) == 2


@pytest.mark.parametrize(("operation", "phrases"), [
    ("create", ("创建退款记录", "生成退款记录", "新增一条退款记录")),
    ("delete", ("删除退款记录", "移除退款记录", "删除一条退款记录")),
])
def test_equivalent_data_writes_attach_evidence_to_one_effect(auto, operation, phrases):
    pilot, _, _, base, _, _, _ = auto
    web, service = pilot["web"], pilot["service"]
    first, second, third = [f"审批退款核对通过后{phrase}。" for phrase in phrases]
    job = import_document(auto, f"# 退款说明\n\n{first}\n\n{second}\n")
    service.process_job(job)
    status = data(web.get(base + "/automatic/" + job))
    assert status["state"] == "applied", status

    current = scene(auto)
    [effect] = [row for row in current["effects"] if row["operation"] == operation]
    assert {row["claim"] for row in current["evidence"] if row["key"] in effect["evidence_keys"]} == {first, second}

    another = import_document(auto, f"# 退款操作\n\n{third}\n", "refund-operation.md")
    service.process_job(another)
    status = data(web.get(base + "/automatic/" + another))
    assert status["state"] == "applied", status
    current = scene(auto)
    [saved] = [row for row in current["effects"] if row["operation"] == operation]
    assert saved["key"] == effect["key"]
    assert {row["claim"] for row in current["evidence"] if row["key"] in saved["evidence_keys"]} == {first, second, third}


def test_build_activity_refresh_skips_module_history_and_preserves_scope(auto, monkeypatch):
    from sqlalchemy import event
    from vks_api.graph_preview_jobs import KIND

    pilot, pid, aid, _, _, _, frozen = auto
    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    with service.db() as db:
        job = service._new_job(db, owner, pid, KIND, {
            "graph_key": "example", "source_release_id": frozen["release_id"], "form": {"analysis_set_id": aid},
        }, dispatch=False)
        job.state = "running"
        job_id = job.id
    path = f"/api/v5/projects/{pid}/tasks"
    scope = {"analysis_set_id": aid, "build_summary": True, "graph_only": True, "limit": 4}
    statements = []

    def observe(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement.casefold())

    event.listen(service.engine, "before_cursor_execute", observe)
    try:
        full = web.get(path, params=scope).json()
        assert full["meta"]["latest_builds"][0]["id"] == job_id
        assert any("row_number()" in statement for statement in statements)
        statements.clear()
        fast = web.get(path, params={**scope, "include_latest_builds": False}).json()
        assert "latest_builds" not in fast["meta"] and not any("row_number()" in statement for statement in statements)
        assert fast["data"] == full["data"]
        assert fast["meta"]["active_count"] == full["meta"]["active_count"] == 1
        assert fast["meta"]["build_visibility"] == full["meta"]["build_visibility"]
        revision = fast["meta"]["build_revision"]
        assert revision == full["meta"]["build_revision"]
    finally:
        event.remove(service.engine, "before_cursor_execute", observe)
    with service.db() as db:
        job = db.get(Job, job_id)
        job.state = "succeeded"
        job.result_json = {"preview_archived": True}
    full = web.get(path, params=scope).json()
    fast = web.get(path, params={**scope, "include_latest_builds": False}).json()
    assert full["data"] == fast["data"] == [] and full["meta"]["latest_builds"] == []
    assert fast["meta"]["active_count"] == full["meta"]["active_count"] == 0
    assert fast["meta"]["build_revision"] != revision
    archived_revision = fast["meta"]["build_revision"]
    with service.db() as db:
        db.get(Job, job_id).result_json = {"preview_archived": False}
    restored = web.get(path, params={**scope, "include_latest_builds": False}).json()
    assert restored["meta"]["build_revision"] != archived_revision
    assert restored["data"][0]["id"] == job_id

    # A records page resolves only the authorized labels for this page.
    from vks_api import business_graph_overview

    def no_gaps(*args, **kwargs):
        pytest.fail("build records must not project gap details")

    monkeypatch.setattr(business_graph_overview, "project_gaps", no_gaps)
    records = web.get(path, params={**scope, "build_summary": False}).json()
    assert records["meta"]["graph_labels"] == {"example": pilot["raw"]["menu"]["label"]}
    assert records["data"][0]["id"] == job_id


def test_indirect_data_change_is_reviewable_and_cannot_be_published(auto):
    pilot, pid, aid, base, csrf, versions, _ = auto
    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    weak = "审批退款时必须核对每月生成的公摊账单。"
    import_job = import_document(auto, f"# 审批退款\n\n{weak}\n")
    initial = scene(auto)["effects"]
    service.process_job(import_job)
    automatically = data(web.get(base + "/automatic/" + import_job))
    assert not automatically["updates"]
    assert scene(auto)["effects"] == initial
    before = versions.context(owner, pid)["commit_id"]
    run = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "analyze_only": True,
    }, headers={"X-CSRF-Token": csrf, "Idempotency-Key": "review-indirect-effect"}))
    service.process_job(run["id"])
    path = base + "/automatic/" + run["id"]
    [result] = data(web.get(path + "/findings"))
    [finding] = [row for row in result["findings"] if row["evidence"]["quote"] == weak]
    assert "核对操作、结果和适用条件" in finding["review_reason"]
    refused = web.post(path + "/previews", json={
        "selections": [{"graph_key": "example", "finding_ids": [finding["id"]]}],
    }, headers={"X-CSRF-Token": csrf, "Idempotency-Key": "refuse-indirect-effect"})
    assert refused.status_code == 422
    assert versions.context(owner, pid)["commit_id"] == before


@pytest.mark.parametrize("reclassified", [False, True])
def test_concurrent_user_commit_is_preserved_when_worker_replans(auto, monkeypatch, reclassified):
    from tests.interactive.test_business_graph_authoring import authoring, save, writer

    pilot, pid, aid, base, _, versions, _ = auto
    service, web, owner = pilot["service"], pilot["web"], pilot["owner"]
    job = import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n")
    info = data(web.get(pilot["prefix"] + "/example", params={"analysis_set_id": aid}))
    original = ScanWorker.prepare
    intervening = []

    def change_during_scan(worker):
        result = original(worker)
        if intervening:
            return result
        headers = writer(pilot)
        context = authoring(pilot, headers, info["source_release_id"])
        edited = {**context["graph"], "title": "用户刚刚更新的退款图"}
        if reclassified:
            step = next(row for row in edited["steps"] if row["key"] == "secret_step")
            step.update(label="读取租户名称", action="读取租户名称")
        response = save(pilot, headers, context, edited)
        assert response.is_success, response.text
        intervening.append(versions.context(owner, pid)["commit_id"])
        return result

    monkeypatch.setattr(ScanWorker, "prepare", change_during_scan)
    service.process_job(job)
    status = data(web.get(base + "/automatic/" + job))
    final = data(web.get(pilot["prefix"] + "/example", params={"analysis_set_id": aid}))
    assert final["title"] == "用户刚刚更新的退款图"
    knowledge = [item for row in scene(auto)["steps"] for item in row.get("knowledge", [])]
    if reclassified:
        assert status["state"] == "needs_attention", status
        assert not status["updates"] and not knowledge
        assert versions.context(owner, pid)["commit_id"] == intervening[0]
    else:
        assert status["state"] == "applied", status
        assert intervening[0] != status["updates"][0]["commit_id"]
        assert any("必须核对原实收单" in item["text"] for item in knowledge)


@pytest.mark.parametrize("auto", ["handoff"], indirect=True)
def test_daily_gap_panel_shows_formal_update_and_stops_polling(auto, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    pilot, pid, aid, _, _, _, _ = auto
    service, web = pilot["service"], pilot["web"]
    extra = "".join(f"\n## 附录 {number}\n\n归档资料。\n" for number in range(215))
    table = (
        "\n\n| 条件 | 核对要求 |\n"
        "| --- | --- |\n"
        '| <a id="field-original"></a>跨日 | 审批退款时必须核对原始回执 |\n'
        "| 跨班 | 审批退款时必须核对班次记录 |\n"
    )
    write = "审批退款通过后当日将退款记录状态由待审批更新为已批准。"
    initial = import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。\n" + write + "\n" + table + extra, "example.md")
    # Cancel the automatic document job to exercise the explicit gap action on the same input.
    service.cancel_job(pilot["owner"], initial, pid=pid)
    overview = data(web.get(pilot["prefix"] + "/gaps/overview", params={"analysis_set_id": aid}))
    labels = {row["graph_key"]: row["module_label"] for row in overview["modules"]}
    first_batch = Event()
    resume = Event()
    writing = Event()
    resume_write = Event()
    rule_batch = ScanWorker._rule_batch
    apply_graph = graph_auto_evolution._apply_graph

    def pause_after_first_batch(worker, ids):
        result = rule_batch(worker, ids)
        if not first_batch.is_set():
            first_batch.set()
            assert resume.wait(timeout=30)
        return result

    monkeypatch.setattr(ScanWorker, "_rule_batch", pause_after_first_batch)

    def pause_before_graph_write(*args, **kwargs):
        writing.set()
        assert resume_write.wait(timeout=30)
        return apply_graph(*args, **kwargs)

    monkeypatch.setattr(graph_auto_evolution, "_apply_graph", pause_before_graph_write)
    captures = os.getenv("VKS_AUTO_GRAPH_ARTIFACTS")
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=business-graphs")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            graph = page.get_by_role("region", name="图谱", exact=True)
            expect(graph.get_by_role("region", name="业务流程节点画布")).to_be_visible()
            expect(page.get_by_role("complementary", name="图谱模块")).to_be_visible()
            assert "#project=" in page.url and "view=business-graph&" in page.url
            expect(graph.get_by_role("button", name="返回图谱目录", exact=True)).to_have_count(0)
            expect(graph.get_by_role("button", name="图谱历史", exact=True)).to_be_visible()
            overview_routes = []
            recent_requests = []
            overview_pattern = re.compile(r"/business-graphs/gaps/overview[?].*construction=true")
            recent_pattern = re.compile(r"/tasks[?].*build_summary=true")

            def track_recent_request(request):
                if recent_pattern.search(request.url):
                    recent_requests.append(request)

            page.route(overview_pattern, lambda route: overview_routes.append(route))
            page.on("request", track_recent_request)
            with page.expect_request(lambda request: bool(overview_pattern.search(request.url))):
                page.goto(url + f"/#project={pid}&analysis={aid}&view=business-graphs&graph_tab=progress")
            management = page.get_by_role("region", name="图谱管理", exact=True)
            tabs = management.get_by_role("navigation", name="图谱管理分类")
            progress = management.get_by_role("region", name="构建进度")
            expect(tabs.get_by_role("button", name="构建进度")).to_have_attribute("aria-current", "page")
            expect(page).to_have_url(re.compile(r"view=links&reference_tab=graph-gaps&graph_tab=progress"))
            for name in ("项目证据", "项目发现", "重放离线修订", "业务问题"):
                expect(management.get_by_role("button", name=name, exact=True)).to_have_count(0)
            expect(management.get_by_role("button", name="导入图谱", exact=True)).to_be_visible()
            expect(progress.get_by_role("heading", name="近期图谱任务")).to_be_visible()
            expect(progress.get_by_text("正在读取图谱范围…", exact=True)).to_be_visible()
            assert len(overview_routes) == 1
            # Recent tasks can render while the directory is still in flight.
            assert len(recent_requests) == 1
            assert recent_requests[0].response().ok
            overview_routes.pop().continue_()
            page.remove_listener("request", track_recent_request)
            page.unroute(overview_pattern)
            build_menu = progress.get_by_role("list", name="构建业务分组")
            build_menu.get_by_role("listitem").filter(has_text=labels["example"]).get_by_role("button", name="查看图谱", exact=True).click()
            expect(graph.get_by_role("region", name="业务流程节点画布")).to_be_visible()
            graph.get_by_role("button", name="返回构建进度", exact=True).click()
            expect(progress).to_be_visible()
            tabs.get_by_role("button", name="构建记录").click()
            expect(management.get_by_role("region", name="构建记录", exact=True)).to_be_visible()
            page.goto(url + f"/#project={pid}&analysis={aid}&view=business-graphs&graph_tab=records")
            expect(tabs.get_by_role("button", name="构建记录")).to_have_attribute("aria-current", "page")
            expect(page).to_have_url(re.compile("reference_tab=graph-gaps&graph_tab=records"))
            page.get_by_role("navigation", name="项目工作区").get_by_role("button", name="业务图谱", exact=True).click()
            expect(graph.get_by_role("region", name="业务流程节点画布")).to_be_visible()
            graph.get_by_text("更多", exact=True).click()
            graph.get_by_role("button", name="资料缺口", exact=True).click()
            panel = page.get_by_role("region", name="资料缺口", exact=True)
            expect(page).to_have_url(re.compile("reference_tab=graph-gaps"))
            expect(page.get_by_role("dialog", name="图谱资料缺口")).to_have_count(0)
            panel.get_by_role("combobox", name="筛选模块状态").select_option("held")
            expect(panel.get_by_text("模型发送受限 0 题", exact=False)).to_be_visible()
            expect(panel.get_by_role("button", name="AI 重新核实", exact=True)).to_have_count(0)
            panel.get_by_role("combobox", name="筛选模块状态").select_option("all")
            analyze = panel.get_by_role("button", name="分析缺口", exact=True)
            generate = panel.get_by_role("button", name="AI 生成图谱", exact=True)
            expect(analyze).to_be_disabled()
            expect(generate).to_be_disabled()
            scope_search = panel.get_by_role("searchbox", name="搜索图谱资料缺口")
            scope_search.fill("没有这个模块")
            expect(panel.get_by_text("没有匹配的模块或缺口。", exact=True)).to_be_visible()
            scope_search.clear()
            module = panel.get_by_role("checkbox", name=f"选择模块：{labels['example']}", exact=True)
            finance = panel.get_by_role("checkbox", name=f"选择模块：{labels['finance']}", exact=True)
            module.check()
            expect(panel.get_by_text("已选 1 个模块", exact=True)).to_be_visible()
            pick = panel.get_by_role("button", name="筛选图谱模块", exact=True)
            pick.click()
            panel.get_by_role("textbox", name="搜索模块或功能").fill(labels["finance"])
            panel.get_by_role("treeitem", name=labels["finance"], exact=True).click()
            expect(module).to_have_count(0)
            expect(finance).not_to_be_checked()
            expect(panel.get_by_text("已选 1 个模块 · 1 个在筛选范围外", exact=True)).to_be_visible()
            expect(panel.get_by_role("button", name="清空选择", exact=True)).to_be_visible()
            batch = panel.get_by_text("批量操作", exact=True)
            panel.get_by_role("checkbox", name="全选当前结果", exact=True).check()
            expect(panel.get_by_text("已选 2 个模块 · 全工作区 · 1 个在筛选范围外", exact=True)).to_be_visible()
            clear = panel.get_by_role("button", name="清空本次选择")
            expect(clear).not_to_be_visible()
            batch.click()
            clear.click()
            expect(analyze).to_be_disabled()
            pick.click()
            panel.get_by_role("button", name="全部模块", exact=True).click()
            module.check()
            with page.expect_response(lambda response: response.url.endswith("/graphs/automatic")
                                      and response.request.method == "POST") as queued:
                generate.click()
                page.get_by_role("dialog", name="AI 图谱生成").get_by_role("button", name="生成预览", exact=True).click()
            assert queued.value.request.post_data_json["graph_keys"] == ["example"]
            assert queued.value.request.post_data_json["preview"] is True
            assert not queued.value.request.post_data_json.get("analyze_only")
            run_id = queued.value.json()["data"]["id"]
            polls = []
            page.on("request", lambda request: polls.append(request.url) if request.method == "GET" and request.url.endswith(run_id) else None)
            page.wait_for_event("response", predicate=lambda response: response.url.endswith(run_id))
            page.evaluate("""() => {
                Object.defineProperty(document, 'hidden', { configurable: true, value: true });
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            before_hidden = len(polls)
            page.wait_for_timeout(3200)
            assert len(polls) == before_hidden
            with page.expect_request(lambda request: request.url.endswith(run_id)):
                page.evaluate("""() => {
                    delete document.hidden;
                    document.dispatchEvent(new Event('visibilitychange'));
                }""")
            with ThreadPoolExecutor(max_workers=1) as executor:
                completion = executor.submit(service.process_job, run_id)
                try:
                    try:
                        assert first_batch.wait(timeout=12)
                        bar = panel.get_by_role("progressbar", name="资料章节处理进度")
                        expect(bar).to_have_attribute("value", "200", timeout=12000)
                        assert bar.evaluate("node => node.value < node.max")
                        expect(panel.get_by_text(re.compile(r"已运行 \d+.*预计剩余"))).to_be_visible()
                    finally:
                        resume.set()
                    assert writing.wait(timeout=12)
                    write_bar = panel.get_by_role("progressbar", name="图谱预览生成进度")
                    expect(write_bar).to_have_attribute("value", "0", timeout=12000)
                    expect(write_bar).to_have_attribute("max", "1")
                finally:
                    resume_write.set()
                completion.result(timeout=30)
            preview = page.get_by_role("dialog", name="图谱预览", exact=True)
            expect(preview.get_by_label("生成后的图谱")).to_be_visible(timeout=15000)
            expect(preview.locator(".business-graph-canvas-pane")).to_be_visible()
            views = preview.get_by_role("group", name="图谱预览视图")
            views.get_by_role("button", name="数据变化", exact=True).click()
            changes = preview.get_by_role("region", name="数据变化表")
            expect(changes).to_contain_text("变化后 · 已批准")
            changes.get_by_role("row").filter(has_text="已批准").get_by_role(
                "button", name="退款记录", exact=True,
            ).click()
            expect(preview.get_by_role("region", name="预览选中项")).to_contain_text("审批退款通过后")
            views.get_by_role("button", name="影响范围", exact=True).click()
            expect(preview.get_by_role("checkbox", name="显示全部影响连线")).to_be_visible()
            views.get_by_role("button", name="业务流程", exact=True).click()
            preview.get_by_role("button", name="查看变更摘要", exact=True).click()
            expect(preview.get_by_role("region", name="本次图谱变更")).to_be_focused()
            if captures:
                page.screenshot(path=Path(captures) / "graph-gap-preview.png")
            page.set_viewport_size({"width": 390, "height": 844})
            assert preview.evaluate("el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth")
            page.set_viewport_size({"width": 1440, "height": 900})
            save = preview.get_by_role("button", name="保存选中图谱", exact=True)
            expect(save).to_be_disabled()
            preview.get_by_role("button", name="关闭图谱预览", exact=True).click()
            expect(preview).to_have_count(0)
            page.reload()
            expect(panel.get_by_text("图谱预览已生成", exact=True)).to_be_visible()
            expect(preview).to_have_count(0)
            panel.get_by_role("button", name="查看图谱预览", exact=True).click()
            expect(preview).to_be_visible()
            preview.get_by_role("button", name="关闭", exact=True).click()
            expect(preview).to_have_count(0)
            page.reload()
            expect(panel.get_by_text("图谱预览已生成", exact=True)).to_be_visible()
            expect(preview).to_have_count(0)
            panel.get_by_role("button", name="查看图谱预览", exact=True).click()
            preview.get_by_role("checkbox", name=f"选择保存{labels['example']}", exact=True).check()
            save.click()
            expect(preview.get_by_text("已保存 1 张 · 已选 0 张图谱", exact=True)).to_be_visible(timeout=15000)
            preview.get_by_role("button", name="关闭图谱预览", exact=True).click()
            expect(panel.get_by_text("图谱已更新", exact=True)).to_be_visible()
            expect(panel.get_by_text("请先勾选模块", exact=True)).to_be_visible()
            expect(module).to_have_count(0)
            expect(generate).to_be_disabled()
            panel.get_by_role("combobox", name="筛选模块状态").select_option("all")
            expect(module).not_to_be_checked()
            receipt = panel.get_by_role("region", name="图谱更新结果")
            task_details = receipt.get_by_role("button", name="任务详情", exact=True)
            expect(receipt.get_by_role("progressbar")).to_have_count(0)
            expect(receipt.get_by_role("button", name="查看图谱预览", exact=True)).to_have_count(0)
            expect(receipt.get_by_role("button", name="查看更新后的图谱")).to_be_visible()
            receipt_height = receipt.bounding_box()["height"]
            task_details.click()
            details = page.get_by_role("dialog", name="图谱任务详情")
            expect(details.get_by_text("已处理", exact=False)).to_be_visible()
            expect(details.get_by_role("progressbar")).to_have_count(0)
            expect(details.get_by_text("预计剩余", exact=False)).to_have_count(0)
            assert receipt.bounding_box()["height"] == receipt_height
            details.get_by_role("button", name="关闭任务详情", exact=True).click()
            expect(task_details).to_be_focused()
            if captures:
                page.screenshot(path=Path(captures) / "graph-gap-desktop.png")
            page.set_viewport_size({"width": 390, "height": 844})
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            count = len(polls)
            page.wait_for_timeout(3200)
            assert count > 0 and len(polls) == count
            if captures:
                page.screenshot(path=Path(captures) / "graph-gap-mobile.png")
            page.get_by_role("button", name=re.compile(r"^项目任务(?:，|$)")).click()
            tasks = page.get_by_role("dialog", name="项目任务", exact=True)
            tasks.get_by_role("button", name="已完成", exact=True).click()
            tasks.get_by_role("button", name="查看批量结果", exact=True).click()
            expect(page).to_have_url(re.compile(f"graph_update={run_id}"))
            expect(panel.get_by_text("图谱已更新", exact=True)).to_be_visible()
            assert "view=links" in page.url
            panel.get_by_role("button", name="查看更新后的图谱").click()
            graph_preview = page.get_by_role("dialog", name=re.compile("图谱预览"))
            expect(graph_preview.locator(".business-graph-canvas-pane")).to_be_visible()
            assert "view=links" in page.url and "graph_revision=" not in page.url
            graph_preview.get_by_role("button", name="打开完整图谱").click()
            expect(page).to_have_url(re.compile(r"graph_revision=[0-9a-f-]{36}"))
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="查看全部数据变化", exact=True).click()
            changes = page.get_by_role("region", name="数据变化表")
            effect = changes.get_by_role("row").filter(has_text="已批准")
            with page.expect_response(lambda response: "/api/v5/" in response.url and "/excerpt?" in response.url) as source:
                effect.get_by_role("button", name="审批退款", exact=True).click()
            assert source.value.ok
            source_detail = source.value.json()["data"]
            document = page.get_by_role("dialog", name="关联文档预览", exact=True)
            expect(document.get_by_text(write, exact=False)).to_be_visible()
            assert source_detail["section_revision_id"] and write in source_detail["markdown"]
            expect(document.get_by_text("请使用支持 5.0 状态根的读取入口")).to_have_count(0)
            document.press("Escape")
            expect(document).to_have_count(0)
            page.locator(".graph-view-options summary").click()
            page.get_by_role("button", name="返回业务流程", exact=True).click()
            expect(page.get_by_label("业务知识")).not_to_be_visible()
            page.get_by_role("button", name="详情", exact=True).click()
            knowledge = page.get_by_label("业务知识")
            expect(knowledge.get_by_text("审批退款时必须核对原实收单。", exact=True)).to_be_visible()
            expect(knowledge.get_by_role("table")).to_have_count(0)
            knowledge.locator("details > summary").first.click()
            for summary in knowledge.locator(".reading-archive summary").all():
                summary.click()
            expect(knowledge.get_by_role("table")).to_have_count(1)
            expect(knowledge.get_by_role("columnheader", name="核对要求", exact=True)).to_be_visible()
            expect(knowledge.get_by_role("cell", name="跨日", exact=True)).to_be_visible()
            expect(knowledge.get_by_role("cell", name="跨班", exact=True)).to_be_visible()
            assert '<a id=' not in knowledge.inner_text() and '|' not in knowledge.inner_text()
            assert knowledge.locator("#field-original").count() == 0
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            expect(page.get_by_role("button", name="分析资料变化", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="AI 生成图谱", exact=True)).to_have_count(0)
            if captures:
                page.get_by_label("业务知识").scroll_into_view_if_needed()
                page.screenshot(path=Path(captures) / "graph-node-mobile.png")
            page.keyboard.press("Escape")
            page.get_by_role("button", name="返回业务完整性", exact=True).click()
            expect(page).to_have_url(re.compile(f"graph_update={run_id}"))
            expect(panel.get_by_role("region", name="图谱更新结果").get_by_role("status")).to_have_text("图谱已更新")
            page.goto(url + f"/#project={pid}&analysis={aid}&view=business-graphs&graph_update={run_id}")
            expect(page).to_have_url(re.compile(r"reference_tab=graph-gaps"))
            expect(panel.get_by_role("button", name="查看更新后的图谱")).to_be_visible()
        finally:
            browser.close()


@pytest.mark.parametrize("auto", ["handoff"], indirect=True)
def test_selecting_two_modules_opens_one_batch_preview_without_analyzing_first(auto, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    pilot, pid, aid, _, _, versions, _ = auto
    service, web, owner = pilot["service"], pilot["web"], pilot["owner"]
    for filename, section, rule in (
        ("example.md", "审批退款", "审批退款时必须核对原实收单。"),
        ("finance.md", "财务对账", "财务对账查看财务凭据 secret_step 时必须核对结算账户。"),
    ):
        service.cancel_job(owner, import_document(auto, f"# {section}\n\n{rule}\n", filename), pid=pid)
    baseline = versions.context(owner, pid)["commit_id"]
    overview = data(web.get(pilot["prefix"] + "/gaps/overview", params={"analysis_set_id": aid}))
    labels = {module["graph_key"]: module["module_label"] for module in overview["modules"]}

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            panel = page.get_by_role("region", name="资料缺口", exact=True)
            generate = panel.get_by_role("button", name="AI 生成图谱", exact=True)
            panel.get_by_role("combobox", name="筛选模块状态").select_option("all")
            expect(generate).to_be_disabled()
            panel.get_by_role("checkbox", name="全选当前结果", exact=True).check()
            expect(generate).to_be_enabled()
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            with page.expect_response(lambda response: response.url.endswith("/graphs/automatic")
                                      and response.request.method == "POST") as generated:
                generate.click()
            assert generated.value.request.post_data_json["preview"] is True
            assert not generated.value.request.post_data_json.get("analyze_only")
            service.process_job(generated.value.json()["data"]["id"])

            preview = page.get_by_role("dialog", name="图谱预览", exact=True)
            example = preview.get_by_role("checkbox", name=f"选择保存{labels['example']}", exact=True)
            finance = preview.get_by_role("checkbox", name=f"选择保存{labels['finance']}", exact=True)
            expect(example).to_be_visible(timeout=15000)
            expect(finance).to_be_visible()
            save = preview.get_by_role("button", name="保存选中图谱", exact=True)
            expect(example).not_to_be_checked()
            expect(finance).not_to_be_checked()
            expect(save).to_be_disabled()
            assert versions.context(owner, pid)["commit_id"] == baseline
            detail = preview.get_by_role("article", name="生成后的图谱")
            expect(detail.get_by_role("heading", name="本次变更")).to_be_visible(timeout=15000)
            position = preview.bounding_box()
            original = preview.get_by_role("button", pressed=True, name=re.compile("查看预览"))
            original_label = original.get_attribute("aria-label")
            other = preview.get_by_role("button", pressed=False, name=re.compile("查看预览"))
            other_label = other.get_attribute("aria-label")
            pending = []
            preview_pattern = "**/graphs/automatic/*/previews/*"
            page.route(preview_pattern, lambda route: pending.append(route))
            other.click()
            expect(detail.get_by_role("status")).to_contain_text(other_label.split("：")[1])
            assert preview.bounding_box() == position
            assert len(pending) == 1
            pending.pop().continue_()
            expect(detail.get_by_role("heading", name="本次变更")).to_be_visible(timeout=15000)
            preview.get_by_role("button", name=original_label, exact=True).click()
            expect(detail.get_by_role("heading", name="本次变更")).to_be_visible(timeout=1500)
            assert not pending and preview.bounding_box() == position
            page.unroute(preview_pattern)

            overview_pattern = "**/business-graphs/gaps/overview?*"
            page.route(overview_pattern, lambda route: pending.append(route))
            dialog_element = preview.element_handle()
            example.check()
            save.click()
            expect(preview.get_by_text("已保存 1 张 · 已选 0 张图谱", exact=True)).to_be_visible(timeout=15000)
            # Saving updates the receipt while the refreshed gap list is still in flight.
            assert dialog_element.evaluate("(el) => el.isConnected && el.open")
            assert preview.bounding_box() == position
            expect(detail.get_by_role("heading", name="本次变更")).to_be_visible()
            for route in pending:
                route.continue_()
            page.unroute(overview_pattern)
            expect(example).to_be_disabled()
            expect(finance).to_be_enabled()
            preview.get_by_role("button", name="关闭图谱预览", exact=True).click()
            expect(panel.get_by_text("已选 1 个模块", exact=True)).to_be_visible()
            expect(panel.get_by_role("checkbox", name=f"选择模块：{labels['example']}", exact=True)).not_to_be_checked()
            expect(panel.get_by_role("checkbox", name=f"选择模块：{labels['finance']}", exact=True)).to_be_checked()
            assert versions.context(owner, pid)["commit_id"] != baseline


def test_late_focus_refresh_cannot_replace_a_new_run_and_history_opens_its_own_revision(auto, tmp_path, monkeypatch):
    from playwright.sync_api import Error, expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    pilot, pid, aid, base, _, _, _ = auto
    web, service = pilot["web"], pilot["service"]
    first = "审批退款时必须核对原始业务凭据。"
    second = "审批退款时必须核对次日归档清单。"
    old_id = import_document(auto, "# 审批退款\n\n" + first + "\n", "first.md")
    service.process_job(old_id)
    old = data(web.get(base + "/automatic/" + old_id))
    location = f"project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps"

    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page()
            overview_reads = []

            def count_overview(request):
                if "/business-graphs/gaps/overview?" in request.url:
                    overview_reads.append(request.url)

            page.on("request", count_overview)
            page.goto(url + "/#" + location)
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            status = page.get_by_role("region", name="图谱更新结果")
            # Completed runs are lazy on the management landing page.
            receipt = page.get_by_role("button", name="查看最近一次图谱更新回执", exact=True)
            expect(receipt).to_be_visible()
            expect(status).to_have_count(0)
            receipt.click()
            expect(status.get_by_text("图谱已更新", exact=True)).to_be_visible()
            page.wait_for_load_state("networkidle")
            assert len(overview_reads) == 1
            assert "summary=true" in overview_reads[0] and "construction=true" in overview_reads[0]
            held = []

            def delay_latest(route):
                held.append((route, route.fetch()))

            pattern = "**/graphs/automatic?analysis_set_id=*"
            page.route(pattern, delay_latest)
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            for _ in range(30):
                if held:
                    break
                page.wait_for_timeout(100)
            assert held
            pending = import_document(auto, "# 审批退款\n\n" + second + "\n", "later.md")
            service.cancel_job(pilot["owner"], pending, pid=pid)
            panel = page.get_by_role("region", name="资料缺口", exact=True)
            panel.get_by_role("combobox", name="筛选模块状态").select_option("all")
            panel.get_by_role("checkbox", name=re.compile(r"^选择模块：")).check()
            generate = panel.get_by_role("button", name="AI 生成图谱", exact=True)
            with page.expect_response(lambda response: response.url.endswith("/graphs/automatic")
                                      and response.request.method == "POST") as posted:
                generate.click()
                page.get_by_role("dialog", name="AI 图谱生成").get_by_role("button", name="生成预览", exact=True).click()
            assert posted.value.request.post_data_json["graph_keys"] == ["example"]
            new_id = posted.value.json()["data"]["id"]
            expect(status.get_by_text("等待分析", exact=True)).to_be_visible()
            for route, response in held:
                try:
                    route.fulfill(response=response)
                except Error:
                    # The browser can discard a fetch that the submit already aborted.
                    pass
            page.unroute(pattern, delay_latest)
            expect(generate).to_be_disabled()
            service.process_job(new_id)
            preview = page.get_by_role("dialog", name="图谱预览", exact=True)
            preview.get_by_role("checkbox", name="全选可保存图谱", exact=True).check()
            preview.get_by_role("button", name="保存选中图谱", exact=True).click()
            expect(preview.get_by_text("已保存 1 张 · 已选 0 张图谱", exact=True)).to_be_visible()
            preview.get_by_role("button", name="关闭图谱预览", exact=True).click()
            expect(status.get_by_text("图谱已更新", exact=True)).to_be_visible()
            assert any(item["text"] == second for row in scene(auto)["steps"] for item in row.get("knowledge", []))

            page.goto(url + "/#" + location + f"&graph_update={old_id}")
            status.get_by_role("button", name="查看更新后的图谱").click()
            page.get_by_role("dialog", name=re.compile("图谱预览")).get_by_role("button", name="打开完整图谱").click()
            expect(page).to_have_url(re.compile("graph_revision=" + old["updates"][0]["revision_id"]))
            page.get_by_role("button", name="详情", exact=True).click()
            knowledge = page.get_by_label("业务知识")
            expect(knowledge.get_by_text(first, exact=True)).to_be_visible()
            expect(knowledge.get_by_text(second, exact=True)).to_have_count(0)


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_daily_supplement_upload_starts_analysis_and_closes_the_gap(auto, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    pilot, pid, aid, _, _, _, _ = auto
    service, web = pilot["service"], pilot["web"]
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            panel = page.get_by_role("region", name="资料缺口", exact=True)
            results = panel.get_by_role("region", name="模块缺口清单")
            label = pilot["raw"]["menu"]["label"]
            expand = results.get_by_role("button", name=label, exact=True)
            choose = results.get_by_role("checkbox", name=f"选择模块：{label}", exact=True)
            question = results.get_by_text("审批退款超时后如何回查原单？", exact=True)
            expect(expand).to_have_attribute("aria-expanded", "false")
            expect(question).to_have_count(0)
            choose.check()
            expect(expand).to_have_attribute("aria-expanded", "false")
            expand.focus()
            expand.press("Enter")
            expect(question).to_be_visible()
            expect(results.get_by_text("依据章节", exact=False)).to_be_visible()
            expect(choose).to_be_checked()
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            expand.click()
            expect(question).to_have_count(0)
            with page.expect_response(lambda response: response.url.endswith("/graphs/automatic")
                                      and response.request.method == "POST") as analysis:
                panel.get_by_role("button", name="分析缺口", exact=True).click()
            service.process_job(analysis.value.json()["data"]["id"])
            missing = panel.get_by_role("region", name="补齐资料清单")
            expect(missing.get_by_text("还缺资料", exact=False).first).to_be_visible(timeout=15000)
            selected_gap = missing.get_by_role("checkbox", name="审批退款超时后如何回查原单？")
            copy = missing.get_by_role("button", name="复制选中补齐提示词")
            expect(selected_gap).to_be_checked()
            selected_gap.uncheck()
            expect(copy).to_be_disabled()
            selected_gap.check()
            expect(copy).to_be_enabled()
            page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async (text) => { window.copiedPrompt = text; }}})")
            copy.click()
            expect(missing.get_by_text("已复制 1 项补齐提示词", exact=True)).to_be_visible()
            prompt = page.evaluate("window.copiedPrompt")
            checklist = json.loads(prompt.split("```json\n")[1].split("\n```", 1)[0])
            assert checklist["project_id"] == pid
            assert [row["graph_key"] for row in checklist["modules"]] == ["example"]
            assert len(checklist["modules"][0]["gaps"]) == 1
            expect(missing.get_by_role("button", name="AI 生成图谱")).to_have_count(0)
            selected_gap.uncheck()
            missing.get_by_role("button", name="收起清单", exact=True).click()
            expect(missing).to_be_hidden()
            reopen = panel.get_by_role("button", name="查看补齐清单", exact=True)
            expect(reopen).to_be_focused()
            reopen.click()
            expect(selected_gap).not_to_be_checked()
            missing.get_by_role("button", name="收起清单", exact=True).click()
            page.reload()
            expect(reopen).to_be_visible()
            expect(missing).to_be_hidden()
            reopen.click()
            expect(selected_gap).to_be_visible()
            choose.uncheck()
            panel.get_by_role("button", name="导入补充资料", exact=True).click()
            dialog = page.get_by_role("dialog", name="导入补充资料")
            expect(dialog.get_by_label("目标保存版本")).to_have_count(0)
            dialog.get_by_label("选择 Markdown 补充资料").set_input_files({
                "name": "refund-channel.md", "mimeType": "text/markdown",
                "buffer": "# 渠道回查\n\n审批退款超时时进入渠道回查原单。\n".encode(),
            })
            dialog.get_by_role("button", name="解析并预览", exact=True).click()
            with page.expect_response(lambda response: response.url.endswith("/graphs/automatic")
                                      and response.request.method == "POST") as queued:
                dialog.get_by_role("button", name="导入并分析", exact=True).click()
            assert queued.value.status == 202
            run = queued.value.json()["data"]
            assert run["state"] == "queued" and run["analyze_only"]
            with service.Session() as s:
                assert not s.scalar(select(Job.id).where(Job.project_id == pid, Job.kind == "graph_evolution_scan",
                    Job.input_json["auto_graph"]["source"].as_string() == "documents"))
            service.process_job(run["id"])
            result = panel.get_by_role("region", name="图谱更新结果")
            expect(result.get_by_text("缺口分析已完成", exact=True)).to_be_visible(timeout=15000)
            findings = panel.get_by_role("region", name="补齐资料清单")
            expect(results.get_by_text("1 处资料缺口", exact=True)).to_be_visible()
            expect(findings.get_by_text("本次没有发现需要外部补齐的资料。", exact=True)).to_be_visible()
            lookups = []
            page.on("request", lambda request: lookups.append((request.method, request.url)))
            with page.expect_response(lambda response: "/graphs/automatic/findings?" in response.url) as loaded:
                panel.get_by_role("button", name="1 处资料缺口", exact=True).click()
            assert loaded.value.ok
            gap_preview = page.get_by_role("dialog", name=f"{label} · 资料缺口预览", exact=True)
            expect(gap_preview.get_by_role("checkbox", name="审批退款超时后如何回查原单？")).to_be_checked()
            gap_preview.get_by_text("查看上次分析依据", exact=True).click()
            expect(gap_preview.get_by_text("审批退款超时时进入渠道回查原单。", exact=True)).to_be_visible()
            page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async (text) => { window.copiedPrompt = text; }}})")
            gap_preview.get_by_role("button", name="复制选中补齐提示词").click()
            expect(gap_preview.get_by_text("已复制 1 项补齐提示词", exact=True)).to_be_visible()
            copied = json.loads(page.evaluate("window.copiedPrompt").split("```json\n")[1].split("\n```", 1)[0])
            assert len(copied["modules"]) == 1 and len(copied["modules"][0]["gaps"]) == 1
            assert copied["modules"][0]["findings"][0]["evidence"]["quote"] == "审批退款超时时进入渠道回查原单。"
            assert all(method == "GET" for method, route in lookups if "/graphs/automatic" in route)
            gap_preview.get_by_role("button", name="关闭", exact=True).click()
            choose.check()
            with page.expect_response(lambda response: response.url.endswith("/graphs/automatic")
                                      and response.request.method == "POST") as generated:
                panel.get_by_role("button", name="AI 生成图谱").click()
                page.get_by_role("dialog", name="AI 图谱生成").get_by_role("button", name="生成预览", exact=True).click()
            assert generated.value.request.post_data_json["preview"] is True
            service.process_job(generated.value.json()["data"]["id"])
            preview = page.get_by_role("dialog", name="图谱预览", exact=True)
            expect(preview.get_by_role("button", name="保存选中图谱")).to_be_disabled()
            preview.get_by_role("checkbox", name=f"选择保存{label}", exact=True).check()
            preview.get_by_role("button", name="保存选中图谱").click()
            expect(preview.get_by_text("已保存 1 张 · 已选 0 张图谱", exact=True)).to_be_visible()
            preview.get_by_role("button", name="关闭图谱预览", exact=True).click()
            expect(result.get_by_text("图谱已更新", exact=True)).to_be_visible(timeout=15000)
            expect(result.get_by_text("解决 1 处资料缺口", exact=False)).to_be_visible()
            result.get_by_role("button", name="查看更新后的图谱").click()
            page.get_by_role("dialog", name=re.compile("图谱预览")).get_by_role("button", name="打开完整图谱").click()
            assert any(row["outcome"] == "渠道回查原单" for row in scene(auto)["transitions"])
            with service.db() as s:
                s.add_all(Job(project_id=pid, created_by=pilot["owner"].id, kind="graph_evolution_scan",
                              state="succeeded", stage="COMPLETE", created_at="2000-01-01T00:00:00Z",
                              input_json={"analysis_set_id": aid, "auto_graph": {"source": "documents", "graph_keys": []}})
                          for _ in range(26))
            lookups.clear()
            page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps&graph_tab=records")
            history = page.get_by_role("region", name="构建记录", exact=True)
            expect(history.get_by_text("缺口分析", exact=True).first).to_be_visible()
            table = history.get_by_role("table", name="构建记录列表")
            batch = table.get_by_role("row").filter(has_text="批量图谱预览")
            expect(batch.get_by_text("已完成", exact=True)).to_have_count(1)
            expect(table.locator("tbody tr")).to_have_count(25)
            assert all("gaps/overview" not in route for _, route in lookups)
            status_filter = history.get_by_role("combobox", name="任务状态")
            refresh = history.get_by_role("button", name="刷新", exact=True)
            a, b = status_filter.bounding_box(), refresh.bounding_box()
            assert abs(a["y"] + a["height"] / 2 - b["y"] - b["height"] / 2) <= 1
            history.get_by_role("button", name="下一页", exact=True).click()
            expect(history.get_by_text("第 2 页", exact=False)).to_be_visible()
            expect(table.get_by_text("图谱更新", exact=True).first).to_be_visible()
            expect(batch).to_have_count(0)
            history.get_by_role("button", name="上一页", exact=True).click()
            status_filter.select_option("failed")
            expect(history.get_by_text("当前范围没有任务记录。", exact=True)).to_be_visible()
            status_filter.select_option("")
            expect(batch.get_by_text("1 张预览", exact=True)).to_be_visible()
            expect(batch.get_by_text("已保存 1 张", exact=True)).to_be_visible()
            batch.get_by_role("button", name="查看批量结果", exact=True).click()
            panel.get_by_role("button", name="任务详情", exact=True).click()
            expect(page.get_by_role("dialog", name="图谱任务详情").get_by_role(
                "button", name="查看图谱预览", exact=True,
            )).to_be_visible()
        finally:
            browser.close()


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_gap_without_changes_previews_frozen_evidence_and_never_writes(auto):
    pilot, pid, aid, base, csrf, *_ = auto
    web, service = pilot["web"], pilot["service"]
    before = scene(auto)
    started = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "preview": True,
    }, headers={"Idempotency-Key": "base-preview", "X-CSRF-Token": csrf}))
    service.process_job(started["id"])
    path = base + "/automatic/" + started["id"]
    status = data(web.get(path))
    assert status["state"] == "preview_ready" and not status["updates"], status
    [preview] = status["previews"]
    assert preview["change_count"] == 0 and not preview["can_save"]
    endpoint = path + "/previews/" + preview["id"]
    full = data(web.get(endpoint))
    assert not full["groups"] and not full["resolved_gaps"]
    assert any(scene["steps"] and scene["gaps"] for scene in full["scenes"])
    assert web.post(path + "/previews/save", json={"preview_ids": [preview["id"]]},
                    headers={"Idempotency-Key": "zero-save", "X-CSRF-Token": csrf}).status_code == 422
    assert scene(auto) == before
    service.process_job(import_document(auto, "# 退款\n\n审批退款超时时进入渠道回查原单。"))
    assert scene(auto) != before
    assert data(web.get(endpoint, params={"summary": True}))["scenes"] == full["scenes"]


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_history_allows_current_preview_with_gap_and_keeps_filter(auto, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    pilot, pid, aid, base, csrf, *_ = auto
    service, web = pilot["service"], pilot["web"]
    run = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "analyze_only": True,
    }, headers={"Idempotency-Key": "open-history", "X-CSRF-Token": csrf}))
    service.process_job(run["id"])
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps&graph_update={run['id']}")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            banner = page.get_by_role("region", name="正在查看任务记录")
            expect(banner).to_be_visible()
            panel = page.get_by_role("region", name="资料缺口", exact=True)
            search = panel.get_by_role("searchbox", name="搜索图谱资料缺口")
            search.fill("审批退款")
            select = panel.get_by_role("checkbox", name=re.compile("^选择模块："))
            select.check()
            generate = panel.get_by_role("button", name="AI 生成图谱", exact=True)
            expect(generate).to_be_enabled()
            with page.expect_response(lambda r: r.url.endswith("/graphs/automatic") and r.request.method == "POST") as queued:
                generate.click()
                page.get_by_role("dialog", name="AI 图谱生成").get_by_role("button", name="生成预览", exact=True).click()
            expect(banner).to_have_count(0)
            expect(search).to_have_value("审批退款")
            expect(select).to_be_checked()
            assert queued.value.request.post_data_json["graph_keys"] == ["example"]
            service.process_job(queued.value.json()["data"]["id"])
            dialog = page.get_by_role("dialog", name="图谱预览", exact=True)
            expect(dialog.locator(".business-graph-canvas-pane")).to_be_visible(timeout=15000)
            expect(dialog.get_by_text("保留 1 处资料缺口，待核实")).to_be_visible()
            expect(dialog.get_by_role("button", name="保存选中图谱")).to_be_disabled()
            dialog.get_by_role("button", name="关闭图谱预览").click()
            expect(select).to_be_checked()
            expect(panel.get_by_role("button", name="查看图谱预览")).to_be_visible()


@pytest.mark.parametrize("auto", ["handoff"], indirect=True)
def test_mixed_batch_saves_verified_delta_alongside_read_only_flow(auto):
    pilot, pid, aid, base, csrf, *_ = auto
    service, web = pilot["service"], pilot["web"]
    service.cancel_job(pilot["owner"], import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。"), pid=pid)
    started = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example", "finance"], "preview": True,
    }, headers={"Idempotency-Key": "mixed-preview", "X-CSRF-Token": csrf}))
    service.process_job(started["id"])
    path = base + "/automatic/" + started["id"]
    items = {row["graph_key"]: row for row in data(web.get(path))["previews"]}
    assert not items["finance"]["can_save"] and items["finance"]["change_count"] == 0
    assert items["example"]["can_save"] and items["example"]["change_count"] > 0
    result = data(web.post(path + "/previews/save", json={"preview_ids": [items["example"]["id"]]},
                          headers={"Idempotency-Key": "save-mixed", "X-CSRF-Token": csrf}))
    assert result["state"] == "applied" and [row["graph_key"] for row in result["updates"]] == ["example"]
    assert data(web.get(path + "/previews/" + items["finance"]["id"]))["scenes"]


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_partial_delta_remains_saveable_with_unrelated_open_gap(auto):
    pilot, pid, aid, base, csrf, *_ = auto
    service, web = pilot["service"], pilot["web"]
    service.cancel_job(pilot["owner"], import_document(auto, "# 审批退款\n\n审批退款时必须核对原实收单。"), pid=pid)
    started = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "preview": True,
    }, headers={"Idempotency-Key": "partial-preview", "X-CSRF-Token": csrf}))
    service.process_job(started["id"])
    path = base + "/automatic/" + started["id"]
    [item] = data(web.get(path))["previews"]
    detail = data(web.get(path + "/previews/" + item["id"]))
    assert item["can_save"] and detail["groups"] and not detail["resolved_gaps"]
    assert any(scene["gaps"] for scene in detail["scenes"])
    result = data(web.post(path + "/previews/save", json={"preview_ids": [item["id"]]},
                          headers={"Idempotency-Key": "save-partial", "X-CSRF-Token": csrf}))
    assert result["state"] == "applied" and not result["updates"][0]["resolved_gaps"]


def scenario_handbook(menu):
    return f"""# {menu} 业务手册

## 场景：资产归还
1. 选择原始资产
2. 保存归还流水
3. 若校验失败，返回核对原单

## 场景：资产结转
~~~mermaid
sequenceDiagram
    A->>B: 选择目标账户
    B->>C: 提交结转
    alt 请求超时
        C-->>B: 核对原交易
    else 调用成功
        C-->>B: 扣减原余额并保存结转流水
    end
~~~

## 场景：资产作废
尚待提供资料。
"""


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_discover_scenarios_before_step_matching_and_save_once(auto):
    pilot, pid, aid, base, csrf, *_ = auto
    service, web = pilot["service"], pilot["web"]
    menu = pilot["raw"]["menu"]["label"]
    service.cancel_job(pilot["owner"], import_document(auto, scenario_handbook(menu)), pid=pid)
    original = scene(auto)

    def inspect(flag, key):
        job = accepted(web.post(base + "/automatic", json={
            "analysis_set_id": aid, "graph_keys": ["example"], flag: True,
        }, headers={"Idempotency-Key": key, "X-CSRF-Token": csrf}))
        service.process_job(job["id"])
        path = base + "/automatic/" + job["id"]
        status = data(web.get(path))
        assert status["state"] in ("analysis_ready", "preview_ready"), status
        return path, status

    path, _ = inspect("analyze_only", "scenario-analysis")
    coverage = data(web.get(path + "/coverage"))["example"]
    assert {r["label"] for r in coverage if r["ready"]} == {"资产归还", "资产结转"}
    assert any(not r["ready"] and r["reason"] for r in coverage if r["label"] == "资产作废")
    path, status = inspect("preview", "scenario-preview")
    [preview] = status["previews"]
    assert preview["can_save"]
    endpoint = path + "/previews/" + preview["id"]
    detail = data(web.get(endpoint, params={"summary": True}))
    assert scene(auto) == original
    assert not detail["resolved_gaps"] and detail["coverage"] == coverage
    added = {row["change"]["scenario_key"] for row in detail["groups"] if row["change"]["kind"] == "scenario"}
    assert len(added) == 2 and None not in added
    entry = next(row for row in detail["scenes"] if row["label"] == "资产结转")
    assert len(entry["main_path"]) == 3 and len(entry["steps"]) == 4
    assert len(entry["effects"]) == 2
    assert any(edge["condition"] == "请求超时" and edge["to_step"] not in entry["main_path"]
               for edge in entry["transitions"])
    assert all(step["evidence_keys"] for step in entry["steps"])
    result = data(web.post(path + "/previews/save", json={"preview_ids": [preview["id"]]},
                           headers={"Idempotency-Key": "save-scenes", "X-CSRF-Token": csrf}))
    [update] = result["updates"]
    assert update["new_scenarios"] == 2 and update["scene_key"] in added and update["new_steps"] == 7
    assert data(web.get(pilot["prefix"] + "/example/scenarios/" + entry["key"],
                        params={"analysis_set_id": aid}))["main_path"] == entry["main_path"]
    path, status = inspect("preview", "repeat-scenes")
    [preview] = status["previews"]
    again = data(web.get(path + "/previews/" + preview["id"]))
    assert not any(item["change"]["kind"] == "scenario" for item in again["groups"])
    assert {row["label"] for row in again["coverage"] if row["state"] == "covered"} == {"资产归还", "资产结转"}


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_scenario_coverage_analysis_to_preview_browser(auto, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    pilot, pid, aid, *_ = auto
    web, service = pilot["web"], pilot["service"]
    source = "# 退款操作说明\n\n## 操作提示\n\n原适用范围。\n\n审批退款时必须核对原实收单。\n"
    original, package = import_document(auto, source, with_package=True)
    service.process_job(original)
    changed = import_document(auto, source.replace("原适用范围", "新适用范围"), package_id=package["package_id"])
    service.cancel_job(pilot["owner"], changed, pid=pid)
    service.cancel_job(pilot["owner"], import_document(auto, scenario_handbook(pilot["raw"]["menu"]["label"]),
                                                       "flow-guide.md"), pid=pid)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            panel = page.get_by_role("region", name="资料缺口", exact=True)
            panel.get_by_role("checkbox", name="全选当前结果", exact=True).check()
            panel.get_by_role("button", name="AI 生成图谱", exact=True).click()
            ai = page.get_by_role("dialog", name="AI 图谱生成")
            expect(ai.get_by_role("button", name="智能完善", exact=True)).to_have_attribute("aria-pressed", "true")
            ai.get_by_role("button", name="关闭图谱生成").click()

            def process(name):
                with page.expect_response(lambda res: res.url.endswith("/graphs/automatic")
                                          and res.request.method == "POST") as response:
                    panel.get_by_role("button", name=name, exact=True).click()
                assert response.value.request.post_data_json["graph_keys"] == ["example"]
                service.process_job(response.value.json()["data"]["id"])

            process("分析缺口")
            coverage = panel.get_by_role("region", name="业务覆盖分析")
            expect(coverage.get_by_text("可补齐 2 个场景")).to_be_visible(timeout=15000)
            coverage.locator("summary").click()
            expect(coverage.get_by_text("资产作废")).to_be_visible()
            assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
            process("补齐缺失场景")
            preview = page.get_by_role("dialog", name="图谱预览", exact=True)
            expect(preview.get_by_text("本次新增 2 个场景")).to_be_visible(timeout=15000)
            scenes = preview.get_by_role("group", name="预览业务场景")
            scenes.get_by_role("button", name=re.compile("资产结转")).click()
            expect(scenes.get_by_role("button", name=re.compile("资产结转"))).to_have_attribute("aria-pressed", "true")
            expect(preview.get_by_role("button", name="保存选中图谱")).to_be_disabled()
            pick = preview.get_by_role("checkbox", name="全选可保存图谱")
            expect(pick).to_be_disabled()
            check = preview.get_by_role("region", name="核对引用")
            check.locator("summary").first.click()
            expect(check).to_contain_text("新适用范围")
            expect(check).to_contain_text("原适用范围")
            check.get_by_role("checkbox").check()
            pick.check()
            expect(preview.get_by_role("button", name="保存选中图谱")).to_be_enabled()
            check.get_by_role("checkbox").uncheck()
            expect(preview.get_by_role("button", name="保存选中图谱")).to_be_disabled()
            assert preview.evaluate("el => el.scrollWidth <= el.clientWidth")


def test_scene_addition_checks_changed_citation_context_before_save(auto):
    pilot, pid, aid, base, csrf, *_ = auto
    service, web = pilot["service"], pilot["web"]
    menu = pilot["raw"]["menu"]["label"]
    original = f"# {menu} 手册\n\n## 核对原单\n\n旧范围。\n\n审批退款时必须核对原实收单。\n"
    first, package = import_document(auto, original, with_package=True)
    service.process_job(first)
    prior = scene(auto)
    assert any("核对原实收单" in row["claim"] for row in prior["evidence"])
    second = import_document(auto, original.replace("旧范围", "新范围") + "\n## 场景：原单冲销\n\n选择原单 → 核验金额 → 保存冲销记录\n",
                             package_id=package["package_id"])
    service.cancel_job(pilot["owner"], second, pid=pid)
    job = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "preview": True,
    }, headers={"Idempotency-Key": "scene-repair", "X-CSRF-Token": csrf}))
    service.process_job(job["id"])
    path = base + "/automatic/" + job["id"]
    status = data(web.get(path))
    assert status["state"] == "preview_ready", status
    [item] = status["previews"]
    assert item["review_citations"]
    result = data(web.get(path + "/previews/" + item["id"], params={"summary": True}))
    [citation] = result["citations"]
    assert "旧范围" in citation["before"] and "新范围" in citation["after"]
    assert citation["quote"] in citation["before"] and citation["quote"] in citation["after"]
    selection = {"preview_ids": [item["id"]]}
    assert web.post(path + "/previews/save", json=selection,
                    headers={"X-CSRF-Token": csrf, "Idempotency-Key": "skip-review"}).status_code == 409
    assert scene(auto) == prior
    saved = data(web.post(path + "/previews/save", json={**selection, "reviewed_preview_ids": [item["id"]]},
                          headers={"X-CSRF-Token": csrf, "Idempotency-Key": "reviewed-save"}))
    assert saved["updates"][0]["new_scenarios"] == 1


@pytest.mark.parametrize("auto", ["handoff"], indirect=True)
def test_new_scene_flowchart_branches_visible_handoff_only(auto):
    pilot, pid, aid, base, csrf, *_ = auto
    service, web = pilot["service"], pilot["web"]
    menu = pilot["raw"]["menu"]["label"]
    other = pilot["page"]["label"]
    body = f"""# {menu} 手册

## 场景：业务交接

~~~mermaid
flowchart TD
A[选择原单] --> B{{确认校验结果}}
B -->|是| C[交由{other}处理]
B -->|否| D[返回核对原单]
~~~

## 场景：仅说明

不能创建应收账单，不得提交审核。
~~~js
选择原单 → 提交审核 → 生成应收账单
~~~
"""
    service.cancel_job(pilot["owner"], import_document(auto, body), pid=pid)
    job = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid, "graph_keys": ["example"], "preview": True},
                            headers={"Idempotency-Key": "scenes-handoff", "X-CSRF-Token": csrf}))
    service.process_job(job["id"])
    path = base + "/automatic/" + job["id"]
    state = data(web.get(path))
    assert state["state"] == "preview_ready", state
    [item] = state["previews"]
    assert item["graph_key"] == "example"
    detail = data(web.get(path + "/previews/" + item["id"]))
    assert not any(row["label"] == "仅说明" for row in detail["scenes"])
    new = next(row for row in detail["scenes"] if row["label"] == "业务交接")
    assert len(new["steps"]) == 4 and len(new["main_path"]) == 3
    assert {edge["condition"] for edge in new["transitions"] if edge["kind"] == "conditional"} == {"是", "否"}
    assert [item["target_graph_key"] for item in new["impacts"]] == ["finance"]


def test_shared_sequence_evidence_does_not_match_unrelated_rules():
    from types import SimpleNamespace

    from vks_api.graph_evolution_discovery import terms

    target = SimpleNamespace(graph_key="inventory", graph_title="库存管理", scenario_key="scenario-return",
                             scenario_label="库存归还", step_key="step-confirm", step_label="确认归还数量")
    common = "确认归还数量，核对项目和状态，查询账户余额"
    rows = [(target, terms(common), terms("库存管理"), set())]
    statement = SimpleNamespace(quote="账单必须核对项目和状态，查询账户余额", subject="")
    assert graph_auto_evolution._rank(rows, statement, "账单收费") is None
    statement.quote = "确认归还数量时必须核对项目和状态"
    assert graph_auto_evolution._rank(rows, statement, "库存归还") == target


@pytest.mark.parametrize("duplicate", [False, True])
def test_manual_rule_preview_rechecks_obsolete_citations_without_needing_a_new_scene(auto, duplicate):
    pilot, pid, aid, base, csrf, *_ = auto
    service, web = pilot["service"], pilot["web"]
    quote = "审批退款时必须核对原实收单。"
    chapter = "# 办理说明\n\n## 审批退款\n\n"
    first, package = import_document(auto, chapter + quote, with_package=True)
    service.process_job(first)
    prior = scene(auto)
    assert any(ref["claim"] == quote for ref in prior["evidence"])
    new = "审批退款时必须核对退费账户。"
    content = chapter + (f"{quote}\n{quote}\n" if duplicate else "") + new
    pending = import_document(auto, content, package_id=package["package_id"])
    service.cancel_job(pilot["owner"], pending, pid=pid)
    job = accepted(web.post(base + "/automatic", json={"analysis_set_id": aid, "graph_keys": ["example"], "preview": True},
                            headers={"Idempotency-Key": "reconcile-rules", "X-CSRF-Token": csrf}))
    service.process_job(job["id"])
    path = base + "/automatic/" + job["id"]
    state = data(web.get(path))
    assert state["state"] == "preview_ready", state
    [item] = state["previews"]
    detail = data(web.get(path + "/previews/" + item["id"], params={"summary": True}))
    assert scene(auto) == prior
    selection = {"preview_ids": [item["id"]]}
    if duplicate:
        assert not item["can_save"] and item["blocked_reason"] and not detail["groups"]
        assert web.post(path + "/previews/save", json=selection,
                        headers={"X-CSRF-Token": csrf, "Idempotency-Key": "ambiguous"}).status_code == 422
        return
    assert item["can_save"] and item["review_citations"]
    [check] = detail["citations"]
    assert check["action"] == "withdraw" and check["quote"] == quote and "审批退款" in check["affected"]
    assert web.post(path + "/previews/save", json=selection,
                    headers={"X-CSRF-Token": csrf, "Idempotency-Key": "unreviewed"}).status_code == 409
    data(web.post(path + "/previews/save", json={**selection, "reviewed_preview_ids": [item["id"]]},
                  headers={"X-CSRF-Token": csrf, "Idempotency-Key": "reviewed"}))
    final = scene(auto)
    assert not any(ref["claim"] == quote for ref in final["evidence"])
    assert any(ref["claim"] == new for ref in final["evidence"])
    assert final["main_path"] == prior["main_path"]


def test_other_prototype_pages_migrate_only_in_the_same_unique_slot(auto):
    from types import SimpleNamespace

    from vks_api.business_graph_contracts import BusinessGraphInput
    from vks_api.graph_evolution import GraphEvolution
    from vks_api.graph_evolution_repairs import CitationAlignment

    graph = BusinessGraphInput.model_validate(auto[0]["raw"])
    old = graph.modules[0].prototype_refs[1]
    new = "a" * 64
    def page(ref, route):
        return SimpleNamespace(package={"package_key": str(old.package_key)},
                               page={"page_ref": ref, "route": route, "frame_path": ["detail"]})

    old_pages = [page(old.page_ref, "orders")]
    new_pages = [page(new, "orders"), page("b" * 64, "receipts")]
    previews = SimpleNamespace(_html_pages=lambda s, actor, pid, choices, **kw: iter(choices))
    evo = SimpleNamespace(graphs=SimpleNamespace(previews=previews))
    original = SimpleNamespace(choices=old_pages)
    target = SimpleNamespace(choices=new_pages, release=SimpleNamespace(id=auto[1], manifest_sha256="a" * 64),
                             menu=graph.menu)
    alignments = {row.key: CitationAlignment(row, row) for row in graph.evidence}
    result, _ = GraphEvolution._reanchor(evo, None, None, None, graph, original, target, alignments)
    assert result.modules[0].prototype_refs[1].page_ref == new and old.page_ref != new
    new_pages.append(page("c" * 64, "orders"))
    with pytest.raises(DomainError, match="多个匹配"):
        GraphEvolution._reanchor(evo, None, None, None, graph, original, target, alignments)


def test_shared_terms_do_not_route_foreign_rules_to_large_steps():
    from types import SimpleNamespace

    from vks_api.graph_evolution_discovery import terms

    target = SimpleNamespace(graph_key="cashier", graph_title="收费台", scenario_key="offline",
                             scenario_label="线下收款", step_key="verify", step_label="发起扫码，保留原订单")
    row = (target, terms(target.step_label + "查询支付订单和渠道状态"), terms("收费台"), ("收费台", terms(target.step_label)))
    assertion = SimpleNamespace(quote="合同变更时必须查询支付订单和渠道状态。", subject="")
    assert graph_auto_evolution._rank([row], assertion, "退款记录") is None
    assert graph_auto_evolution._rank([row], assertion, "收费台") is None
    assertion.quote = "扫码提交后必须查询原订单。"
    assert graph_auto_evolution._rank([row], assertion, "收费台") is target


@pytest.mark.parametrize("auto", ["outcome"], indirect=True)
def test_scoped_inspection_preserves_results_without_checklist_lookup(auto, monkeypatch):
    from vks_api import graph_inspection

    pilot, _, aid, _, csrf, _, _ = auto
    original = graph_inspection.gap_overview
    calls = []

    def observe(*args, **kwargs):
        calls.append(kwargs.get("include_checklist", True))
        return original(*args, **kwargs)

    monkeypatch.setattr(graph_inspection, "gap_overview", observe)
    for action in ("inspection", "improvement-plan"):
        def request(**scope):
            return data(pilot["web"].post(
                pilot["prefix"] + "/" + action, json={"analysis_set_id": aid, **scope},
                headers={"X-CSRF-Token": csrf},
            ))["modules"]

        expected = next(row for row in request() if row["graph_key"] == "example")
        assert request(graph_key="example") == [expected]
        assert request(graph_keys=["example"], summary=True) == [{**expected, "findings": []}]
    assert calls == [False] * 6


@pytest.mark.parametrize("auto", ["outcome"], indirect=True)
def test_inspection_rechecks_documents_and_previews_conditional_outcomes(auto):
    pilot, pid, aid, base, csrf, versions, frozen = auto
    web, service = pilot["web"], pilot["service"]
    headers = {"X-CSRF-Token": csrf}
    endpoint = pilot["prefix"] + "/inspection"

    def inspect(**scope):
        result = data(web.post(endpoint, json={"graph_key": "example", **scope}, headers=headers))
        return result["modules"][0]

    before = inspect(analysis_set_id=aid)
    assert not before["complete"] and before["counts"]["incomplete_flow"]
    assert not scene(auto)["gaps"]
    proof = """# 已收清收费项

已收清收费项导入后，系统创建账单、明细。
当前组装只有“订单号非空且实收大于0”才建立缴费记录。
已收清收费项不会创建退款订单。已收清收费项是否生成抵扣记录？
0实收账仍可保存账单，却没有对应的现金缴费记录。

## 证据索引

已收清收费项使用 ImportCollectedItemJob.java，见 BillHistoryServiceImpl.java。
开票页面使用 InvoiceService.java。
"""
    service.cancel_job(pilot["owner"], import_document(auto, proof), pid=pid)
    result = inspect(analysis_set_id=aid, scenario_key="normal", focus=["data_changes"])
    assert result["counts"] == {"graph_missing": 3}, result
    assert any("实收大于0" in f["question"] for f in result["findings"])
    plan = data(web.post(pilot["prefix"] + "/improvement-plan", headers=headers, json={
        "analysis_set_id": aid, "graph_keys": ["example"], "limit": 1,
    }))
    assert set(plan["modules"][0]["code_hints"]) == {"ImportCollectedItemJob", "BillHistoryServiceImpl"}
    assert not inspect(release_id=frozen["release_id"])["counts"].get("graph_missing")
    assert web.post(endpoint, json={"analysis_set_id": aid, "release_id": frozen["release_id"]}, headers=headers).status_code == 422
    job = accepted(web.post(base + "/automatic", json={
        "analysis_set_id": aid, "graph_keys": ["example"], "preview": True,
    }, headers={**headers, "Idempotency-Key": "preview-existing-outcomes"}))
    service.process_job(job["id"])
    path = base + "/automatic/" + job["id"]
    status = data(web.get(path))
    assert status["previews"] and status["previews"][0]["can_save"], status
    assert len(scene(auto)["effects"]) == 1
    data(web.post(path + "/previews/save", json={"preview_ids": [status["previews"][0]["id"]]},
                  headers={**headers, "Idempotency-Key": "save-existing-outcomes"}))
    saved = scene(auto)
    assert {obj["label"] for obj in saved["data_objects"]} == {"历史导入任务", "账单", "明细", "缴费记录"}
    assert any(e["condition"] == "订单号非空且实收大于0" for e in saved["effects"])
    assert any(edge["condition"] == "0实收账" for edge in saved["transitions"])
    after = inspect(analysis_set_id=aid)
    assert "graph_missing" not in after["counts"] and "incomplete_flow" not in after["counts"]


@pytest.mark.parametrize("auto", ["outcome"], indirect=True)
def test_graph_inspection_list_evidence_and_plan_browser(auto, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    pilot, pid, aid, *_ = auto
    service, web = pilot["service"], pilot["web"]
    text = "# 已收清收费项\n\n已收清收费项导入后，系统创建账单、明细。"
    service.cancel_job(pilot["owner"], import_document(auto, text), pid=pid)
    with native_studio(web.app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        with playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser:
            page = browser.new_page(viewport={"width": 1320, "height": 880})
            page.goto(url + f"/#project={pid}&analysis={aid}&view=links&reference_tab=graph-gaps")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            expect(page.get_by_text("图谱缺失 2", exact=True)).to_be_visible()
            with page.expect_response(lambda r: r.url.endswith("/business-graphs/inspection")):
                page.get_by_role("button", name="检查业务完整性", exact=True).click()
            expect(page.get_by_text("图谱缺失 2", exact=True)).to_be_visible()
            page.get_by_role("combobox", name="筛选模块状态").select_option("missing")
            page.get_by_role("button", name="已收清收费项业务完整性", exact=True).click()
            dialog = page.get_by_role("dialog", name="业务完整性与补充任务")
            expect(dialog.get_by_text("图谱未体现「账单」", exact=False)).to_be_visible()
            with page.expect_download() as saved:
                dialog.get_by_role("button", name="导出 Codex 补充任务").click()
            exported = json.loads(saved.value.path().read_text())
            assert [row["graph_key"] for row in exported["modules"]] == ["example"]
            assert exported["modules"][0]["counts"]["graph_missing"] == 2
            page.set_viewport_size({"width": 390, "height": 844})
            assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth + 1")



def test_outcome_writes_keep_each_payment_condition_after_partial_save():
    from types import SimpleNamespace
    from uuid import uuid4

    from vks_api.graph_outcomes import OutcomeSources

    doc = SimpleNamespace(id=str(uuid4()), name="收款")
    chapter = SimpleNamespace(id=str(uuid4()), name="历史导入", content=(
        "# 历史导入\n历史导入系统创建缴费记录。\n"
        "当现金支付，系统创建缴费记录。\n当线上支付，系统创建缴费记录。"
    ))
    corpus = OutcomeSources({(doc.id, chapter.id): (doc, chapter)}, {"历史导入"})
    effects = [SimpleNamespace(operation="create", step_key="submit", object_key="job", condition="")]
    objects = {"job": "导入任务", "payment": "缴费记录"}

    def pending():
        return {change.condition for change in corpus.changes("历史导入", "main", [], effects, objects)}

    assert pending() == {"现金支付", "线上支付"}
    effects.append(SimpleNamespace(operation="create", step_key="submit", object_key="payment", condition="现金支付"))
    assert pending() == {"线上支付"}
    effects.append(SimpleNamespace(operation="create", step_key="submit", object_key="payment", condition="线上支付"))
    assert pending() == set()

def test_gap_resolution_requires_question_terms_in_one_passage():
    from types import SimpleNamespace as Row

    gap = Row(target_key="check", question="各支付渠道怎样定义终态、未知和超时？",
              missing_evidence="待补本项目渠道策略、状态映射及原单回查入口。")
    graph = Row(graph_key="billing", gaps=[gap])

    def matches(text):
        change = Row(kind="rule", step_key="check", scenario_key="pay",
                     source=Row(section_revision_id="source", quote=text))
        return graph_auto_evolution._matching_gaps(graph, [Row(id="test", change=change)], set())["test"]

    assert not matches("| 页面栏目 | 怎样使用 | 开票项目、订单状态和发票入口 |")
    assert not matches("| 支付 |\n| 渠道 |\n| 终态 |\n| 未知 |\n| 超时 |")
    assert matches("支付渠道超时返回未知，需回查原单确认终态。")


def test_gap_proof_reimport_checks_logical_identity_and_text():
    from types import SimpleNamespace as Row
    from uuid import uuid4

    from vks_api.business_graph_generation import retained_gap_proofs

    gap = Row(target_key="step", question="如何核对收款？", missing_evidence="收款规则", evidence_keys=["context"])
    key = graph_auto_evolution.graph_gap_key("billing", gap)
    refs = {key: "proof"}
    rows = {"doc": Row(id=str(uuid4()), entity_id="doc", name="doc", project_id="project",
                       metadata_json={}, locator={})}

    def graph(version):
        evidence = []
        for name in ("proof", "context"):
            rid = name + version
            rows[rid] = Row(entity_id=name, name=name, content="请核对原收款。", id=str(uuid4()),
                            project_id="project", metadata_json={}, content_sha256=version)
            evidence.append(Row(key=name, document_revision_id="doc", section_revision_id=rid,
                                claim="核对原收款", content_sha256=version))
        return Row(evidence=evidence, graph_key="billing", gaps=[gap], transitions=[], effects=[],
                   steps=[Row(key="step", evidence_keys=["proof"])], impacts=[], data_objects=[], scenarios=[])

    before, after = graph("a"), graph("b")
    session = Row(get=lambda model, rid: rows.get(rid))
    rows["contextb"].content += "\n\n其他操作说明"
    assert retained_gap_proofs(before, after, refs, session=session) == refs
    rows["proofb"].entity_id = "unrelated"
    assert not retained_gap_proofs(before, after, refs, session=session)
    rows["proofb"].entity_id = "proof"
    rows["proofb"].content = "禁止核对原收款"
    assert not retained_gap_proofs(before, after, refs, session=session)


def test_append_independent_step_evidence_keeps_original_gap_proof():
    from types import SimpleNamespace as Row

    from vks_api.business_graph_contracts import GraphKnowledgeEntry, GraphStep
    from vks_api.business_graph_generation import retained_gap_proofs

    gap = Row(target_key="unknown", question="退款超时如何处理？", missing_evidence="渠道回执", evidence_keys=["source"])
    proof = {graph_auto_evolution.graph_gap_key("refund", gap): "source"}
    rule = GraphKnowledgeEntry(kind="exception", text="超时按原单查终态", evidence_key="source")
    step = GraphStep(key="unknown", module_key="desk", label="查原单", action="核对终态",
                     knowledge=[rule], evidence_keys=["source"])
    graph = Row(graph_key="refund", gaps=[gap], steps=[step], transitions=[], effects=[], impacts=[],
                data_objects=[], scenarios=[], evidence=[Row(key="source", claim=rule.text)])
    updated = deepcopy(graph)
    new = updated.steps[0]
    for name in ("check", "lock"):
        new.evidence_keys.append(name)
        new.knowledge.append(GraphKnowledgeEntry(kind="rule", text="核对" + name, evidence_key=name))
        updated.evidence.append(Row(key=name, claim=name))
    assert retained_gap_proofs(graph, updated, proof) == proof
    for change in ({"action": "重新发起退款"}, {"knowledge": new.knowledge[1:]},
                   {"knowledge": [*new.knowledge, rule.model_copy(update={"text": "禁止回查"})]},
                   {"evidence_keys": ["check", "lock"]}):
        revised = deepcopy(updated)
        revised.steps[0] = new.model_copy(update=change)
        assert not retained_gap_proofs(graph, revised, proof)


def test_targeted_checklist_copy_cannot_close_its_own_gap():
    from types import SimpleNamespace as Row

    gap = Row(target_key="unknown", question="退款超时如何确认终态？",
              missing_evidence="补同一退款申请号的超时回执及恢复操作。")
    graph = Row(graph_key="refund", gaps=[gap])
    key = graph_auto_evolution.graph_gap_key("refund", gap)

    def matches(text):
        change = Row(kind="rule", step_key="unknown", scenario_key="refund",
                     source=Row(section_revision_id="section", quote=text))
        return graph_auto_evolution._matching_gaps(graph, [Row(id="check", change=change)], {(key, "section")})["check"]

    assert not matches("- [ ] " + gap.missing_evidence)
    assert not matches(gap.question.rstrip("？"))
    assert not matches("待补退款超时回执及恢复操作")
    assert matches("退款超时后按原退款申请号回查终态。") == [key]


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_multiple_sources_round_trip_through_formal_graph(auto):
    pilot, pid, aid, _, _, versions, _ = auto
    web, service, owner = pilot["web"], pilot["service"], pilot["owner"]
    endpoint = pilot["prefix"] + "/gaps/overview"
    first = "审批退款超时时进入渠道回查原单。"
    second = "审批退款超时后进入业务系统按交易流水号回查原单。"
    for idx, quote in enumerate((first, second)):
        job = import_document(auto, f"# 退款规则{idx}\n\n{quote}\n", f"refund-{idx}.md")
        service.process_job(job)
        out = data(web.get(auto[3] + "/automatic/" + job))
        assert out["state"] == "applied"
    [update] = out["updates"]
    packet = data(web.get(
        f"/api/v5/projects/{pid}/graph-evolution/revisions/{update['revision_id']}/offline-package",
        params={"graph_key": "example", "commit_id": update["commit_id"]},
    ))
    [members] = packet["gap_proof_sets"].values()
    assert members == sorted(set(members)) and len(members) == 2
    replay_path = f"/api/v5/projects/{pid}/graph-evolution/offline-replays"
    headers = {"X-CSRF-Token": auto[4]}
    invalid = deepcopy(packet)
    invalid["gap_proof_sets"][next(iter(packet["gap_proof_sets"]))] = [members[0], members[0]]
    assert web.post(replay_path, json=invalid, headers=headers).status_code == 422
    replay = data(web.post(replay_path, json=packet, headers=headers))
    assert replay["state"] == "applied" and replay["commit_id"] == update["commit_id"]

    def read(params):
        gap = data(web.get(endpoint, params=params))["modules"][0]["gaps"][0]
        assert gap["status"] == "已核实", gap
        return {item["claim"] for item in gap["verification_evidence"]}
    assert read({"analysis_set_id": aid}) == {first, second}
    saved = versions.save_workspace(owner, pid, {"name": "联合依据", "analysis_set_id": aid}, "joint-evidence")
    assert read({"release_id": saved["release_id"]}) == {first, second}


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_downstream_rule_does_not_replace_original_step_proof(auto):
    pilot, _, aid, _, _, _, _ = auto
    first = "审批退款超时时进入渠道回查原单。"
    downstream = "审批退款时必须核对渠道回查原单的超时结果。"
    for idx, quote in enumerate((first, downstream)):
        job = import_document(auto, f"# 退款规则{idx}\n\n{quote}\n", f"refund-{idx}.md")
        pilot["service"].process_job(job)
        update = data(pilot["web"].get(auto[3] + "/automatic/" + job))["updates"][0]
        assert (update["step_key"] == "secret_step") == (idx == 0)
    endpoint = pilot["prefix"] + "/gaps/overview"
    gap = data(pilot["web"].get(endpoint, params={"analysis_set_id": aid}))["modules"][0]["gaps"][0]
    assert [item["claim"] for item in gap["verification_evidence"]] == [first]


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_repeated_document_graph_edits_and_safe_proof_restore(auto):
    """Restore only an exact graph against matching active evidence, never a stale source."""
    from tests.interactive.test_business_graph_authoring import authoring, save, writer
    from vks_api.versioning.restore import RestoreService

    pilot, pid, aid, _, _, versions, _ = auto
    service, owner = pilot["service"], pilot["owner"]
    headers = writer(pilot)
    text = "# 渠道回查\n\n4. 审批退款超时时进入渠道回查原单。\n"
    job, package = import_document(auto, text, with_package=True)
    service.process_job(job)
    restore = RestoreService(versions)

    def checkpoint(label):
        return versions.save_workspace(owner, pid, {"name": label, "analysis_set_id": aid}, label)

    def verified():
        gap, = scene(auto)["gaps"]
        assert gap["status"] == "已核实"
        return gap["key"]

    initial = verified()
    for i in range(3):
        job = import_document(auto, text + f"\n## 独立背景\n\n展示说明 {i}。\n", package_id=package["package_id"])
        service.cancel_job(owner, job, pid=pid)
        before = checkpoint(f"document-{i}")
        context = authoring(pilot, headers, before["release_id"])
        assert not context.get("save_blockers")
        edit = {**context["graph"], "title": f"核对退款 {i}"}
        receipt = data(save(pilot, headers, context, edit))
        assert data(save(pilot, headers, context, edit)) == receipt
        assert verified() == initial
        saved = checkpoint(f"graph-{i}")
    # Change the title once more without changing the underlying document revision.
    selected = authoring(pilot, headers, saved["release_id"])
    data(save(pilot, headers, selected, {**selected["graph"], "title": "另一标题"}))

    def plan():
        generation = versions.context(owner, pid)["workspace_generation"]
        return restore.prepare(owner, pid, saved["commit_id"], "graph", "example", generation)

    request = plan()
    assert request["changes"] == {"graphs": 1}
    result = restore.apply(owner, pid, request["plan_id"], request["fingerprint"], "restore-checked")
    assert result["restore_source_id"] == saved["commit_id"]
    assert verified() == initial
    # A plan valid before a new document revision cannot cross the revision fence.
    fresh = checkpoint("restore-baseline")
    current = authoring(pilot, headers, fresh["release_id"])
    data(save(pilot, headers, current, {**current["graph"], "title": "改写后的标题"}))
    stale = plan()
    job = import_document(auto, text.replace("进入", "禁止进入"), package_id=package["package_id"])
    service.cancel_job(owner, job, pid=pid)
    with pytest.raises(DomainError) as conflict:
        restore.apply(owner, pid, stale["plan_id"], stale["fingerprint"], "stale-proof")
    assert conflict.value.status in (409, 412)
    with pytest.raises(DomainError) as missing:
        plan()
    assert missing.value.code == "VKS_DEPENDENCY_CONFLICT"
    changed = checkpoint("opposite-rule")
    assert authoring(pilot, headers, changed["release_id"])["pending_evidence"]
    assert authoring(pilot, headers, saved["release_id"])["graph"]["title"] == "核对退款 2"


def test_manual_words_survive_real_automatic_update_and_snapshot(auto):
    pilot, pid, aid, base, csrf, versions, _ = auto
    web = pilot["web"]
    path = pilot["prefix"] + "/example"
    rid = pilot["raw"]["release_id"]
    author = path + "/authoring"
    raw = data(web.get(author, params={"release_id": rid}))
    form = {"release_id": rid, "base_graph_version": raw["graph_version"],
            "patch": {"maintenance": {"operation_id": "df179543-d9a3-4f2e-b9c1-5e8b5f14ac04", "kind": "text", "scene": "normal",
                                      "step": "secret_step", "label": "手动标题", "action": "人工摘要"}}}
    headers = {"X-CSRF-Token": csrf, "Idempotency-Key": "wording-test"}
    data(web.put(author, headers=headers, json=form))
    data(web.put(author, headers=headers, json=form))
    job = import_document(auto, "# 退款操作说明\n\n审批退款时必须核对原实收单。\n审批退款成功后不得重复发起。\n")
    pilot["service"].process_job(job)
    assert data(web.get(base + "/automatic/" + job))["state"] == "applied"
    workspace = data(web.get(path, params={"analysis_set_id": aid}))
    updated = data(web.get(author, params={"release_id": workspace["source_release_id"]}))
    step = next(s for s in updated["graph"]["steps"] if s["key"] == "secret_step")
    assert step["action"] == "审批退款" and step["knowledge"]
    form["release_id"] = workspace["source_release_id"]
    form["patch"]["maintenance"]["kind"] = "restore"
    headers["Idempotency-Key"] = "stale-wording"
    assert web.put(author, headers=headers, json=form).status_code == 412
    frozen = versions.save_workspace(pilot["owner"], pid, {"name": "微调", "analysis_set_id": aid}, "words")
    for params in ({"analysis_set_id": aid}, {"release_id": frozen["release_id"]}):
        scene = data(web.get(path + "/scenarios/normal", params=params))
        shown = next(s for s in scene["steps"] if s["key"] == "secret_step")
        assert (shown["label"], shown["action"]) == ("手动标题", "人工摘要")


def test_graph_maintenance_actions_in_browser(auto, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    pilot, pid, aid, *_ = auto
    with native_studio(pilot["web"].app, tmp_path, monkeypatch) as url, sync_playwright() as pw:
        with pw.chromium.launch(executable_path=chromium_path(pw)) as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(7000)
            page.goto(url + f"/#project={pid}&analysis={aid}&view=business-graph&graph=example&scenario=normal&step=secret_step")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台").click()
            edit = page.get_by_role("button", name="微调", exact=True)
            edit.click()
            dialog = page.get_by_role("dialog", name="节点调整")
            dialog.get_by_label("节点名称").fill("核对退款")
            note = "1. **选准接收人。** 再确认收款范围。\n2. " + "核对收款记录。" * 22 + "最后确认 `金额`。"
            dialog.get_by_label("节点说明").fill(note)
            dialog.get_by_role("button", name="保存文字").click()
            expect(page.locator(".graph-node-heading h3")).to_have_text("核对退款")
            intro = page.locator(".business-graph-node-text")
            expect(intro.locator("ol li strong")).to_have_text("选准接收人。")
            expect(intro.locator("li")).to_have_count(2)
            expect(intro.locator("code")).to_have_text("金额")
            expect(intro).not_to_contain_text("**")
            page.get_by_role("button", name="微调", exact=True).click()
            page.get_by_role("button", name="AI 调整节点", exact=True).click()
            expect(page.get_by_role("button", name="精简描述")).to_be_visible()
            page.get_by_role("button", name="关闭图谱生成").click()
            expect(page.get_by_role("button", name="AI 调整场景")).to_have_count(0)
            options = page.locator(".graph-view-options summary")
            options.click()
            data_toggle = page.get_by_role("button", name="查看全部数据变化")
            expect(data_toggle).to_be_visible()
            data_toggle.press("Escape")
            expect(options).to_be_focused()
            expect(data_toggle).not_to_be_visible()
            page.set_viewport_size({"width": 390, "height": 844})
            options.click()
            expect(data_toggle).to_be_in_viewport()
            page.get_by_role("button", name="场景设置").click()
            expect(page.get_by_role("button", name="AI 调整场景")).to_be_visible()
            expect(page.get_by_role("button", name="删除场景")).to_be_visible()


def test_restore_then_reapply_same_caption_is_a_new_edit(auto):
    from uuid import uuid4

    pilot, _, _, _, csrf, *_ = auto
    web, rid = pilot["web"], pilot["raw"]["release_id"]
    path = pilot["prefix"] + "/example/authoring"
    for kind in ("text", "restore", "text"):
        current = data(web.get(path, params={"release_id": rid}))
        operation = str(uuid4())
        change = {"kind": kind, "scene": "normal", "operation_id": operation}
        if kind == "text":
            change["label"] = "退款"
        payload = {"release_id": rid, "base_graph_version": current["graph_version"], "patch": {"maintenance": change}}
        data(web.put(path, headers={"X-CSRF-Token": csrf, "Idempotency-Key": operation}, json=payload))
    result = data(web.get(path, params={"release_id": rid}))
    assert result["graph"]["lettering"]["normal"]["@"]["label"] == "退款"


@pytest.mark.parametrize("case", ["wrong_scene", "global_gap", "node_reuse", "scene_reuse"])
def test_adjustment_rejects_out_of_scope_proposals(auto, monkeypatch, case):
    from uuid import uuid4

    from vks_api import ai_gateway

    from tests.interactive.test_business_graphs import configure_graph_model, graph_model_response

    pilot = auto[0]
    headers = configure_graph_model(pilot)
    web, scope = pilot["web"], pilot["scope"]
    endpoint = f"{pilot['prefix']}/example/generation"
    node = case in ("wrong_scene", "node_reuse")
    author = endpoint.removesuffix("/generation") + "/authoring"
    if case.endswith("reuse"):
        raw = web.get(author, params=scope).json()["data"]
        patch = {"maintenance": {"kind": "text", "scene": "private_scenario", "step": "wait",
                                 "label": "人工标题", "action": "人工说明", "operation_id": str(uuid4())}}
        assert web.put(author, headers={**headers, "Idempotency-Key": str(uuid4())},
                       json={**scope, "base_graph_version": raw["graph_version"], "patch": patch}).is_success
    before = web.get(author, params=scope).json()["data"]
    calls = []

    def model(_config, body):
        response = graph_model_response(body)
        output = response["output"][0]["content"][0]
        draft = json.loads(output["text"])
        draft["scenarios"][0]["key"] = "private_scenario"
        draft["steps"][0]["key"] = draft["scenarios"][0]["start_step"] = "wait"
        if case == "wrong_scene":
            draft["scenarios"][0]["key"] = "normal"
        if case == "global_gap":
            draft["gaps"] = [{"target_key": "example", "question": "是否适用全部业务流程？",
                              "missing_evidence": "需要补充适用范围", "evidence_keys": draft["steps"][0]["evidence_keys"]}]
        output["text"] = json.dumps(draft)
        calls.append(body)
        return response

    monkeypatch.setattr(ai_gateway, "request_model", model)
    form = {**scope, "operation": "append", "scene_key": "private_scenario", "instruction": "精简流程"}
    assert web.post(endpoint, json={**form, "node_key": "start"}, headers=headers).status_code == 409
    assert not calls
    if node:
        form["node_key"] = "wait"
    original = web.get(endpoint.removesuffix("/generation") + "/scenarios/normal", params=scope).json()["data"]
    result = web.post(endpoint, json=form, headers=headers)
    assert result.status_code == 409, result.text
    assert web.get(author, params=scope).json()["data"] == before
    assert web.get(endpoint.removesuffix("/generation") + "/scenarios/normal", params=scope).json()["data"] == original


@pytest.mark.parametrize("auto", ["gap"], indirect=True)
def test_targeted_adjustment_protects_shared_proofs(auto):
    from types import SimpleNamespace
    from uuid import uuid4

    from vks_api.business_graph_contracts import BusinessGraphInput
    from vks_api.business_graph_generation import GraphGenerator
    from vks_api.business_graphs import graph_gap_key
    from vks_api.graph_maintenance import adjust

    pilot = auto[0]
    base = BusinessGraphInput.model_validate(pilot["raw"])
    key = graph_gap_key(base.graph_key, base.gaps[0])
    scene = next(s for s in base.scenarios if s.key == "private_scenario")
    step = next(s for s in base.steps if s.key == "wait")
    if "public" not in step.evidence_keys:
        step.evidence_keys.append("public")
    ref = next(e for e in base.evidence if e.key == "public")
    form = SimpleNamespace(scene_key=scene.key, node_key=step.key)

    def check(label, action):
        draft = SimpleNamespace(scenarios=[scene], steps=[step.model_copy(update={
            "label": label, "action": action, "knowledge": [], "evidence_keys": ["public"],
        })], evidence=[ref], effects=[], transitions=[], data_objects=[], gaps=[])
        graph, keys = adjust(base, draft, form, uuid4())
        proposal = SimpleNamespace(graph=graph, added_scenario_keys=keys)
        GraphGenerator._guard_adjustment(None, base, proposal, {"gap_proof_sets": {key: "public"}})
        return graph

    assert check(step.label + "。", step.action) == base
    with pytest.raises(DomainError, match="已核实"):
        check(step.label, "改为发起退款")


def test_adjustment_resolves_links_against_selected_workspace(auto, monkeypatch):
    from vks_api.business_graph_authoring import GraphAuthoring
    from vks_api.business_graph_generation import GraphGenerationRequest, GraphGenerator
    from vks_api.business_graphs import BusinessGraphService

    pilot, pid, *_ = auto
    generator = GraphGenerator(BusinessGraphService(pilot["service"]))
    form = GraphGenerationRequest(release_id=pilot["raw"]["release_id"], operation="append",
                                  scene_key="private_scenario", node_key="wait", instruction="精简描述")
    original = GraphAuthoring._validate_links
    selections = []

    def validate(self, *args, **kwargs):
        selections.append(kwargs.get("selection"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(GraphAuthoring, "_validate_links", validate)
    with generator.graphs.reading.db() as session:
        generator._generation_target(session, pilot["owner"], pid, "example", form)
        assert selections and selections[-1]
        tree, root = selections[-1]
        assert tree.find(pid, root, "graphs", "example")


def test_node_adjustment_uses_compact_proposal(auto, monkeypatch):
    from vks_api import ai_gateway

    from tests.interactive.test_business_graphs import configure_graph_model, graph_model_response

    pilot = auto[0]
    headers = configure_graph_model(pilot)
    web, scope = pilot["web"], pilot["scope"]
    endpoint = f"{pilot['prefix']}/example/generation"
    calls = []

    def model(_config, body):
        schema = body["text"]["format"]["schema"]
        assert "scenarios" not in schema["properties"] and "modules" not in schema["properties"]
        assert body["max_output_tokens"] <= 1800
        response = graph_model_response(body)
        block = response["output"][0]["content"][0]
        keys = json.loads(block["text"])["steps"][0]["evidence_keys"]
        block["text"] = json.dumps({"status": "ready", "label": "等待处理", "action": "等待业务结果",
                                        "evidence_keys": keys, "knowledge": []})
        calls.append(body)
        return response

    monkeypatch.setattr(ai_gateway, "request_model", model)
    form = {**scope, "operation": "append", "scene_key": "private_scenario", "node_key": "wait",
            "instruction": "精简描述"}
    result = web.post(endpoint, json=form, headers=headers)
    assert result.is_success, result.text
    assert len(calls) == 1


def test_append_sources_preserve_large_graph_and_new_chapters():
    from uuid import uuid4

    from vks_api.business_graph_append import append_inputs
    from vks_api.business_graph_contracts import GraphEvidenceInput
    rows = [GraphEvidenceInput(key=f"s-{i}", document_revision_id=uuid4(), section_revision_id=uuid4(),
                               content_sha256="a" * 64, claim="原文片段") for i in range(489)]
    assert len(append_inputs(rows[:-1], rows[:2])) == 488
    assert len(append_inputs(rows[:-1], rows[-1:])) == 489
    assert len(append_inputs(rows[:203], rows[203:213])) == 213
    assert len(append_inputs(rows, [rows[0].model_copy(update={"content_sha256": "b" * 64})])) == 490


@pytest.mark.parametrize("auto", ["broken-effect"], indirect=True)
def test_source_repair_commits_new_graph_and_preserves_saved_history(auto):
    from vks_api.business_graphs import BusinessGraphService
    from vks_api.graph_effect_quality import repair_workspace
    from vks_api.versioning.graphs import graph_revision

    pilot, pid, aid, _, _, _, frozen = auto
    service, actor = pilot["service"], pilot["owner"]
    graphs = BusinessGraphService(service)

    def read(s, rid=None):
        tree, root = graphs._selected_graphs(s, actor, pid, rid, None if rid else aid)
        ref = tree.find(pid, root, "graphs", "example")
        return graph_revision(service, s, pid, tree.record(ref)).graph

    with service.db() as s:
        before = read(s)
        assert repair_workspace(service, s, actor, pid, aid) == [("example", 1)]
    with service.db() as s:
        after = read(s)
        assert before == read(s, frozen["release_id"])
        assert before.effects[:-1] == after.effects
        assert before.data_objects[:-1] == after.data_objects
        assert before.evidence == after.evidence
        assert repair_workspace(service, s, actor, pid, aid) == []
