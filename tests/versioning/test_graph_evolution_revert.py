"""Restore pinned graph history through reviewable compensating revisions."""

from sqlalchemy import select
from vks_api.models import Artifact, Revision
from vks_api.versioning.service import VersionService

from tests.versioning import test_graph_evolution as fixtures
from tests.versioning.test_fixed_library_export import data

materials = fixtures.materials
pilot = fixtures.pilot
evolution = fixtures.evolution

PROPOSALS = "/graph-evolution/proposals"


def request_revert(case, revision, key, *, mode="undo", release=None):
    selector = {"source_release_id": release} if release else {"source_commit_id": revision["commit_id"]}
    path = f"/graph-evolution/revisions/{revision['revision_id']}/revert-preview"
    return case["post"](path, {
        **selector, "graph_key": "example", "target_release_id": case["query"]["target_release_id"],
        "mode": mode, "reason": "核对历史图谱后提交恢复差异。",
    }, key)


def apply_revert(case, preview, key):
    return case["post"](f"{PROPOSALS}/{preview['id']}/apply", fixtures.apply_request(preview, 0), key)


def scene(case, release=None):
    scope = {"release_id": release} if release else {"analysis_set_id": case["aid"]}
    return data(case["web"].get(case["graph"] + "/scenarios/normal", params=scope))


def action(detail, key):
    return next(step["action"] for step in detail["steps"] if step["key"] == key)


def test_compensating_revision_keeps_later_fields_and_rebase_revalidates_the_selection(evolution):
    case = evolution
    rule, effect, branch, retry = case["changes"]
    _, first = fixtures.publish_changes(case, case["query"], [rule, effect, branch], "changes-to-undo")
    pin = VersionService(case["service"]).save_workspace(
        case["owner"], case["pid"], {"name": "恢复来源", "analysis_set_id": case["aid"]}, "graph-source",
    )["release_id"]
    frozen = scene(case, pin)
    assert fixtures.RULE in action(frozen, "secret_step")
    extra = {**rule, "condition": None, "source": retry["source"]}
    fixtures.publish_changes(case, case["query"], [extra], "later-untouched-rule")
    preview = fixtures.created(request_revert(case, first, "revert-before-race"))
    group = preview["groups"][0]
    assert group["blocked_reason"] is None
    steps = [row for row in group["revert_fields"] if row["kind"] == "step"]
    statement = next(row for row in steps if row["field"] == "action")
    assert fixtures.RULE in statement["before"] and fixtures.RULE not in statement["after"]
    assert fixtures.RETRY in statement["after"]
    unrelated = {**rule, "kind": "evidence", "step_key": "start"}
    fixtures.publish_changes(case, case["query"], [unrelated], "another-independent-edit")
    assert apply_revert(case, preview, "old-revert-cannot-write").status_code == 412

    path = f"{PROPOSALS}/{preview['id']}/rebase"
    form = {"group_ids": [group["id"]]}
    rebased = fixtures.created(case["post"](path, form, "replan-current"))
    assert fixtures.created(case["post"](path, form, "replan-current")) == rebased
    assert rebased["mapping"][0]["state"] == "changed"
    assert not rebased["selected_group_ids"]
    fresh = rebased["proposal"]
    undo = data(apply_revert(case, fresh, "apply-compensating-change"))
    assert data(apply_revert(case, fresh, "apply-compensating-change")) == undo
    undone = scene(case)
    assert fixtures.RULE not in action(undone, "secret_step")
    assert fixtures.RETRY in action(undone, "secret_step")
    assert len(undone["steps"]) == len(frozen["steps"]) - 1
    assert len(undone["effects"]) == len(frozen["effects"]) - 1
    first_step = next(step for step in undone["steps"] if step["key"] == "start")
    assert any(item["claim"] == fixtures.RULE and item["key"] in first_step["evidence_keys"]
               for item in undone["evidence"])
    assert undone["main_path"] == frozen["main_path"]
    assert scene(case, pin) == frozen
    assert undo["revision_id"] != first["revision_id"]
    audit = data(case["web"].get(case["base"] + f"/revisions/{undo['revision_id']}/facts", params={
        "graph_key": "example", "analysis_set_id": case["aid"],
    }))
    assert audit["groups"][0]["change"]["source_revision_id"] == first["revision_id"]

    restore = fixtures.created(request_revert(case, first, "explicit-restore", mode="restore", release=pin))
    assert restore["groups"][0]["blocked_reason"] is None
    receipt = data(apply_revert(case, restore, "apply-restoration"))
    assert receipt["revision_id"] not in {first["revision_id"], undo["revision_id"]}
    assert scene(case) == frozen
    assert scene(case, pin) == frozen


def test_undo_preview_blocks_removing_a_step_that_was_edited_later(evolution):
    case = evolution
    rule, _, branch, retry = case["changes"]
    _, revision = fixtures.publish_changes(case, case["query"], [branch], "original-branch")
    branch_step = next(row["key"] for row in scene(case)["steps"] if row["label"] == "人工复核")
    followed = {**rule, "step_key": branch_step, "source": retry["source"]}
    fixtures.publish_changes(case, case["query"], [followed], "later-branch-owner")
    proposal = fixtures.created(request_revert(case, revision, "cannot-remove-edited-step"))
    group = proposal["groups"][0]
    assert group["blocked_reason"]
    assert any(row["state"] == "conflict" and row["key"] == branch_step for row in group["revert_fields"])
    assert apply_revert(case, proposal, "blocked-undo").status_code == 409
    assert fixtures.RETRY in action(scene(case), branch_step)


def test_rebase_preserves_untouched_choices_and_resets_a_changed_action(evolution):
    case = evolution
    rule, effect, _, retry = case["changes"]
    # The effect targets a different field, so no rule dependency is required.
    request = {**case["input"], "changes": [rule, {**effect, "requires_rule": False}]}
    original = fixtures.created(case["post"](PROPOSALS, request, "original-two-fields"))
    fixtures.publish_changes(case, case["query"], [{**rule, "source": retry["source"]}], "change-only-action")
    rebased = fixtures.created(case["post"](f"{PROPOSALS}/{original['id']}/rebase", {
        "group_ids": [row["id"] for row in original["groups"]],
    }, "review-only-changed-field"))
    assert [item["state"] for item in rebased["mapping"]] == ["changed", "unchanged"]
    assert rebased["selected_group_ids"] == [original["groups"][1]["id"]]


def test_restore_rechecks_archived_citation_permissions_without_exposing_the_quote(evolution):
    case = evolution
    svc, pid, web = case["service"], case["pid"], case["web"]
    rule = case["changes"][0]
    with svc.db() as session:
        for artifact in session.scalars(select(Artifact).where(Artifact.project_id == pid, Artifact.sensitivity == "confidential")):
            artifact.sensitivity = "internal"
    _, first = fixtures.publish_changes(case, case["query"], [rule], "publish-soon-restricted-proof")
    saved = VersionService(svc).save_workspace(
        case["owner"], pid, {"name": "保存含规则图谱", "analysis_set_id": case["aid"]}, "pin-soon-restricted-proof",
    )
    reverse = fixtures.created(request_revert(case, first, "undo-soon-restricted-proof"))
    data(apply_revert(case, reverse, "remove-rule-from-current-graph"))
    assert fixtures.RULE not in action(scene(case), "secret_step")
    token = svc.create_token(case["owner"], pid, {"name": "Graph reviewer", "scopes": ["knowledge:read", "knowledge:edit"]})
    auth = {"Authorization": "Bearer " + token["token"]}
    proposal = fixtures.created(web.post(case["base"] + f"/revisions/{first['revision_id']}/revert-preview", json={
        "graph_key": "example", "source_release_id": saved["release_id"],
        "mode": "restore", "reason": "核对已保存的依据后恢复这条规则。",
    }, headers={**auth, "Idempotency-Key": "permitted-historical-preview"}))
    assert any(((field.get("after_citation") or {}).get("passage") or {}).get("quote") == fixtures.RULE
               for field in proposal["groups"][0]["revert_fields"])
    with svc.db() as session:
        chapter = session.get(Revision, rule["source"]["section_revision_id"])
        session.get(Artifact, chapter.artifact_id).sensitivity = "confidential"
    path = case["base"] + f"/proposals/{proposal['id']}"
    assert web.get(case["graph"] + "/scenarios/normal", params={"analysis_set_id": case["aid"]}, headers=auth).is_success
    for response in (
        web.get(path, headers=auth),
        web.post(path + "/apply", json=fixtures.apply_request(proposal, 0),
                 headers={**auth, "Idempotency-Key": "blocked-after-source-revocation"}),
    ):
        assert response.status_code in (403, 404), response.text
        assert fixtures.RULE not in response.text
    assert fixtures.RULE not in action(scene(case), "secret_step")


def test_studio_applies_a_compensating_revision_from_graph_history(evolution, tmp_path, monkeypatch):
    import re

    from playwright.sync_api import expect, sync_playwright

    from tests.interactive.test_native_documents_browser import native_studio
    from tests.ui.test_frontend_browser import chromium_path

    case = evolution
    rule, _, _, retry = case["changes"]
    fixtures.publish_changes(case, case["query"], [rule], "browser-original-rule")
    release = VersionService(case["service"]).save_workspace(
        case["owner"], case["pid"], {"name": "恢复历史入口", "analysis_set_id": case["aid"]}, "browser-source",
    )["release_id"]
    fixtures.publish_changes(
        case, case["query"], [{**rule, "condition": None, "source": retry["source"]}], "browser-later-rule",
    )

    with native_studio(case["web"].app, tmp_path, monkeypatch) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(url + f"/#project={case['pid']}&analysis={case['aid']}&view=versions"
                      f"&version_tab=history&version_read=yes&selected_release={release}"
                      "&history_domain=graphs&history_object=example")
            page.get_by_label("密码", exact=True).fill("owner")
            page.get_by_role("button", name="打开交互工作台", exact=True).click()
            page.get_by_role("button", name="以此版本生成恢复变更", exact=True).click()
            form = page.get_by_role("dialog", name="从图谱历史生成差异")
            form.get_by_label("恢复方式").select_option("undo")
            form.get_by_label("恢复理由").fill("撤回过时规则并保留后来补充的条款。")
            form.get_by_role("button", name="预览恢复差异").click()
            review = page.get_by_role("dialog", name="核对图谱差异")
            expect(review.get_by_text("反向应用历史修订", exact=True)).to_be_visible()
            expect(review.get_by_text(fixtures.RULE, exact=False).first).to_be_visible()
            expect(review.get_by_text(fixtures.RETRY, exact=False).first).to_be_visible()
            assert review.evaluate("node => node.scrollWidth <= node.clientWidth")
            review.get_by_role("button", name="应用所选（1 组）", exact=True).click()
            expect(review.get_by_text("图谱已更新", exact=True)).to_be_visible()
            review.get_by_role("button", name="查看图谱", exact=True).click()
            expect(page).to_have_url(re.compile(r"view=business-graph"))
        finally:
            browser.close()

    assert fixtures.RULE in action(scene(case, release), "secret_step")
    assert fixtures.RULE not in action(scene(case), "secret_step")
    assert fixtures.RETRY in action(scene(case), "secret_step")


def test_restored_instance_keeps_graph_proof_and_compensating_history(evolution, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from vks_api.app import create_app
    from vks_api.versioning.backup import Restic, restore_new, run_backup

    from tests.recovery.test_restic_quarantine import DirectorySnapshot
    from tests.versioning.test_fixed_library_export import login

    case = evolution
    _, published = fixtures.publish_changes(case, case["query"], [case["changes"][0]], "backup-graph-rule")
    release = VersionService(case["service"]).save_workspace(
        case["owner"], case["pid"], {"name": "保存账务图谱证据", "analysis_set_id": case["aid"]}, "backup-saved-version",
    )["release_id"]
    frozen = scene(case, release)
    preview = fixtures.created(request_revert(case, published, "prepare-undo-before-backup"))
    compensating = data(apply_revert(case, preview, "publish-undo-before-backup"))
    current = scene(case)
    assert current != frozen

    adapter = DirectorySnapshot(tmp_path / "graph-backup")
    monkeypatch.setattr(Restic, "from_service", lambda _: adapter)
    backup = run_backup(case["service"], case["owner"], "graph-backup-drill", lambda: None)
    restored = tmp_path / "restored-instance"
    restore_new(adapter, backup["snapshot_id"], restored, backup["manifest_sha256"])
    app = create_app(restored, enable_worker=False)
    try:
        with TestClient(app) as web:
            csrf = login(web)
            rebuilt = {**case, "web": web}
            assert scene(rebuilt, release) == frozen and scene(rebuilt) == current
            facts_path = case["base"] + "/revisions/{revision}/facts"
            original = data(web.get(facts_path.format(revision=published["revision_id"]), params={
                "graph_key": "example", "release_id": release,
            }))
            assert original["groups"][0]["change"]["source"]["quote"] == fixtures.RULE
            audit = data(web.get(facts_path.format(revision=compensating["revision_id"]), params={
                "graph_key": "example", "analysis_set_id": case["aid"],
            }))
            assert audit["groups"][0]["change"]["source_revision_id"] == published["revision_id"]
            exact = {field["before_citation"]["passage"]["quote"] for field in audit["groups"][0]["revert_fields"]
                     if (field.get("before_citation") or {}).get("passage")}
            assert fixtures.RULE in exact

            def post(path, body, key):
                return web.post(f"/api/v5/projects/{case['pid']}" + path, json=body,
                                headers={"X-CSRF-Token": csrf, "Idempotency-Key": key})

            rebuilt["post"] = post
            replay = data(apply_revert(rebuilt, preview, "publish-undo-before-backup"))
            assert replay == compensating
            assert scene(rebuilt) == current
    finally:
        app.state.service.engine.dispose()
