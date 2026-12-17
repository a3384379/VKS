"""Exercise ordinary document evidence through graph preview and atomic adoption."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from sqlalchemy import select
from vks_api.integration_models import OperationLink, SyncOperation
from vks_api.materials import MaterialService
from vks_api.models import Artifact, Revision
from vks_api.versioning.restore import RestoreService
from vks_api.versioning.service import VersionService

from tests.interactive import test_business_graphs, test_materials
from tests.versioning.test_fixed_library_export import data, login

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
REFUND_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "graph-evolution-refund"
REFUND_DOCUMENTS = (REFUND_FIXTURES / "refund.md", REFUND_FIXTURES / "refund-retry.md")
RULE = "🧾 审批通过后回写同一笔原实收单。"
REVIEW = "回写失败时进入人工复核。"
RETRY = "回写失败时由系统自动重试。"


@pytest.fixture
def evolution(pilot):
    service, owner, web = (pilot[key] for key in ("service", "owner", "web"))
    pid, aid = pilot["raw"]["project_id"], pilot["aid"]
    raw = pilot["raw"]
    service.catalogue_writes = True
    raw["gaps"] = []
    origin = raw["release_id"]
    pilot["path"].unlink()
    versions = VersionService(service)
    versions.save_workspace(owner, pid, {"name": "Before graph", "analysis_set_id": aid}, "before")
    test_business_graphs.private_json(pilot["path"], raw)
    test_business_graphs.private_json(pilot["path"].parent / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid,
        "menus": [{"graph_key": "example", "menu": raw["menu"], "source_release_id": origin}],
    })
    csrf = login(web)
    base = f"/api/v5/projects/{pid}"

    def post(path, body, key):
        return web.post(base + path, json=body, headers={"X-CSRF-Token": csrf, "Idempotency-Key": key})

    adoption = data(web.get(base + "/graphs/adoption"))
    assert adoption["eligible"] == 1
    data(post("/graphs/adoption", {"fingerprint": adoption["fingerprint"]}, "adopt"))
    before = versions.save_workspace(owner, pid, {"name": "Old graph", "analysis_set_id": aid}, "old")
    manager = MaterialService(service)
    supplement, competing = (
        test_materials.stage(service, owner, manager, pid, aid, "documents", path.read_bytes(), filename=path.name)
        for path in REFUND_DOCUMENTS
    )
    test_materials.activate(service, owner, manager, pid, aid, [supplement, competing])
    saved = versions.save_workspace(owner, pid, {"name": "New documents", "analysis_set_id": aid}, "new")
    query = {"analysis_set_id": aid, "target_release_id": saved["release_id"]}
    sources = data(web.get(base + "/graph-evolution/sources", params={**query, "graph_key": "example"}))["items"]
    assert {row["state"] for row in sources} >= {"new", "unchanged"}

    def change(kind, heading, quote, **extra):
        row = next(row for row in sources if row["section_label"] == heading)
        root = base + "/graph-evolution/sources"
        source = data(web.get(root + f"/{row['document_revision_id']}/{row['section_revision_id']}", params=query))
        start = source["text"].index(quote)
        return {
            "kind": kind, "scenario_key": "normal", "step_key": "secret_step", **extra,
            "source": {**{key: row[key] for key in ("document_revision_id", "section_revision_id")},
                       "start": start, "end": start + len(quote), "quote": quote},
        }

    rules = change("rule", "普通退款规则", RULE, condition="审批通过")
    effect = change("effect", "普通退款规则", RULE, label="原实收单", operation="update", requires_rule=True)
    branch = change("branch", "普通退款规则", REVIEW, label="人工复核", condition="回写失败")
    conflict = change("branch", "退款异常说明", RETRY, label="自动重试", condition="回写失败")
    return {
        "base": base + "/graph-evolution", "post": post, "web": web, "service": service, "pid": pid, "aid": aid,
        "before": before["release_id"], "query": query, "input": {"graph_key": "example", **query},
        "changes": [rules, effect, branch, conflict], "owner": owner, "graph": pilot["prefix"] + "/example",
        "supplement_package": supplement["package_id"],
    }


def created(response):
    assert response.status_code == 201, response.text
    return response.json()["data"]


def apply_request(proposal, *groups):
    return {
        **{key: proposal[key] for key in ("base_graph_version", "scope_fingerprint", "workspace_generation")},
        "group_ids": [proposal["groups"][index]["id"] for index in groups],
    }


def scenario_change(menu, source, *, second_source=None):
    first = {"label": "受理退款"}
    second = {"label": "回写原单", "entry_condition": "复核通过"}
    if second_source:
        second["source"] = second_source
    return {
        "kind": "scenario", "source": source, "menu": {key: menu[key] for key in ("package_key", "page_ref")},
        "scene": {"label": "退款复核", "applicability": "前台退款", "steps": [first, second]},
    }


def test_first_scene_for_real_menu_requires_versioned_workspace(pilot):
    web, service, owner = (pilot[key] for key in ("web", "service", "owner"))
    service.catalogue_writes = True
    pid, aid = pilot["raw"]["project_id"], pilot["aid"]
    pilot["path"].unlink()
    before = VersionService(service).save_workspace(owner, pid, {"name": "No graphs", "analysis_set_id": aid}, "empty")
    csrf = login(web)
    root = f"/api/v5/projects/{pid}"
    scope = {"analysis_set_id": aid, "target_release_id": before["release_id"]}

    def post(path, body, key):
        return web.post(root + path, json=body, headers={"X-CSRF-Token": csrf, "Idempotency-Key": key})

    adoption = data(web.get(root + "/graphs/adoption"))
    assert adoption["eligible"] == 0
    assert adoption["empty_workspace"]
    data(post("/graphs/adoption", {"fingerprint": adoption["fingerprint"]}, "enable-empty"))
    versions = VersionService(service)
    empty = versions.save_workspace(owner, pid, {"name": "Managed empty graph set", "analysis_set_id": aid}, "managed-empty")
    menus = data(web.get(root + "/graph-evolution/menus", params=scope))["items"]
    menu = next(item for item in menus if item["package_key"] == pilot["menu"]["package_key"])
    assert not menu["has_graph"]
    original = pilot["raw"]["evidence"][0]
    did, sid = original["document_revision_id"], original["section_revision_id"]
    dossier = data(web.get(root + f"/graph-evolution/sources/{did}/{sid}", params=scope))
    start = dossier["text"].index("The example.")
    proof = {"document_revision_id": did, "section_revision_id": sid,
             "quote": "The example.", "start": start, "end": start + len("The example.")}
    path = "/graph-evolution/proposals"
    form = {**scope, "graph_key": menu["graph_key"], "changes": [scenario_change(menu, proof)]}
    proposal = created(post(path, form, "first-menu"))
    group = proposal["groups"][0]
    assert group["blocked_reason"] is None
    current = {"analysis_set_id": aid}
    graph = pilot["prefix"] + "/" + menu["graph_key"]
    receipt = data(post(f"{path}/{proposal['id']}/apply", apply_request(proposal, 0), "first-scene"))
    assert receipt["changed"]
    entry = data(web.get(pilot["prefix"] + "/entry", params={**current, **form["changes"][0]["menu"]}))
    assert entry["graph_key"] == menu["graph_key"]
    assert data(web.get(graph, params=current))["default_scenario_key"] == group["published_scenario_key"]
    detail = data(web.get(graph + "/scenarios/" + group["published_scenario_key"], params=current))
    assert [row["label"] for row in detail["steps"]] == ["受理退款", "回写原单"]
    assert detail["transitions"][0]["condition"] == "复核通过"
    assert detail["evidence"][0]["claim"] == proof["quote"]
    assert web.get(graph, params={"release_id": before["release_id"]}).status_code == 404

    saved = versions.save_workspace(owner, pid, {"name": "Initial menu graph", "analysis_set_id": aid}, "first-menu-save")
    revert = f"/graph-evolution/revisions/{receipt['revision_id']}/revert-preview"
    historical = {"graph_key": menu["graph_key"], "source_release_id": saved["release_id"], "reason": "核对菜单及原文"}
    undo = created(post(revert, {**historical, "mode": "undo"}, "preview-first-undo"))
    assert undo["groups"][0]["blocked_reason"]
    assert post(f"{path}/{undo['id']}/apply", apply_request(undo, 0), "deny-first-undo").status_code == 409

    restore = RestoreService(versions)
    generation = versions.context(owner, pid)["workspace_generation"]
    plan = restore.prepare(owner, pid, empty["commit_id"], "project", None, generation)
    restore.apply(owner, pid, plan["plan_id"], plan["fingerprint"], "restore-empty-workspace")
    assert web.get(graph, params=current).status_code == 404
    preview = created(post(revert, {**historical, "mode": "restore"}, "preview-restore-missing-menu"))
    assert preview["groups"][0]["blocked_reason"] is None
    restored = data(post(f"{path}/{preview['id']}/apply", apply_request(preview, 0), "restore-missing-menu"))
    assert restored["revision_id"] != receipt["revision_id"]
    assert data(web.get(graph + "/scenarios/" + group["published_scenario_key"], params=current)) == detail


def test_cross_module_candidate_requires_visible_target_and_publishes_with_source_quote(evolution):
    case = evolution
    web, post, scope = case["web"], case["post"], case["query"]
    menu = next(item for item in data(web.get(case["base"] + "/menus", params=scope))["items"]
                if item["graph_key"] != "example")
    source, secondary = case["changes"][0]["source"], case["changes"][3]["source"]
    path = "/graph-evolution/proposals"
    change = {
        "kind": "impact", "source": source, "scenario_key": "normal", "step_key": "secret_step",
        "impact": {"kind": "handoff", "label": "触发退款复核", "target_graph_key": menu["graph_key"]},
    }
    waiting = created(post(path, {**case["input"], "changes": [change]}, "waiting-impact"))
    assert waiting["groups"][0]["blocked_reason"]
    assert "downstream_label" not in waiting["groups"][0]
    assert post(f"{path}/{waiting['id']}/apply", apply_request(waiting, 0), "blocked-handoff").status_code == 409
    scene_form = {**scope, "graph_key": menu["graph_key"], "changes": [scenario_change(menu, source, second_source=secondary)]}
    scene = created(post(path, scene_form, "target-scene"))
    assert scene["groups"][0]["supplementary_sources"][0]["passage"] == secondary
    data(post(f"{path}/{scene['id']}/apply", apply_request(scene, 0), "publish-target"))
    change["impact"]["target_scenario_key"] = scene["groups"][0]["published_scenario_key"]
    ready = created(post(path, {**case["input"], "changes": [change]}, "ready-impact"))
    assert ready["groups"][0]["downstream_label"] == menu["label"]
    data(post(f"{path}/{ready['id']}/apply", apply_request(ready, 0), "publish-impact"))
    url = case["graph"] + "/scenarios/normal"
    detail = data(web.get(url, params={"analysis_set_id": case["aid"]}))
    assert detail["impacts"][0]["target_scenario_key"] == change["impact"]["target_scenario_key"]
    assert detail["impacts"][0]["basis"] == source["quote"]
    assert not data(web.get(url, params={"release_id": case["before"]}))["impacts"]
    metric = {
        **change, "step_key": "start", "impact": {
            **change["impact"], "kind": "report_metric", "label": "退款复核次数",
        },
    }
    unsupported = created(post(path, {**case["input"], "changes": [metric]}, "missing-effect"))
    assert unsupported["groups"][0]["blocked_reason"]
    metric["impact"]["source_effect_keys"] = ["secret_effect"]
    supported = created(post(path, {**case["input"], "changes": [metric]}, "metric"))
    assert not supported["groups"][0]["blocked_reason"]
    data(post(f"{path}/{supported['id']}/apply", apply_request(supported, 0), "publish-metric"))
    detail = data(web.get(url, params={"analysis_set_id": case["aid"]}))
    report = next(row for row in detail["impacts"] if row["kind"] == "report_metric")
    assert report["source_effect_keys"] == ["secret_effect"]


def publish_changes(case, query, changes, key):
    path = "/graph-evolution/proposals"
    proposal = created(case["post"](path, {"graph_key": "example", **query, "changes": changes}, key))
    assert all(not group["blocked_reason"] for group in proposal["groups"]), proposal
    response = case["post"](f"{path}/{proposal['id']}/apply", apply_request(proposal, *range(len(changes))), key + "-apply")
    return proposal, data(response)


def save_sources(case, key, *, refund=None, remove=False, extra=None):
    service, owner, pid, aid = (case[name] for name in ("service", "owner", "pid", "aid"))
    manager = MaterialService(service)
    package = case["supplement_package"]
    prepared = []
    if refund:
        prepared.append(test_materials.stage(
            service, owner, manager, pid, aid, "documents", refund, filename="refund.md", package_id=package,
        ))
    if extra:
        prepared.append(test_materials.stage(
            service, owner, manager, pid, aid, "documents", extra, filename="replacement.md",
        ))
    test_materials.activate(service, owner, manager, pid, aid, prepared, remove=[package] if remove else [])
    saved = VersionService(service).save_workspace(owner, pid, {"name": key, "analysis_set_id": aid}, key)
    return {"analysis_set_id": aid, "target_release_id": saved["release_id"]}


def exact_source(case, query, label, quote):
    web, root = case["web"], case["base"]
    sources = data(web.get(root + "/sources", params=query))["items"]
    row = next(row for row in sources if row["section_label"] == label)
    identity = {key: row[key] for key in ("document_revision_id", "section_revision_id")}
    text = data(web.get(root + f"/sources/{identity['document_revision_id']}/{identity['section_revision_id']}", params=query))["text"]
    start = text.index(quote)
    return {**identity, "start": start, "end": start + len(quote), "quote": quote}


def test_withdrawal_keeps_independent_nodes_and_history_but_removes_an_unsupported_rule_effect_and_branch(evolution):
    case = evolution
    web, post, root = case["web"], case["post"], case["base"]
    rule, effect, branch, retry = case["changes"]
    _, first_receipt = publish_changes(case, case["query"], [rule, effect, branch], "first-contributions")
    _, second_receipt = publish_changes(case, case["query"], [{
        **rule, "kind": "evidence", "source": retry["source"],
    }], "independent-proof")
    assert second_receipt["revision_id"] != first_receipt["revision_id"]
    pin = VersionService(case["service"]).save_workspace(
        case["owner"], case["pid"], {"name": "撤回前正式图谱", "analysis_set_id": case["aid"]}, "before-withdraw",
    )
    query = save_sources(case, "remove-refund-notice", remove=True)
    report = data(web.get(root + "/evidence-changes/example", params=query))
    assert {row["quote"] for row in report["items"] if row["state"] == "removed"} == {RULE, REVIEW}
    repairs = []
    for row in report["items"]:
        if row["state"] == "removed":
            survivors = {key for field in row["affected"] for key in field["remaining_evidence_keys"]}
            repairs.append({
                "kind": "evidence_repair", "evidence_key": row["key"], "action": "withdraw",
                "reason": "已核对新版本与步骤仍有依据的内容。",
                "independent_evidence_keys": sorted(survivors.intersection(report["available_evidence"])),
            })
    proposal, receipt = publish_changes(case, query, repairs, "withdraw-notice")
    kinds = {row["kind"] for group in proposal["groups"] for row in group.get("withdrawn_fields", ())}
    assert {"effect", "transition", "step"} <= kinds
    url = case["graph"] + "/scenarios/normal"
    before = data(web.get(url, params={"release_id": pin["release_id"]}))
    after = data(web.get(url, params={"analysis_set_id": case["aid"]}))
    assert RULE in next(step["action"] for step in before["steps"] if step["key"] == "secret_step")
    assert RULE not in next(step["action"] for step in after["steps"] if step["key"] == "secret_step")
    assert after["main_path"] == before["main_path"]
    assert len(after["effects"]) == len(before["effects"]) - 1
    assert len(after["steps"]) == len(before["steps"]) - 1
    assert {row["claim"] for row in after["evidence"]}.isdisjoint({RULE, REVIEW})
    facts = data(web.get(root + "/revisions/" + receipt["revision_id"] + "/facts",
                         params={"graph_key": "example", "analysis_set_id": case["aid"]}))
    assert {edge["original"]["claim"] for edge in facts["evidence_transfers"]} == {RULE, REVIEW}
    assert all(edge["current"] is None for edge in facts["evidence_transfers"])
    assert post("/graph-evolution/proposals/" + proposal["id"] + "/apply",
                apply_request(proposal, 0, 1), "withdraw-notice-apply").json()["data"] == receipt


def test_unchanged_context_migrates_exact_quote_and_repeated_text_requires_review(evolution):
    case = evolution
    web, root = case["web"], case["base"]
    rule, _, _, retry = case["changes"]
    heading = "普通退款规则"
    initial = f"# {heading}\n\n{RULE}\n\n{REVIEW}\n\n显示提示为黄色。\n"
    original = save_sources(case, "prepare-exact-section", refund=initial)
    proof = exact_source(case, original, heading, RULE)
    publish_changes(case, original, [{**rule, "source": proof}], "adopt-exact-section")
    later = save_sources(case, "change-separate-paragraph", refund=initial.replace("黄色", "蓝色"))
    report = data(web.get(root + "/evidence-changes/example", params=later))
    [moved] = [row for row in report["items"] if row["quote"] == RULE]
    assert moved["state"] == "moved"
    assert moved["previous_passage"] == proof
    assert moved["aligned_passage"]["section_revision_id"] != proof["section_revision_id"]
    _, updated = publish_changes(case, later, [{
        **rule, "kind": "evidence", "source": retry["source"],
    }], "move-exact-section")
    params = {"analysis_set_id": case["aid"], "graph_key": "example"}
    facts = data(web.get(root + "/revisions/" + updated["revision_id"] + "/facts", params=params))
    [link] = [row for row in facts["evidence_transfers"] if row["original"]["key"] == moved["key"]]
    assert link["previous_passage"] == proof
    assert link["current_passage"] == moved["aligned_passage"]

    changed_context = initial.replace(RULE, f"以下做法已废止。\n{RULE}")
    altered = save_sources(case, "changed-applicability", refund=changed_context)
    report = data(web.get(root + "/evidence-changes/example", params=altered))
    assert next(row for row in report["items"] if row["quote"] == RULE)["state"] == "changed"

    replacement = "退款获得准许后，柜员须将结果写入对应原实收单。"
    tested = save_sources(case, "repeated-evidence", refund=initial + f"\n{RULE}\n", extra=f"# 确认流程\n\n{replacement}\n")
    report = data(web.get(root + "/evidence-changes/example", params=tested))
    assert next(row for row in report["items"] if row["quote"] == RULE)["state"] == "ambiguous"
    source = exact_source(case, tested, "确认流程", replacement)
    repair = {"kind": "evidence_repair", "action": "replace", "evidence_key": moved["key"],
              "source": source, "reason": "已核对原单与退款条件相同，采用新发布的原句。"}
    _, repaired = publish_changes(case, tested, [repair], "review-exact-replacement")
    facts = data(web.get(root + "/revisions/" + repaired["revision_id"] + "/facts", params=params))
    assert facts["evidence_transfers"][0]["current_passage"] == source
    current = data(web.get(case["graph"] + "/scenarios/normal", params={"analysis_set_id": case["aid"]}))
    action = next(row["action"] for row in current["steps"] if row["key"] == "secret_step")
    assert replacement in action
    assert RULE not in action


def test_withdrawing_one_independent_proof_preserves_the_shared_rule(evolution):
    case = evolution
    rule = case["changes"][0]
    kinds = "普通退款规则", "独立复核记录"
    query = save_sources(case, "two-independent-sources", extra=f"# {kinds[1]}\n\n{RULE}\n")
    shared = exact_source(case, query, kinds[1], RULE)
    publish_changes(case, query, [rule], "record-original-proof")
    publish_changes(case, query, [{**rule, "source": shared}], "record-independent-proof")
    query = save_sources(case, "remove-first-shared-source", remove=True)
    report = data(case["web"].get(case["base"] + "/evidence-changes/example", params=query))
    original = next(row for row in report["items"] if row["state"] == "removed" and row["quote"] == RULE)
    survivors = [key for key, quote in report["available_evidence"].items() if quote == RULE]
    assert len(survivors) == 1
    publish_changes(case, query, [{
        "kind": "evidence_repair", "action": "withdraw", "evidence_key": original["key"],
        "reason": "原通知已移出，独立复核仍支持原规则。", "independent_evidence_keys": survivors,
    }], "withdraw-one-proof")
    current = data(case["web"].get(case["graph"] + "/scenarios/normal", params={"analysis_set_id": case["aid"]}))
    step = next(row for row in current["steps"] if row["key"] == "secret_step")
    assert RULE in step["action"]
    remaining = [row for row in current["evidence"] if row["claim"] == RULE]
    assert [row["document_revision_id"] for row in remaining] == [shared["document_revision_id"]]


def test_repair_review_and_apply_recheck_access_to_the_original_evidence(evolution):
    case = evolution
    svc, web, root = case["service"], case["web"], case["base"]
    rule = case["changes"][0]
    with svc.db() as s:
        for row in s.scalars(select(Artifact).where(Artifact.project_id == case["pid"], Artifact.sensitivity == "confidential")):
            row.sensitivity = "internal"
    publish_changes(case, case["query"], [rule], "public-before-revocation")
    query = save_sources(case, "remove-before-revocation", remove=True)
    token = svc.create_token(
        case["owner"], case["pid"], {"name": "Proof editor", "scopes": ["knowledge:read", "knowledge:edit"]},
    )
    headers = {"Authorization": "Bearer " + token["token"]}
    report = data(web.get(root + "/evidence-changes/example", params=query, headers=headers))
    removed = next(row for row in report["items"] if row["state"] == "removed" and row["quote"] == RULE)
    proposal = created(web.post(root + "/proposals", json={
        "graph_key": "example", **query, "changes": [{
            "kind": "evidence_repair", "action": "withdraw", "evidence_key": removed["key"], "reason": "来源已移出",
        }],
    }, headers={**headers, "Idempotency-Key": "draft-before-revocation"}))
    assert not proposal["groups"][0]["blocked_reason"]
    with svc.db() as s:
        section = s.get(Revision, rule["source"]["section_revision_id"])
        s.get(Artifact, section.artifact_id).sensitivity = "confidential"
    endpoint = root + "/proposals/" + proposal["id"]
    responses = [
        web.get(root + "/evidence-changes/example", params=query, headers=headers),
        web.get(endpoint, headers=headers),
        web.post(endpoint + "/apply", json=apply_request(proposal, 0),
                 headers={**headers, "Idempotency-Key": "try-after-revocation"}),
    ]
    assert all(response.status_code in (403, 404) and RULE not in response.text for response in responses)
    official = data(web.get(case["graph"] + "/scenarios/normal", params={"analysis_set_id": case["aid"]}))
    assert any(ref["claim"] == RULE for ref in official["evidence"])


def test_opposite_rules_require_review_and_preserve_other_applicable_conditions(evolution):
    case = evolution
    post, web = case["post"], case["web"]
    positive = "退款后必须回写原实收单。"
    negative = "退款后禁止回写原实收单。"
    scope = save_sources(case, "opposite-rule-sources", refund=f"# 柜台退款制度\n\n{positive}\n",
                         extra=f"# 渠道例外说明\n\n{negative}\n")
    source = "/graph-evolution/proposals"
    base = {**scope, "graph_key": "example"}

    def rule(section, quote, condition):
        return {"kind": "rule", "scenario_key": "normal", "step_key": "secret_step", "condition": condition,
                "source": exact_source(case, scope, section, quote)}

    required = rule("柜台退款制度", positive, "柜台退款")
    forbidden = rule("渠道例外说明", negative, "柜台退款")
    mobile = {**forbidden, "condition": "手机退款"}
    original = created(post(source, {**base, "changes": [required]}, "initial-rule"))
    competing = created(post(source, {**base, "changes": [forbidden, mobile]}, "competing-rules"))
    [kiosk, phone, alternative] = competing["groups"]
    assert kiosk["conflict_with"] == [alternative["id"]]
    assert not phone["conflict_with"]
    assert post(f"{source}/{original['id']}/apply", apply_request(original, 0), "stale-rule").status_code == 412
    apply = f"{source}/{competing['id']}/apply"
    assert post(apply, apply_request(competing, 2), "unreviewed-rule").status_code == 409
    reason = "柜台沿用第一份制度，手机渠道执行例外。"
    body = {**apply_request(competing, 1, 2), "conflict_resolutions": [{"group_id": alternative["id"], "reason": reason}]}
    data(post(apply, body, "reviewed-rule"))
    facts = data(web.get(case["base"] + "/facts/example", params={"analysis_set_id": case["aid"]}))
    assert facts["alternative_groups"][0]["change"]["source"]["quote"] == negative
    assert facts["conflict_resolutions"] == body["conflict_resolutions"]
    published = data(web.get(case["graph"] + "/scenarios/normal", params={"analysis_set_id": case["aid"]}))
    action = next(step["action"] for step in published["steps"] if step["key"] == "secret_step")
    assert f"柜台退款：{positive}" in action and f"手机退款：{negative}" in action
    assert f"柜台退款：{negative}" not in action

    existing = created(post(source, {**base, "changes": [forbidden]}, "published-rule-conflict"))
    assert existing["groups"][0]["blocked_reason"]


def test_project_discovery_pages_exact_conflicts_and_preserves_distinct_conditions(evolution):
    case = evolution
    post, web = case["post"], case["web"]
    positive = "柜台退款后必须回写原实收单。"
    negative = "柜台退款后不得回写原实收单。"
    different = "手机退款后不得回写原实收单。"
    scope = save_sources(case, "scan-opposite-sources", refund=f"# 制度要求\n\n{positive}\n",
                         extra=f"# 制度要求\n\n{negative}\n\n{different}\n")
    run = post("/graph-evolution/runs", {**scope, "mode": "project"}, "scan-opposite-rules")
    assert run.status_code == 202, run.text
    scan = run.json()["data"]
    case["service"].process_job(scan["job_id"])
    path = case["base"] + f"/runs/{scan['id']}/discoveries"

    first = data(web.get(path, params={"state": "conflict", "limit": 1}))
    second = data(web.get(path, params={"state": "conflict", "limit": 1, "after": first["next_cursor"]}))
    assert second["next_cursor"] is None
    [left], [right] = first["items"], second["items"]
    assert {left["passage"]["quote"], right["passage"]["quote"]} == {positive, negative}
    for item, other in ((left, right), (right, left)):
        [peer] = item["conflicting_sources"]
        assert item["state"] == "conflict" and peer["passage"] == other["passage"]
        source = data(web.get(path + f"/{peer['section_id']}/{peer['fact_digest']}/source"))
        assert source["passage"] == peer["passage"]

    choice = {"section_id": left["section_id"], "fact_digest": left["fact_digest"]}
    propose = f"/graph-evolution/runs/{scan['id']}/discoveries/proposal"
    denied = post(propose, {**choice, "target_release_id": scope["target_release_id"], "kind": "rule"}, "unresolved")
    assert denied.status_code == 409 and "冲突依据" in denied.text
    reviewed = web.patch(path + "/decisions", json={**choice, "action": "ignore", "reason": "采用经复核的另一份制度"},
                         headers={"X-CSRF-Token": login(web)})
    assert data(reviewed)["state"] == "ignored"
    assert data(web.get(path, params={"state": "conflict"}))["items"] == []


def test_studio_compares_conflicting_sources_on_narrow_screen(evolution, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    case = evolution
    positive = "柜台退款后必须回写原实收单。"
    negative = "柜台退款后禁止回写原实收单。"
    scope = save_sources(case, "browser-opposite-sources", refund=f"# 制度要求\n\n{positive}\n",
                         extra=f"# 制度要求\n\n{negative}\n")
    scan = case["post"]("/graph-evolution/runs", {**scope, "mode": "project"}, "browser-conflicts").json()["data"]
    case["service"].process_job(scan["job_id"])
    with (
        native_studio(case["web"].app, tmp_path, monkeypatch) as url,
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(url + f"/#project={case['pid']}&analysis={case['aid']}&view=links&reference_tab=graph-gaps&graph_diagnostic=1")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        page.get_by_role("button", name="项目发现", exact=True).click()
        review = page.get_by_role("dialog", name="项目发现", exact=True)
        review.get_by_label("分析记录").select_option(scan["id"])
        review.get_by_label("发现状态").select_option("conflict")
        review.get_by_role("button", name=re.compile(re.escape(positive))).click()
        panel = review.get_by_role("article")
        expect(panel.get_by_text(positive, exact=True)).to_be_visible()
        expect(panel.get_by_text(negative, exact=True)).to_be_visible()
        panel.get_by_role("button", name="查看发现原文").nth(1).click()
        original = page.get_by_role("dialog", name="核对发现原文", exact=True)
        expect(original.locator("mark")).to_have_text(negative)
        original.get_by_role("button", name="关闭", exact=True).click()
        expect(panel.get_by_role("button", name="查看发现原文").nth(1)).to_be_focused()
        panel.get_by_label("忽略当前依据的理由").fill("已按最新的经办制度复核。")
        panel.get_by_role("button", name="忽略当前依据", exact=True).click()
        expect(review.get_by_text("当前筛选条件没有发现。", exact=True)).to_be_visible()


def test_manual_evolution_preserves_keys_freezes_history_and_replays_receipt(evolution, tmp_path):
    case = evolution
    post, web = case["post"], case["web"]
    preview = "/graph-evolution/proposals"
    request = {**case["input"], "changes": case["changes"]}
    proposal = created(post(preview, request, "preview"))
    assert created(post(preview, request, "preview")) == proposal
    assert proposal["groups"][2]["conflict_with"] == [proposal["groups"][3]["id"]]
    assert proposal["groups"][1]["depends_on"] == [proposal["groups"][0]["id"]]
    endpoint = preview + "/" + proposal["id"] + "/apply"
    assert post(endpoint, apply_request(proposal, 1), "missing-dependency").status_code == 409
    assert post(endpoint, apply_request(proposal, 2), "conflict").status_code == 409
    accepted = apply_request(proposal, 0, 1)

    def choose(key):
        return post(endpoint, accepted, key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(choose, ("selected", "concurrent")))
    assert sorted(response.status_code for response in responses) == [200, 412]
    applied = data(next(response for response in responses if response.is_success))
    winning_key = "selected" if responses[0].is_success else "concurrent"
    assert data(choose(winning_key)) == applied
    assert post(endpoint, apply_request(proposal, 0), winning_key).status_code == 409
    assert applied["changed"] and applied["commit_id"] and len(applied["remaining_group_ids"]) == 2

    read = case["graph"] + "/scenarios/normal"
    frozen = data(web.get(read, params={"release_id": case["before"]}))
    current = data(web.get(read, params={"analysis_set_id": case["aid"]}))
    assert not frozen["gaps"] and not current["gaps"]
    assert [step["key"] for step in frozen["steps"]] == [step["key"] for step in current["steps"]]
    assert RULE in next(step["action"] for step in current["steps"] if step["key"] == "secret_step")
    assert RULE not in next(step["action"] for step in frozen["steps"] if step["key"] == "secret_step")
    assert any(item["label"] == "原实收单" for item in current["data_objects"])
    facts = data(web.get(case["base"] + "/facts/example", params={"analysis_set_id": case["aid"]}))
    assert facts["receipt_id"] == applied["receipt_id"]
    assert all(group["change"]["source"]["quote"] == RULE for group in facts["groups"])

    versions = VersionService(case["service"])
    saved = versions.save_workspace(case["owner"], case["pid"], {
        "name": "With cited rules", "analysis_set_id": case["aid"],
    }, "applied-rules")
    saved_params = {"release_id": saved["release_id"]}
    assert data(web.get(case["base"] + "/facts/example", params=saved_params)) == facts
    assert data(web.get(case["base"] + "/facts/example", params={"release_id": case["before"]})) is None
    saved_scene = data(web.get(read, params=saved_params))
    assert saved_scene == current
    source = facts["groups"][0]["change"]["source"]
    chapter_path = f"{case['base']}/sources/{source['document_revision_id']}/{source['section_revision_id']}"
    chapter = data(web.get(chapter_path, params=case["query"]))
    assert chapter["text"][source["start"]:source["end"]] == source["quote"] == RULE

    # Recreating one side keeps the previously registered conflict and requires a reason.
    next_preview = created(post(preview, {**case["input"], "changes": [case["changes"][2]]}, "branch-review"))
    branch_apply = preview + "/" + next_preview["id"] + "/apply"
    assert len(next_preview["groups"]) == 2
    assert post(branch_apply, apply_request(next_preview, 0), "without-reason").status_code == 409
    reason = "当前场景使用已核对的人工处理配置。"
    data(post(branch_apply, {**apply_request(next_preview, 0), "conflict_resolutions": [
        {"group_id": next_preview["groups"][0]["id"], "reason": reason},
    ]}, "branch-apply"))
    conflict_facts = data(web.get(case["base"] + "/facts/example", params={"analysis_set_id": case["aid"]}))
    assert conflict_facts["conflict_resolutions"][0]["reason"] == reason
    assert conflict_facts["alternative_groups"][0]["change"]["source"]["quote"] == RETRY
    current = data(web.get(read, params={"analysis_set_id": case["aid"]}))
    step = next(step for step in current["steps"] if step["label"] == "人工复核")
    assert any(edge["from_step"] == "secret_step" and edge["to_step"] == step["key"] for edge in current["transitions"])
    assert data(web.get(case["base"] + "/facts/example", params={"release_id": saved["release_id"]})) == facts

    restore = RestoreService(versions)
    head = versions.context(case["owner"], case["pid"])
    plan = restore.prepare(case["owner"], case["pid"], applied["commit_id"], "graph", "example",
                           head["workspace_generation"])
    restore.apply(case["owner"], case["pid"], plan["plan_id"], plan["fingerprint"], "restore-graph-facts")
    assert data(web.get(case["base"] + "/facts/example", params={"analysis_set_id": case["aid"]})) == facts

    evidence = {
        "graph-before.json": frozen,
        "graph-after.json": saved_scene,
        "apply-receipt.json": applied,
        "saved-facts.json": facts,
        "cited-chapter.json": chapter,
        "versions.json": {
            "original": versions.context(case["owner"], case["pid"], release_id=case["before"]),
            "materials": versions.context(case["owner"], case["pid"], release_id=case["query"]["target_release_id"]),
            "applied": versions.context(case["owner"], case["pid"], release_id=saved["release_id"]),
        },
    }
    with ZipFile(tmp_path / "refund-graph-evidence.zip", "w", ZIP_DEFLATED) as bundle:
        for document in REFUND_DOCUMENTS:
            bundle.write(document, document.name)
        for filename, payload in evidence.items():
            bundle.writestr(filename, json.dumps(payload, indent=2, ensure_ascii=False))


def test_exact_evidence_and_current_scope_are_rechecked(evolution):
    case = evolution
    post, web = case["post"], case["web"]
    endpoint = "/graph-evolution/proposals"
    change = case["changes"][0]
    false_quote = {**change, "source": {**change["source"], "start": 0, "end": len(RULE)}}
    assert post(endpoint, {**case["input"], "changes": [false_quote]}, "invalid").status_code == 422
    proposal = created(post(endpoint, {**case["input"], "changes": [change]}, "valid"))
    scoped = case["service"].create_token(
        case["owner"],
        case["pid"], {"name": "Limited editor", "scopes": ["knowledge:read", "knowledge:edit"]},
    )
    headers = {"Authorization": "Bearer " + scoped["token"]}
    assert web.get(case["base"] + "/proposals/" + proposal["id"], headers=headers).status_code == 404
    with case["service"].db() as s:
        section = s.get(Revision, change["source"]["section_revision_id"])
        s.get(Artifact, section.artifact_id).sensitivity = "confidential"
    sources = data(web.get(case["base"] + "/sources", params=case["query"], headers=headers))
    assert all(row["section_revision_id"] != change["source"]["section_revision_id"] for row in sources["items"])


def test_studio_reviews_new_evidence_and_returns_to_the_same_node(evolution, tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    case = evolution
    with native_studio(case["web"].app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(url + f"/#project={case['pid']}&analysis={case['aid']}&view=business-graph&graph_diagnostic=1"
                      "&graph=example&scenario=normal&step=secret_step")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            page.get_by_role("button", name="分析资料变化", exact=True).click()
            dialog = page.get_by_role("dialog", name="分析资料变化")
            dialog.get_by_role("button", name="普通退款规则", exact=False).click()
            text = dialog.get_by_role("textbox", name="章节原文")
            expect(text).to_have_value(re.compile("审批通过后回写同一笔原实收单"))
            text.evaluate("""(node, quote) => {
                node.focus();
                const start = node.value.indexOf(quote);
                node.setSelectionRange(start, start + quote.length);
                node.dispatchEvent(new Event('select', { bubbles: true }));
            }""", RULE)
            dialog.get_by_role("button", name="使用选中的原文", exact=True).click()
            dialog.get_by_role("button", name="加入候选", exact=True).click()
            dialog.get_by_role("button", name="预览差异", exact=True).click()
            expect(dialog.get_by_text("拟应用内容", exact=True)).to_be_visible()
            expect(dialog.get_by_text(RULE, exact=True).first).to_be_visible()
            dialog.get_by_role("button", name="查看章节原文", exact=True).click()
            cite = page.get_by_role("dialog", name="核对章节原文")
            expect(cite.locator("mark")).to_have_text(RULE)
            cite.get_by_role("button", name="关闭").click()
            assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
            page.set_viewport_size({"width": 1440, "height": 960})
            dialog.get_by_role("button", name="应用所选（1 组）", exact=True).click()
            expect(dialog.get_by_text("图谱已更新", exact=True)).to_be_visible()
            dialog.get_by_role("button", name="查看原节点", exact=True).click()
            selected = page.get_by_role("complementary", name="选中项详情")
            selected.get_by_role("button", name="详情", exact=True).click()
            expect(selected.get_by_text(RULE, exact=False).first).to_be_visible()
            page.keyboard.press("Escape")
            expect(page).to_have_url(re.compile("step=secret_step"))
            selected.get_by_text("节点变更记录", exact=True).click()
            expect(selected.get_by_text("普通退款规则", exact=False).last).to_be_visible()

            removed = save_sources(case, "缩减测试资料", remove=True)
            page.reload()
            page.set_viewport_size({"width": 390, "height": 844})
            page.get_by_role("button", name="分析资料变化", exact=True).click()
            dialog.get_by_label("资料版本").select_option(removed["target_release_id"])
            dialog.get_by_role("button", name="核对已采用的依据", exact=True).click()
            repair = page.get_by_role("dialog", name="核对已采用的依据")
            expect(repair.get_by_text("资料已移出", exact=True)).to_be_visible()
            repair.get_by_role("button", name="查看原保存版章节", exact=True).click()
            expect(cite.locator("mark")).to_have_text(RULE)
            cite.get_by_role("button", name="关闭").click()
            repair.get_by_label("处理方式").select_option("withdraw")
            repair.get_by_label("核对理由").fill("旧退款说明已撤出，保留有依据的原有步骤。")
            repair.get_by_role("button", name="加入差异候选", exact=True).click()
            dialog.get_by_role("button", name="预览差异", exact=True).click()
            expect(dialog.get_by_text("撤回这段依据及失去支持的事实", exact=True)).to_be_visible()
            dialog.get_by_role("button", name="应用所选（1 组）", exact=True).click()
            expect(dialog.get_by_text("图谱已更新", exact=True)).to_be_visible()
            dialog.get_by_role("button", name="查看原节点", exact=True).click()
            expect(page).to_have_url(re.compile("step=secret_step"))
            selected.get_by_text("节点变更记录", exact=True).click()
            expect(selected.get_by_text("撤回这段依据及失去支持的事实", exact=True)).to_be_visible()
        finally:
            browser.close()


def test_sync_replays_a_reviewed_change_by_operation_id(evolution):
    case = evolution
    pid, web = case["pid"], case["web"]
    credential = case["service"].create_token(case["owner"], pid, {
        "name": "Graph sync fixture", "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"],
    })
    auth = {"Authorization": "Bearer " + credential["token"]}

    def post(path, form, key, headers=None):
        return web.post(path, json=form, headers={**auth, **(headers or {}), "Idempotency-Key": key})

    prefix = f"/api/v5/projects/{pid}/integrations/sync-sessions"
    sync = created(post(prefix, {"title": "重放图谱变更"}, "begin-reviewed-graph"))["id"]
    proposals = case["base"] + "/proposals"
    proposal = created(post(proposals, {**case["input"], "changes": [case["changes"][0]]}, "prepare-reviewed-graph"))
    endpoint = f"{proposals}/{proposal['id']}/apply"
    body = apply_request(proposal, 0)
    headers = {"X-VKS-Sync-Session": sync, "X-VKS-Sync-Operation": "apply-reviewed-graph"}
    invalid = {**body, "group_ids": ["0" * 64]}
    assert post(endpoint, invalid, "review-invalid-groups", headers).status_code == 422
    response = data(post(endpoint, body, "reviewed-http-request", headers))
    assert response["changed"]
    assert data(post(endpoint, body, "retried-http-request", headers)) == response
    assert post(endpoint, invalid, "different-body-as-offline-replay", headers).status_code == 409
    closed = data(post(prefix + f"/{sync}/complete", {"completion_key": "graph-sync-finished"}, "unused-complete"))
    assert closed["state"] == "completed"

    with case["service"].Session() as s:
        links = s.scalars(select(OperationLink).where(OperationLink.sync_id == sync)).all()
        [graph_link] = [link for link in links if link.target_kind == "graph"]
        assert graph_link.target_id == response["revision_id"]
        assert graph_link.stable_id == "example"
        assert graph_link.scope_id == case["query"]["target_release_id"]
        assert len(graph_link.digest) == 64
        assert response["commit_id"] in {link.target_id for link in links if link.target_kind == "commit"}
        [operation] = s.scalars(select(SyncOperation).where(SyncOperation.sync_id == sync)).all()
        assert operation.state == "succeeded"
