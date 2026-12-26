"""Batch-bind source Markdown and project status without altering graph facts."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select
from vks_api import ai_gateway
from vks_api.business_graph_supplements import GraphSupplements, parse_gap, parse_manifest
from vks_api.business_graphs import BusinessGraphService
from vks_api.materials import MaterialService, MaterialTrash
from vks_api.models import Artifact, Revision

from tests.interactive import test_business_graphs, test_materials
from tests.interactive.test_business_graph_authoring import authoring, save, writer

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory


def manifest(graph, release_id, release_no, page):
    return (
        f"# 收费台｜VKS 图谱资料补充\n\n"
        f"- 模块键 `{graph}`\n"
        f"- 缺口清单 {release_no}（{release_id}）\n"
        f"- {release_no} 原型定位标识 `{page}`\n"
    )


def gap(key, status, *, legacy=False):
    fields = (
        f"- 处理结果 **{status}**" if legacy
        else f"- 资料依据 · 有本地源码定位\n- 项目闭环状态 **{status}**"
    )
    return (
        f'\n<a id="gap-{key}"></a>\n\n'
        "## 缺口 01 · 收费结果何时回写\n\n"
        f"- 缺口编号 `{key}`\n"
        "- 关联位置 正常缴费 `normal`\n"
        "- 目标 正常缴费 · `scenario` `normal`\n"
        f"{fields}\n\n"
        "### 可用于图谱的结论\n\n"
        "人工记录，保留待验证。\n\n"
        "### 现场待核对\n\n"
        "需要实际项目的回写记录。\n"
    )


def test_metadata_is_exact_and_supports_both_company_formats():
    release_id, page, number = uuid4(), "e" * 64, "f" * 64
    original = manifest("charge-station", release_id, "v24", page)
    assert parse_manifest(original) == ("charge-station", release_id, "v24", page)
    assert parse_manifest("\ufeff" + original.replace("\n", "\r\n")) == ("charge-station", release_id, "v24", page)
    assert parse_manifest(original + "- 模块键 `another-graph`\n") is None
    assert parse_manifest("```md\n" + original + "```") is None
    assert parse_manifest(original.replace("# 收费台", "## 收费台")) is None
    legacy = "## " + gap(number, "待验证", legacy=True).split("## ", 1)[1]
    assert parse_gap(legacy) == (number, "待验证", None)
    latest = "## " + gap(number, "待补资料").split("## ", 1)[1]
    assert parse_gap(latest) == (number, "待补资料", "有本地源码定位")
    assert parse_gap(latest.replace("- 项目闭环状态 **待补资料**\n", "")) == (
        number, "待补资料", "有本地源码定位",
    )
    assert parse_gap(latest + "- 项目闭环状态 **已核实**") == (number, "待补资料", "有本地源码定位")
    duplicate = latest.replace("- 资料依据", f"- 缺口编号 `{number}`\n- 资料依据")
    assert parse_gap(duplicate) is None
    assert parse_gap(latest.replace("- 缺口编号", "  > - 缺口编号")) is None


def current_gap(pilot, question):
    overview = test_business_graphs.project_get(pilot, "gaps/overview").json()["data"]
    graph = next(row for row in overview["modules"] if row["graph_key"] == "example")
    return graph, next(row for row in graph["gaps"] if row["question"] == question)


def supplement_release(pilot, files):
    service, owner, aid = pilot["service"], pilot["owner"], pilot["aid"]
    manager, pid = MaterialService(service), pilot["raw"]["project_id"]
    staged = [
        test_materials.stage(service, owner, manager, pid, aid, "documents", content, filename=name)
        for name, content in files.items()
    ]
    test_materials.activate(service, owner, manager, pid, aid, staged)
    return manager.checkpoint(owner, pid, aid, "图谱补充资料", str(uuid4()))


def test_links_selected_saved_document_and_keeps_graph_gaps(pilot):
    graph, pending = current_gap(pilot, "Visible question")
    source = supplement_release(pilot, {
        "example.md": manifest("example", graph["release_id"], graph["release_no"], graph["menu"]["page_ref"])
        + gap(pending["key"], "待验证"),
        "覆盖总表.md": "# VKS 图谱资料补齐覆盖总表\n\n只用于对账。\n",
        "wrong-ref.md": manifest("example", graph["release_id"], graph["release_no"], "a" * 64)
        + gap(pending["key"], "已核实"),
    })
    endpoint = pilot["prefix"] + "/supplements"
    body = {
        "source_release_id": source["id"],
        "filenames": ["example.md", "覆盖总表.md", "wrong-ref.md", "absent.md"],
    }
    full_writer = writer(pilot)
    web = pilot["web"]
    original = deepcopy(test_business_graphs.project_get(pilot, "example/scenarios/normal").json()["data"])
    original_graph = pilot["path"].read_bytes()
    assert web.post(endpoint, headers=pilot["full"], json=body).status_code == 403
    result = web.post(endpoint, headers=full_writer, json=body)
    assert result.status_code == 200, result.text
    receipt = result.json()["data"]
    assert receipt["linked_files"] == receipt["linked_gaps"] == 1
    assert {row["filename"] for row in receipt["unmatched"]} == {"覆盖总表.md", "wrong-ref.md", "absent.md"}
    link, = receipt["links"]
    assert link["source_release_id"] == source["id"]
    assert link["gap_key"] == pending["key"]
    assert link["question"] == pending["question"]
    assert link["source_label"] == "有本地源码定位" and link["status"] == "待验证"
    assert link["section_label"].startswith("缺口 01")
    detail_gap = next(row for row in original["gaps"] if row["key"] == pending["key"])
    assert detail_gap["status"] == "未补资料"
    detail_gap["status"] = "待验证"
    assert test_business_graphs.project_get(pilot, "example/scenarios/normal").json()["data"] == original
    assert pilot["path"].read_bytes() == original_graph
    assert test_business_graphs.project_get(pilot, "example/supplements").json()["data"]["links"] == [link]
    assert web.post(endpoint, headers=full_writer, json=body).json()["data"] == receipt
    listed = web.post(
        endpoint, headers=full_writer, json={"source_release_id": source["id"], "document_ids": [link["document_id"]]},
    ).json()["data"]
    assert listed["links"] == [link] and listed["unmatched"] == []
    assert web.get(
        pilot["prefix"].replace(pilot["raw"]["project_id"], pilot["other"]) + "/example/supplements",
        headers=full_writer, params=pilot["scope"],
    ).status_code in (403, 404)

    # A policy change on the exact saved document must never expose the sidecar.
    with pilot["service"].db() as s:
        doc = s.scalar(select(Revision).where(Revision.id == link["document_revision_id"]))
        s.get(Artifact, doc.artifact_id).sensitivity = "confidential"
    assert test_business_graphs.project_get(pilot, "example/supplements", actor="limited").json()["data"]["links"] == []


def test_generation_prefers_linked_nested_chapters_from_the_selected_release(pilot, monkeypatch):
    graph, pending = current_gap(pilot, "Visible question")
    pid = pilot["raw"]["project_id"]
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": pilot["raw"]["menu"], "source_release_id": graph["release_id"]}],
    })
    source = supplement_release(pilot, {
        "example.md": manifest("example", graph["release_id"], graph["release_no"], graph["menu"]["page_ref"])
        + gap(pending["key"], "待验证"),
    })
    web = pilot["web"]
    binding = web.post(pilot["prefix"] + "/supplements", headers=writer(pilot), json={
        "source_release_id": source["id"], "filenames": ["example.md"],
    })
    assert binding.status_code == 200, binding.text
    headers = test_business_graphs.configure_graph_model(pilot)
    seen = []

    def model(_config, body):
        seen.append(json.loads(body["input"][1]["content"])["sources"])
        return test_business_graphs.graph_model_response(body)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    endpoint = pilot["prefix"] + "/example/generation"
    for release_id in (graph["release_id"], source["id"]):
        response = web.post(endpoint, headers=headers, json={"release_id": release_id})
        assert response.status_code == 200, response.text
    assert not any("supplement" in item for item in seen[0])
    assert seen[1][0]["section_title"] == "可用于图谱的结论"
    assert any("人工记录，保留待验证。" in item["text"] for item in seen[1][0]["passages"])
    assert seen[1][0]["supplement"] == {"gap": "缺口 01 · 收费结果何时回写", "status": "待验证"}
    assert any("Public sample" in item["section_title"] for item in seen[1])
    with pilot["service"].db() as s:
        revision = s.get(Revision, binding.json()["data"]["links"][0]["document_revision_id"])
        s.get(Artifact, revision.artifact_id).sensitivity = "confidential"
    response = web.post(endpoint, headers=headers, json={"release_id": source["id"]})
    assert response.status_code == 200, response.text
    assert not any(
        "supplement" in item or any("人工记录" in passage["text"] for passage in item["passages"])
        for item in seen[2]
    )


def test_effective_status_updates_in_scenario_and_overview_with_reader_permissions(pilot):
    graph, pending = current_gap(pilot, "Visible question")
    header = manifest("example", graph["release_id"], graph["release_no"], graph["menu"]["page_ref"])
    endpoint = pilot["prefix"] + "/supplements"
    headers = writer(pilot)
    pid = pilot["raw"]["project_id"]
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": pilot["raw"]["menu"], "source_release_id": graph["release_id"]}],
    })

    def bind(source, filename, author=headers):
        response = pilot["web"].post(
            endpoint, headers=author, json={"source_release_id": source["id"], "filenames": [filename]},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    def refresh(actor="full"):
        overview = test_business_graphs.project_get(pilot, "gaps/overview", actor=actor).json()["data"]
        gap_row = next(gap for row in overview["modules"] for gap in row["gaps"] if gap["key"] == pending["key"])
        detail = test_business_graphs.project_get(pilot, "example/scenarios/normal", actor=actor).json()["data"]
        detail_gap = next(row for row in detail["gaps"] if row["key"] == pending["key"])
        assert gap_row["status"] == detail_gap["status"]
        assert gap_row["question"] == pending["question"] and detail_gap["missing_evidence"] == pending["missing_evidence"]
        return (gap_row["status"], overview["gap_count"], overview["closed_gap_count"])

    _, original_open, _ = refresh()
    _, limited_open, _ = refresh("limited")
    # A pinned graph can still use an older manifest after the version has
    # been removed from the material picker. New supplemental files use a
    # readable saved release of their own.
    with pilot["service"].db() as s:
        s.add(MaterialTrash(
            project_id=pid, kind="purged_version", target_id=graph["release_id"], deleted_by=pilot["owner"].id,
        ))
    first = supplement_release(pilot, {"pending.md": header + gap(pending["key"], "待补资料")})
    limited_writer = writer(pilot, can_read_sources=False)
    denied_before = pilot["web"].post(endpoint, headers=limited_writer, json={
        "source_release_id": first["id"], "filenames": ["pending.md"],
    })
    assert denied_before.status_code == 403
    assert bind(first, "pending.md")["linked_gaps"] == 1
    assert refresh() == ("待补资料", original_open, 0)

    answer = "Visible question requires writing back to the original payment after approval."
    confirmed = supplement_release(pilot, {
        "confirmed.md": header + gap(pending["key"], "已核实").replace(
            "人工记录，保留待验证。", answer + "\n审批通过后回写同一笔原实收单。",
        ),
    })
    result = bind(confirmed, "confirmed.md")
    assert result["linked_gaps"] == 1, result["unmatched"]
    closed, = result["links"]
    assert refresh() == ("待补资料", original_open, 0)
    assessment = GraphSupplements(BusinessGraphService(pilot["service"]))
    owner = pilot["owner"]
    [work] = assessment.coverage_work(owner, pid, release_id=graph["release_id"], graph_key="example")
    assert assessment.coverage_work(owner, pid, analysis_set_id=pilot["aid"], limit=1) == [work]
    assert assessment.coverage_work(owner, pid, source_release_id=first["id"]) == []
    assert all("项目闭环状态" not in text for text in work.excerpts)
    assert assessment.preflight_coverage(owner, pid, [work])
    assert assessment.save_coverage(owner, pid, [work], {work.key: {
        "sufficient": True, "reason": "已说明回写条件", "quote": "原文没有这句话",
    }}) == 0
    assert assessment.save_coverage(owner, pid, [work], {work.key: {
        "sufficient": True, "reason": "原文存在但未对应问题主语", "quote": "审批通过后回写同一笔原实收单。",
    }}) == 0
    assert assessment.save_coverage(owner, pid, [work], {work.key: {
        "sufficient": True, "reason": "已有可引用内容", "quote": answer,
    }}) == 1
    assert assessment.coverage_work(owner, pid, release_id=graph["release_id"], graph_key="example") == []
    assert refresh() == ("已核实", original_open - 1, 1)
    assert refresh("limited") == ("已核实", limited_open - 1, 1)
    current = pilot["web"].get(
        pilot["prefix"] + "/gaps/overview", headers=headers, params={"analysis_set_id": pilot["aid"]},
    )
    assert current.status_code == 200, current.text
    assert current.json()["data"]["closed_gap_count"] == 1
    older = bind(first, "pending.md")
    assert older["linked_gaps"] == 0 and "缺口无法关联" in older["unmatched"][0]["reason"]
    assert refresh() == ("已核实", original_open - 1, 1)

    with pilot["service"].db() as s:
        doc = s.get(Revision, closed["document_revision_id"])
        s.get(Artifact, doc.artifact_id).sensitivity = "confidential"
    assert refresh("limited") == ("未补资料", limited_open, 0)
    assert refresh() == ("已核实", original_open - 1, 1)
    latest = supplement_release(pilot, {"newer.md": header + gap(pending["key"], "待验证")})
    denied_after = pilot["web"].post(endpoint, headers=limited_writer, json={
        "source_release_id": latest["id"], "filenames": ["newer.md"],
    })
    assert denied_after.status_code == 403
    assert denied_after.json()["error"] == denied_before.json()["error"]
    assert refresh() == ("已核实", original_open - 1, 1)
    with pilot["service"].db() as s:
        s.add(MaterialTrash(
            project_id=pid, kind="version", target_id=confirmed["id"],
            deleted_by=pilot["owner"].id,
        ))
    assert refresh() == ("未补资料", original_open, 0)
    assert test_business_graphs.project_get(pilot, "example/supplements").json()["data"]["links"] == []
    with pilot["service"].db() as s:
        s.delete(s.get(MaterialTrash, (pid, "version", confirmed["id"])))
    assert refresh() == ("已核实", original_open - 1, 1)
    with pilot["service"].db() as s:
        s.add(MaterialTrash(
            project_id=pid, kind="purged_version", target_id=confirmed["id"], deleted_by=pilot["owner"].id,
        ))
    assert bind(latest, "newer.md")["linked_gaps"] == 1
    assert refresh() == ("待验证", original_open, 0)
    assert not assessment.preflight_coverage(owner, pid, [work])
    assert assessment.save_coverage(owner, pid, [work], {work.key: {
        "sufficient": True, "reason": "旧材料", "quote": answer,
    }}) == 0


def test_coverage_reopens_only_when_the_assessed_gap_inputs_change(pilot, monkeypatch):
    graph, pending = current_gap(pilot, "Visible question")
    release_id = graph["release_id"]
    pid = pilot["raw"]["project_id"]
    owner = pilot["owner"]
    answer = "Visible question requires writing back to the original payment after approval."
    source = supplement_release(pilot, {
        "answer.md": manifest("example", release_id, graph["release_no"], graph["menu"]["page_ref"])
        + gap(pending["key"], "待验证").replace("人工记录，保留待验证。", answer),
    })
    headers = writer(pilot)
    response = pilot["web"].post(pilot["prefix"] + "/supplements", headers=headers, json={
        "source_release_id": source["id"], "filenames": ["answer.md"],
    })
    assert response.is_success, response.text

    assessment = GraphSupplements(BusinessGraphService(pilot["service"]))
    work_scope = {"release_id": release_id, "graph_key": "example"}
    [original] = assessment.coverage_work(owner, pid, **work_scope)

    def decision(item):
        return {item.key: {"sufficient": True, "reason": "已说明回写条件", "quote": answer}}

    def statuses():
        _, summary = current_gap(pilot, pending["question"])
        scenario = test_business_graphs.project_get(pilot, "example/scenarios/normal").json()["data"]
        detail = next(row for row in scenario["gaps"] if row["key"] == pending["key"])
        [link] = test_business_graphs.project_get(pilot, "example/supplements").json()["data"]["links"]
        assert summary["key"] == detail["key"] == link["gap_key"] == pending["key"]
        return (summary["status"], detail["status"], link["status"])

    assert assessment.save_coverage(owner, pid, [original], decision(original)) == 1
    assert statuses() == ("已核实",) * 3

    anchor_id = str(original.ref.section_revision_id)
    [answer_id] = [
        sid for (sid, _), excerpt in zip(original.inputs, original.excerpts, strict=True) if answer in excerpt
    ]
    assert answer_id != anchor_id
    chapters = [
        {"document_revision_id": str(original.ref.document_revision_id), "revision_id": sid}
        for sid in dict.fromkeys((anchor_id, *(sid for sid, _ in original.inputs)))
    ]
    with assessment.graphs.reading.db() as session:
        _, menu, _ = assessment._graph(session, owner, pid, release_id, "example")
        target = SimpleNamespace(menu=menu)
        all_inputs = assessment.generation_sections(session, owner, pid, "example", target, chapters)
        restricted_inputs = assessment.generation_sections(
            session, owner, pid, "example", target, [row for row in chapters if row["revision_id"] != answer_id],
        )
    assert all_inputs[anchor_id]["status"] == "已核实"
    assert answer_id not in restricted_inputs
    assert restricted_inputs[anchor_id]["status"] == "待验证"

    context = authoring(pilot, headers, release_id)
    draft = deepcopy(context["graph"])
    draft["scenarios"][0]["label"] = "Renamed without changing gap evidence"
    renamed = save(pilot, headers, context, draft)
    assert renamed.is_success, renamed.text
    current = renamed.json()["data"]
    assert current["graph_version"] != context["graph_version"]
    assert assessment.coverage_work(owner, pid, **work_scope) == []
    assert statuses() == ("已核实",) * 3

    changed = deepcopy(current["graph"])
    [key] = next(row for row in changed["gaps"] if row["question"] == pending["question"])["evidence_keys"]
    next(row for row in changed["evidence"] if row["key"] == key)["claim"] = "Changed supporting evidence"
    modified = save(pilot, headers, current, changed)
    assert modified.is_success, modified.text
    assert statuses() == ("待验证",) * 3
    [replacement] = assessment.coverage_work(owner, pid, **work_scope)
    assert replacement.key != original.key and replacement.ref == original.ref
    assert replacement.inputs == original.inputs and replacement.excerpts == original.excerpts
    assert not assessment.preflight_coverage(owner, pid, [original])
    assert assessment.save_coverage(owner, pid, [original], decision(original)) == 0
    assert assessment.preflight_coverage(owner, pid, [replacement])
    assert assessment.save_coverage(owner, pid, [replacement], decision(replacement)) == 1
    assert statuses() == ("已核实",) * 3
    assert assessment.coverage_work(owner, pid, **work_scope) == []

    may_send = assessment._may_send

    def sending_policy(s, project_id, revision, allow_source):
        return may_send(s, project_id, revision, allow_source) and (
            revision.name != "现场待核对" or allow_source
        )

    monkeypatch.setattr(assessment, "_may_send", sending_policy)
    # A partially sendable subtree is not a new input to bill or approve.
    assert assessment.coverage_work(owner, pid, **work_scope) == []
    assert not assessment.preflight_coverage(owner, pid, [replacement])
    assert assessment.save_coverage(owner, pid, [replacement], decision(replacement)) == 0
    assert assessment.coverage_work(owner, pid, **work_scope, allow_source=True) == []
    assert statuses() == ("已核实",) * 3


def test_ai_reports_missing_information_and_omits_confidential_material(pilot):
    graph, pending = current_gap(pilot, "Visible question")
    pid = pilot["raw"]["project_id"]
    owner = pilot["owner"]
    source = supplement_release(pilot, {
        "content.md": manifest("example", graph["release_id"], graph["release_no"], graph["menu"]["page_ref"])
        + gap(pending["key"], "待验证").replace("- 项目闭环状态 **待验证**\n", ""),
    })
    saved = pilot["web"].post(pilot["prefix"] + "/supplements", headers=writer(pilot), json={
        "source_release_id": source["id"], "filenames": ["content.md"],
    })
    [link] = saved.json()["data"]["links"]
    assessment = GraphSupplements(BusinessGraphService(pilot["service"]))
    [work] = assessment.coverage_work(owner, pid, release_id=graph["release_id"], limit=1)
    with pilot["service"].db() as s:
        doc = s.get(Revision, link["document_revision_id"])
        s.get(Artifact, doc.artifact_id).sensitivity = "confidential"
    assert not assessment.preflight_coverage(owner, pid, [work], allow_source=True)
    assert assessment.coverage_work(owner, pid, release_id=graph["release_id"], allow_source=True) == []
    with pilot["service"].db() as s:
        doc = s.get(Revision, link["document_revision_id"])
        s.get(Artifact, doc.artifact_id).sensitivity = "internal"
    assert assessment.save_coverage(owner, pid, [work], {work.key: {
        "sufficient": False, "reason": "缺少可定位的回写触发条件。", "quote": "",
    }}) == 1
    _, row = current_gap(pilot, pending["question"])
    assert row["status"] == "待补资料" and row["missing_evidence"] == "缺少可定位的回写触发条件。"
    assert assessment.coverage_work(owner, pid, release_id=graph["release_id"]) == []


def test_conflicting_gap_uploads_leave_earlier_binding_intact(pilot):
    graph, pending = current_gap(pilot, "Visible question")
    header = manifest("example", graph["release_id"], graph["release_no"], graph["menu"]["page_ref"])
    source = supplement_release(pilot, {
        "example.md": header + gap(pending["key"], "待验证", legacy=True),
        "other.md": header + gap(pending["key"], "待补资料"),
    })
    endpoint = pilot["prefix"] + "/supplements"
    headers = writer(pilot)

    def bind(*filenames):
        response = pilot["web"].post(
            endpoint, headers=headers, json={"source_release_id": source["id"], "filenames": list(filenames)},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    first = bind("example.md")["links"]
    assert len(first) == 1 and first[0]["status"] == "待验证"
    conflicting = bind("example.md", "other.md")
    assert conflicting["linked_gaps"] == 0 and len(conflicting["unmatched"]) == 2
    assert test_business_graphs.project_get(pilot, "example/supplements").json()["data"]["links"] == first
    stale = bind("other.md")
    assert stale["linked_gaps"] == 0 and stale["unmatched"][0]["reason"] == conflicting["unmatched"][0]["reason"]
    assert bind("example.md")["links"] == first
    assert test_business_graphs.project_get(pilot, "example/supplements").json()["data"]["links"] == first


def test_supplements_authorize_graph_before_returning_empty_links(pilot):
    ref = pilot["raw"]["evidence"][0]
    with pilot["service"].db() as s:
        section = s.get(Revision, ref["section_revision_id"])
        s.get(Artifact, section.artifact_id).sensitivity = "confidential"
    restricted = test_business_graphs.project_get(pilot, "example/supplements", actor="limited")
    unknown = test_business_graphs.project_get(pilot, "missing-graph/supplements", actor="limited")
    assert restricted.status_code == unknown.status_code == 404
    assert restricted.json()["error"] == unknown.json()["error"]
    assert test_business_graphs.project_get(pilot, "example/supplements").json()["data"]["links"] == []


def test_material_package_distinguishes_same_basename_from_an_older_import(pilot):
    graph, pending = current_gap(pilot, "Visible question")
    header = manifest("example", graph["release_id"], graph["release_no"], graph["menu"]["page_ref"])
    service, owner, aid = pilot["service"], pilot["owner"], pilot["aid"]
    manager, pid = MaterialService(service), pilot["raw"]["project_id"]
    filename = "example.markdown"
    packages = [
        test_materials.stage(service, owner, manager, pid, aid, "documents", header + gap(pending["key"], status),
                             filename=filename)
        for status in ("待补资料", "待验证")
    ]
    test_materials.activate(service, owner, manager, pid, aid, packages)
    release = manager.checkpoint(owner, pid, aid, "补充资料同名版本", str(uuid4()))
    endpoint = pilot["prefix"] + "/supplements"
    headers = writer(pilot)
    request = {"source_release_id": release["id"], "filenames": [filename]}
    ambiguous = pilot["web"].post(endpoint, headers=headers, json=request)
    assert ambiguous.status_code == 200, ambiguous.text
    assert ambiguous.json()["data"]["linked_gaps"] == 0
    selected = pilot["web"].post(
        endpoint, headers=headers, json={**request, "material_package_id": packages[-1]["package_id"]},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["data"]["links"][0]["status"] == "待验证"
