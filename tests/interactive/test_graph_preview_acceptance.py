"""Regression coverage for independent graph sync steps and durable previews."""

from dataclasses import dataclass
from hashlib import sha256

import pytest
from sqlalchemy import select

from tests.interactive import test_business_graphs as fixtures
from tests.interactive.test_business_graph_authoring import authoring, save
from vks_api import ai_gateway
from vks_api.ai_gateway import ModelUsage
from vks_api.graph_preview_jobs import Execution
from vks_api.integration_models import GraphPreviewCheckpoint, SyncOperation
from vks_api.models import Job

# 导入 pytest 夹具，包括自动隔离图谱数据目录的夹具。
materials = fixtures.materials
pilot = fixtures.pilot
use_test_data_directory = fixtures.use_test_data_directory


@pytest.mark.parametrize("resolve_a", [False, True])
def test_graph_retry_keeps_failures_on_the_original_saved_release(pilot, resolve_a):
    """跨保存版的成功写入不能消除原保存版的必要失败，也不能改变原版内容。"""
    service, web = pilot["service"], pilot["web"]
    project = pilot["raw"]["project_id"]
    release_a = pilot["scope"]["release_id"]
    release_b = pilot["other_release"]["id"]
    assert release_a != release_b

    # 两个已保存版本包含同一菜单，图谱键同为 example。编辑者对两版都有授权。
    fixtures.private_json(pilot["path"].parent / "projects" / f"{project}.json", {
        "schema_version": 1,
        "project_id": project,
        "menus": [{"graph_key": "example", "menu": pilot["raw"]["menu"], "source_release_id": release_a}],
    })
    credential = service.create_token(pilot["owner"], project, {
        "name": "图谱回归测试作者",
        "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read", "audit:read"],
    })
    headers = {"Authorization": "Bearer " + credential["token"]}
    old_a = authoring(pilot, headers, release_a)
    base_b = authoring(pilot, headers, release_b)

    # 正常编辑使 A 的旧基线失效。这一步发生在待验收的同步会话开始之前。
    current_title_a = "A 已提交的修改"
    prepare = save(pilot, headers, old_a, {**old_a["graph"], "title": current_title_a})
    assert prepare.status_code == 200, prepare.text

    endpoint = f"/api/v5/projects/{project}/integrations/sync-sessions"
    begin = web.post(endpoint, json={"title": "两个保存版本的图谱更新"},
                     headers={**headers, "Idempotency-Key": "open-graph-releases"})
    assert begin.status_code == 201, begin.text
    session_url = endpoint + "/" + begin.json()["data"]["id"]
    context = {**headers, "X-VKS-Sync-Session": begin.json()["data"]["id"],
               "X-VKS-Sync-Operation": "update-menu-graph"}

    failed_a = save(pilot, context, old_a, {**old_a["graph"], "title": "希望写入 A 的新标题"})
    assert failed_a.status_code == 412, failed_a.text
    assert failed_a.json()["error"]["code"] == "VKS_VERSION_CONFLICT"

    content_b = {
        **pilot["raw"], "release_id": release_b, "manifest_sha256": base_b["manifest_sha256"],
        "menu": base_b["menu"], "title": "仅写入 B 的标题",
    }
    write_b = save(pilot, context, base_b, content_b)
    if write_b.status_code in {409, 412, 422}:
        # 两种实现都可验收。若服务拒绝将既有步骤改绑到 B，换新步骤写入 B。
        # 若服务已为不同目标独立记账，则允许原请求成功。
        context_b = {**context, "X-VKS-Sync-Operation": "update-menu-graph-release-b"}
        write_b = save(pilot, context_b, base_b, content_b)
    assert write_b.status_code == 200, write_b.text

    [unresolved] = web.get(session_url, headers=headers).json()["data"]["failures"]
    assert (unresolved["error_code"], unresolved["target_ids"], unresolved["graph_key"]) == (
        "VKS_VERSION_CONFLICT", [release_a], "example",
    )
    if resolve_a:
        fresh = authoring(pilot, headers, release_a)
        replacement = {**fresh["graph"], "title": "A 已补写"}
        retried = save(pilot, context, fresh, replacement)
        assert retried.status_code == 200, retried.text

    complete = web.post(session_url + "/complete", headers=headers, json={"completion_key": "close"})
    assert complete.status_code == 200, complete.text
    readback = web.get(session_url, headers=headers)
    assert readback.status_code == 200, readback.text
    detail = readback.json()["data"]
    graph_receipts = [item for item in detail["changes"] if item["kind"] == "graph"]
    assert any(item["scope_id"] == release_b for item in graph_receipts)
    assert any(item["scope_id"] == release_a for item in graph_receipts) == resolve_a
    assert authoring(pilot, headers, release_a)["graph"]["title"] == ("A 已补写" if resolve_a else current_title_a)
    assert detail["failures"] == ([] if resolve_a else [unresolved])
    assert authoring(pilot, headers, release_b)["graph"]["title"] == content_b["title"]
    observed = (complete.json()["data"]["state"], detail["state"])
    expected = "completed" if resolve_a else "partial"
    assert observed == (expected, expected), f"关闭和回读分别返回 {observed}"


@pytest.mark.parametrize("identity_header", ["X-VKS-Sync-Operation", "Idempotency-Key"])
def test_legacy_failed_graph_operation_can_bind_its_first_retry(pilot, identity_header):
    service, web = pilot["service"], pilot["web"]
    project = pilot["raw"]["project_id"]
    release_a = pilot["scope"]["release_id"]
    release_b = pilot["other_release"]["id"]
    fixtures.private_json(pilot["path"].parent / "projects" / f"{project}.json", {
        "schema_version": 1,
        "project_id": project,
        "menus": [{"graph_key": "example", "menu": pilot["raw"]["menu"], "source_release_id": release_a}],
    })
    credential = service.create_token(pilot["owner"], project, {
        "name": "原版本同步重试测试",
        "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read", "audit:read"],
    })
    headers = {"Authorization": "Bearer " + credential["token"]}
    old = authoring(pilot, headers, release_a)
    assert save(pilot, headers, old, {**old["graph"], "title": "另一次更新"}).status_code == 200

    endpoint = f"/api/v5/projects/{project}/integrations/sync-sessions"
    begin = web.post(endpoint, json={"title": "接续升级前的同步"},
                     headers={**headers, "Idempotency-Key": "open-legacy-sync"})
    assert begin.status_code == 201, begin.text
    sid = begin.json()["data"]["id"]
    key = "update-old"
    context = {**headers, "X-VKS-Sync-Session": sid, identity_header: key}
    graph = {**old["graph"], "title": "重试后的标题"}
    assert save(pilot, context, old, graph).status_code == 412

    # Reconstruct the persisted pre-upgrade row, which had only method and path.
    old_scope = sha256(f"PUT {pilot['prefix']}/example/authoring".encode()).hexdigest()
    with service.Session.begin() as db:
        row = db.scalars(select(SyncOperation).where(SyncOperation.sync_id == sid)).one()
        row.scope, row.write_target = old_scope, None
        if identity_header == "Idempotency-Key":
            row.operation_id = sha256(repr((old_scope, key)).encode()).hexdigest()
        original_id = row.operation_id

    # A stale retry still reaches authoring and pins A, so a second attempt can
    # resolve the same operation after refreshing its base.
    retry = save(pilot, context, old, graph)
    assert retry.status_code == 412, retry.text
    [failure] = web.get(f"{endpoint}/{sid}", headers=headers).json()["data"]["failures"]
    assert failure["id"] == original_id and failure["target_ids"] == [release_a]

    other = authoring(pilot, headers, release_b)
    other_graph = {
        **pilot["raw"], "release_id": release_b, "manifest_sha256": other["manifest_sha256"],
        "menu": other["menu"], "title": "B 的独立更新",
    }
    cross = save(pilot, context, other, other_graph)
    # Explicit IDs are pinned; implicit keys are scoped to separate operations.
    assert cross.status_code == (409 if identity_header == "X-VKS-Sync-Operation" else 200), cross.text
    assert web.get(f"{endpoint}/{sid}", headers=headers).json()["data"]["failures"] == [failure]

    fresh = authoring(pilot, headers, release_a)
    retry = save(pilot, context, fresh, {**fresh["graph"], "title": graph["title"]})
    assert retry.status_code == 200, retry.text
    with service.Session() as db:
        original = db.get(SyncOperation, (sid, original_id))
        assert original.state == "succeeded" and original.write_target["ids"] == [release_a]
    complete = web.post(f"{endpoint}/{sid}/complete", headers=headers, json={"completion_key": "close"})
    assert complete.status_code == 200, complete.text
    assert complete.json()["data"]["state"] == "completed"
    assert web.get(f"{endpoint}/{sid}", headers=headers).json()["data"]["failures"] == []


@dataclass
class PreviewCase:
    """只封装三项操作，项目权限、HTTP 路由、持久化和 worker 都使用仓库实现。"""

    pilot: dict
    headers: dict
    model_calls: list[bool]
    endpoint: str
    project: str

    def set_model_enabled(self, enabled):
        policy_path = f"/api/v1/projects/{self.project}/model-policy"
        previous = self.pilot["web"].get(policy_path, headers=self.headers)
        assert previous.status_code == 200, previous.text
        config = dict(previous.json()["data"])
        version = config.pop("row_version")
        config.pop("configured_secret", None)
        config.update(enabled=enabled, endpoint="http://127.0.0.1:19861/v1")
        response = self.pilot["web"].put(policy_path, json=config,
                                         headers={**self.headers, "If-Match": str(version)})
        assert response.status_code == 200, response.text

    def queue(self, key):
        response = self.pilot["web"].post(self.endpoint + "/jobs", json=self.pilot["scope"],
                                          headers={**self.headers, "Idempotency-Key": key})
        assert response.status_code == 202, response.text
        return response.json()["data"]["job_id"]

    def preview(self, job_id, *, headers=None):
        # 使用创建任务的人类 Studio 会话。暂停模型只改变后续模型请求的资格，
        # 验收始终以此人当前获准读取的项目和资料为范围。
        return self.pilot["web"].get(self.endpoint + "/previews/" + job_id,
                                     headers=self.headers if headers is None else headers)


@pytest.fixture
def model_case(pilot, monkeypatch):
    calls = []

    def synthetic_model(_config, body):
        calls.append(True)
        return fixtures.graph_model_response(body)

    headers = fixtures.configure_graph_model(pilot)
    monkeypatch.setenv("VKS_MODEL_ALLOWED_ORIGINS", "http://127.0.0.1:19861")
    monkeypatch.setenv("VKS_MODEL_ALLOW_LOOPBACK", "1")
    monkeypatch.setattr(ai_gateway, "request_model", synthetic_model)
    case = PreviewCase(pilot, headers, calls, pilot["prefix"] + "/example/generation", pilot["raw"]["project_id"])
    case.set_model_enabled(True)
    return case


def test_worker_finishes_checkpoint_without_requesting_model_again(model_case, monkeypatch):
    """模拟模型已返回并持久化，管理员随后暂停模型，worker 仍应完成已有产物。"""
    case = model_case
    service = case.pilot["service"]
    job_id = case.queue("pause-after-checkpoint")
    original_prepare = Execution.prepare

    def prepare_then_pause(execution, principal):
        original_prepare(execution, principal)
        # 独立读取事务确认检查点已经提交，再经管理员的正式配置接口暂停模型。
        with service.Session() as db:
            assert db.get(GraphPreviewCheckpoint, job_id) is not None
        case.set_model_enabled(False)

    monkeypatch.setattr(Execution, "prepare", prepare_then_pause)
    service.process_job(job_id)
    response = case.preview(job_id)
    with service.Session() as db:
        job = db.get(Job, job_id)
        assert db.get(GraphPreviewCheckpoint, job_id) is not None
        usage = db.get(ModelUsage, job.input_json["_graph_usage_id"])
        assert usage is not None and usage.state == "succeeded"
        state = job.state
    assert len(case.model_calls) == 1, "已有持久化结果，不应再次执行模型"
    observed = (state, response.status_code)
    assert observed == ("succeeded", 200), f"检查点已保存；任务状态和预览 HTTP 状态为 {observed}"
    assert response.json()["data"]["preview_id"] == job_id


def test_author_can_reopen_finished_preview_while_model_is_paused(model_case):
    """已成功预览属于已保存结果。暂停模型后原作者仍能读取同一产物。"""
    case = model_case
    job_id = case.queue("pause-after-success")
    service = case.pilot["service"]
    service.process_job(job_id)
    first = case.preview(job_id)
    assert first.status_code == 200, first.text
    initial = first.json()["data"]
    assert initial["preview_id"] == job_id
    with service.Session() as db:
        assert db.get(Job, job_id).state == "succeeded"

    case.set_model_enabled(False)
    reopened = case.preview(job_id)
    # 同项目的只读测试账号没有原作者的预览权限。保留正常的对象授权检查。
    reader = case.preview(job_id, headers=case.pilot["limited"])
    assert reader.status_code in {403, 404}, f"受限账号不能打开作者预览，实际状态为 {reader.status_code}"
    assert len(case.model_calls) == 1, "重新打开成功预览不应执行模型"
    assert reopened.status_code == 200, f"原作者读取已成功预览应返回 200，实际 {reopened.status_code}：{reopened.text}"
    restored = reopened.json()["data"]
    assert restored["preview_id"] == initial["preview_id"]
    assert restored["release_id"] == initial["release_id"]
    assert restored["scenarios"] == initial["scenarios"]

    # A business revision must still make the candidate stale even while AI is paused.
    base = authoring(case.pilot, case.headers, initial["release_id"])
    written = save(case.pilot, case.headers, base, {**base["graph"], "title": "模型暂停期间的新图谱"})
    assert written.status_code == 200, written.text
    stale = case.preview(job_id)
    assert stale.status_code == 200 and stale.json()["data"]["stale"]
    adoption = case.pilot["web"].post(case.endpoint + "/confirm", headers=case.headers, json={
        **case.pilot["scope"], "preview_id": job_id, "replace_existing": True,
    })
    assert adoption.status_code == 412 and adoption.json()["error"]["code"] == "VKS_VERSION_CONFLICT"
    assert len(case.model_calls) == 1



def test_legacy_failed_preview_recovers_the_original_job_without_model(model_case):
    from sqlalchemy import select

    from vks_api.models import Audit

    case = model_case
    service = case.pilot["service"]
    job_id = case.queue("recover-previous-failure")
    service.process_job(job_id)
    with service.db() as db:
        job = db.get(Job, job_id)
        assert job.state == "succeeded"
        job.state, job.stage = "failed", "FAILED"
        job.result_json = {}
        job.error_json = {"code": "VKS_MODEL_NOT_CONFIGURED"}
    case.set_model_enabled(False)
    assert case.preview(job_id).status_code == 200

    tasks = case.pilot["web"].get(f"/api/v5/projects/{case.project}/tasks", headers=case.headers)
    assert tasks.is_success, tasks.text
    summary = next(row for row in tasks.json()["data"] if row["id"] == job_id)
    assert summary["preview_id"] == job_id and summary["preview_recoverable"] and summary["can_retry"]
    retry = case.pilot["web"].post(f"/api/v1/jobs/{job_id}/retry", headers=case.headers)
    assert retry.status_code == 202, retry.text
    assert retry.json()["data"]["state"] == "succeeded"
    assert case.preview(job_id).status_code == 200
    assert len(case.model_calls) == 1
    with service.db() as db:
        job = db.get(Job, job_id)
        assert job.attempt == 1 and job.result_json["preview_id"] == job_id
        assert db.scalar(select(Audit).where(
            Audit.action == "job.graph_preview_recovered", Audit.resource_id == job_id,
        )) is not None
