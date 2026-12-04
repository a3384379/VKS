"""The vector worker and search must stay on the selected saved version."""

from collections import Counter

from vks_api import ai_gateway
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import Artifact, Revision
from vks_api.vector_rag import RagSettings
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials

materials = test_materials.materials


def response_data(response, status=200):
    assert response.status_code == status, response.text
    return response.json()["data"]


def test_saved_version_vectors_reuse_exact_input_without_reading_a_newer_root(materials, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    original = "# 收费规则\n\n## 核对\n\n原始条款需要复核。\n\n## 说明\n\n共同说明继续适用。"
    updated = original.replace("原始条款需要复核", "新条款可以直接结算")
    staged = test_materials.stage(service, owner, manager, pid, aid, "documents", original)
    test_materials.activate(service, owner, manager, pid, aid, [staged])
    doc = InteractiveKnowledgeService(service).catalog(owner, pid, aid)["documents"][0]
    versions = VersionService(service)
    saved = versions.save_named(owner, pid, {"name": "固定语义基线"}, 0, "vector-baseline")

    with service.db() as s:
        s.add(
            ai_gateway.ModelPolicy(
                project_id=pid,
                settings=ai_gateway.PolicyInput(
                    enabled=True,
                    allow_external=True,
                    allow_source=True,
                    endpoint="https://example.invalid/v1",
                    model_id="fixture-chat",
                ).model_dump(),
            )
        )
    rag = service._search_assistant.rag
    settings = RagSettings(enabled=True, dimensions=64, model_id="fixture-vectors")
    with rag.store.db() as db:
        db.execute("INSERT INTO config VALUES (?, ?)", (pid, settings.model_dump_json()))
    embedded = Counter()

    def fixture_model(config, body):
        assert config["protocol"] == "embeddings"
        result = []
        for number, value in enumerate(body["input"]):
            embedded[value] += 1
            vector = [0] * 64
            vector[0 if value == "recall_tag" or "原始条款" in value else 1] = 1
            result.append({"index": number, "embedding": vector})
        return {"data": result, "usage": {"total_tokens": 10}}

    monkeypatch.setattr(ai_gateway, "request_model", fixture_model)
    base = f"/api/v5/projects/{pid}"
    search = {"query": "recall_tag", "retrieval_mode": "hybrid"}
    write = {"release_id": saved["release_id"]}
    auth = response_data(web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token}))
    headers = {"X-CSRF-Token": auth["csrf_token"]}
    viewer = service.create_token(
        owner,
        pid,
        {"name": "检索读者", "scopes": ["knowledge:read", "source:read", "trace:read"]},
    )["token"]
    denied = web.post(
        base + "/vector-index",
        json=write,
        headers={"Authorization": f"Bearer {viewer}", "Idempotency-Key": "denied"},
    )
    assert denied.status_code == 403

    cold = response_data(web.get(base + "/search", params={**write, **search}, headers=headers))
    assert cold["retrieval_mode"] == "keyword" and cold["degraded_reason"] == "index_pending" and not embedded
    job_headers = {**headers, "Idempotency-Key": "build-old"}
    job = response_data(web.post(base + "/vector-index", json=write, headers=job_headers), 202)
    replay = response_data(web.post(base + "/vector-index", json=write, headers=job_headers), 202)
    assert replay["id"] == job["id"]

    changed = versions.save_document(
        owner,
        pid,
        doc["id"],
        {"analysis_set_id": aid, "base_revision_id": doc["revision_id"], "markdown": updated, "locked_section_ids": []},
        "1",
        1,
        "vector-next",
    )["commit"]
    service.process_job(job["id"])
    finished = response_data(web.get(f"/api/v1/jobs/{job['id']}?project_id={pid}", headers=headers))
    assert finished["state"] == "succeeded", finished
    assert finished["result"]["scope"]["root_hash"] == saved["root_hash"]
    assert finished["result"]["new_embeddings"] == 3
    assert any("原始条款" in value for value in embedded)
    assert not any("新条款" in value for value in embedded)

    old = response_data(web.get(base + "/search", params={**write, **search}, headers=headers))
    assert old["retrieval_mode"] == "hybrid"
    assert old["items"][0]["match_kind"] == "semantic" and "原始条款" in old["items"][0]["excerpt"]
    latest = {"commit_id": changed["commit_id"]}
    next_status = response_data(web.get(base + "/vector-index", params=latest, headers=headers))
    assert next_status["state"] == "pending" and next_status["indexed_chunks"] == 2
    new = response_data(web.get(base + "/search", params={**latest, **search}, headers=headers))
    assert not new["items"]
    assert embedded["recall_tag"] == 1

    second = response_data(
        web.post(base + "/vector-index", json=latest, headers={**headers, "Idempotency-Key": "build-new"}),
        202,
    )
    service.process_job(second["id"])
    finished = response_data(web.get(f"/api/v1/jobs/{second['id']}?project_id={pid}", headers=headers))
    assert finished["state"] == "succeeded", finished
    assert finished["result"]["new_embeddings"] == 1
    assert sum(count for value, count in embedded.items() if "共同说明" in value) == 1
    assert not response_data(web.get(base + "/search", params={**latest, **search}, headers=headers))["items"]

    with service.db() as s:
        chapter = s.get(Revision, old["items"][0]["revision_id"])
        s.get(Artifact, chapter.artifact_id).sensitivity = "confidential"
    confidential = response_data(web.get(base + "/search", params={**write, **search}, headers=headers))
    assert not confidential["items"]
