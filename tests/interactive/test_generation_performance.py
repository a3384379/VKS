"""Measure the Studio lecture and reassociation entry points with a local model."""

import json
from collections import Counter
from time import monotonic, sleep

import pytest
from sqlalchemy import event
from vks_api import ai_gateway, explanation_batches
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.vector_rag import VectorStore

from tests.interactive import test_assistant
from tests.interactive.test_knowledge import current, form, root
from tests.prototype.test_v3_workflow import _headers

workspace = test_assistant.workspace
interactive = test_assistant.interactive
assistant = test_assistant.assistant


@pytest.mark.parametrize("full_access", [False, True], ids=["editor", "source-and-trace-editor"])
def test_generation_stages_on_existing_bindings(assistant, monkeypatch, full_access):
    (web, service, owner, pid, aid, grant, package, _, _), prototype, _ = assistant
    if full_access:
        grant = service.create_token(
            owner,
            pid,
            {"name": "Full editor", "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"]},
        )
    doc = service.workspace(owner, pid, aid)["documents"][0]
    source = "# Study\n\n" + "".join(
        f"## Chapter {i}\n\nSynthetic chapter {i} applies to the Add control.\n\n" for i in range(240)
    )
    service.save_document(
        owner,
        doc["entity_id"],
        {"analysis_set_id": aid, "base_revision_id": doc["entity_revision_id"], "markdown": source},
        service.get_document(owner, doc["entity_id"], doc["entity_revision_id"])["row_version"],
    )
    section = next(row for row in service.workspace(owner, pid, aid)["entities"] if row["name"] == "Chapter 2")

    def post(path, payload, key, version=0):
        response = web.post(root(pid) + path, json=payload, headers=_headers(grant, version, key))
        assert response.is_success, response.text
        return response.json()["data"]

    def get(path, **params):
        response = web.get(root(pid) + path, params=params, headers=_headers(grant, 0, "read"))
        assert response.is_success, response.text
        return response.json()["data"]

    targets = get("/reassociate/targets", analysis_set_id=aid, module_only=False)["items"]
    selected = [item["request"]["target"] for item in targets[:4]]
    while len(selected) < 4:
        index = len(selected)
        selected.append({**prototype["target"], "selector": f"#chapter-{index}", "label": f"Chapter {index}"})
    version = current(web, pid, aid, grant)["selection_version"]
    binding_ids = []
    for index, target in enumerate(selected):
        binding = post("/bindings", {**form(aid, package, section), "target": target}, f"set-{index}", version)
        binding_ids.append(binding["binding_id"])
        version = binding["selection_version"]
    bodies = [{**prototype, "context": {"page_title": "Chapter 2"}, "target": target} for target in selected]
    stats = Counter()
    calls = []

    def count_sql(_connection, _cursor, statement, *_):
        stats["sql"] += 1
        if "FROM entity " in statement and "WHERE entity.id = ?" in statement:
            stats["entity_lookups"] += 1

    event.listen(service.engine, "before_cursor_execute", count_sql)
    for cls, method in (
        (InteractiveKnowledgeService, "binding"),
        (InteractiveKnowledgeService, "bindings"),
        (VectorStore, "__init__"),
        (explanation_batches, "saved_explanations"),
    ):
        original = getattr(cls, method)

        def counted(*args, _method=method, _original=original, **kwargs):
            stats[_method] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(cls, method, counted)

    def model(config, payload):
        start = monotonic()
        chapters = json.loads(payload["input"][1]["content"])["chapters"]
        output = test_assistant.response(chapters[0]["revision_id"], explanation="检查当前范围。[1]")
        sleep(0.010)
        calls.append((start, monotonic()))
        return output

    monkeypatch.setattr(ai_gateway, "request_model", model)

    def measure(label, operation, model_calls):
        stats.clear()
        calls.clear()
        start = monotonic()
        result = operation()
        end = monotonic()
        metric = {"stage": label, **stats, "calls": len(calls), "wall_ms": round((end - start) * 1000, 1)}
        metric["model_sum_ms"] = round(sum(b - a for a, b in calls) * 1000, 1)
        if len(calls) == 1:
            metric["before_model_ms"] = round((calls[0][0] - start) * 1000, 1)
            metric["after_model_ms"] = round((end - calls[0][1]) * 1000, 1)
        print(json.dumps(metric))
        assert len(calls) == model_calls and stats["__init__"] == 0
        return result

    try:
        measure("inventory", lambda: get("/reassociate/targets", analysis_set_id=aid, module_only=False), 0)
        assert stats["bindings"] == 1
        first = bodies[0]
        result = measure("lecture-cold", lambda: post("/explain", first, "first"), 1)
        # One target projection per authorization snapshot: prepare, dispatch, response.
        assert not result["cached"] and stats["binding"] == 3
        result = measure("lecture-hit", lambda: post("/explain", first, "repeat"), 0)
        assert result["cached"] and stats["binding"] == 1
        changed = {**first, "context": {"page_title": "Updated"}}
        result = measure("lecture-changed-context", lambda: post("/explain", changed, "changed"), 1)
        assert not result["cached"]

        def enqueue_lectures(key):
            return post("/explanation-batches", {"analysis_set_id": aid, "binding_ids": binding_ids}, key, version)

        job = measure("lecture-enqueue", lambda: enqueue_lectures("batch"), 0)
        measure("lecture-worker", lambda: service.process_job(job["job_id"]), 4)
        assert get("/explanation-batches/latest", analysis_set_id=aid)["saved"] == 4
        job = enqueue_lectures("repeat-batch")
        measure("lecture-reuse-worker", lambda: service.process_job(job["job_id"]), 0)
        assert stats["saved_explanations"] == 1
        assert get("/explanation-batches/latest", analysis_set_id=aid)["reused"] == 4
        assert measure("lecture-durable-hit", lambda: post("/explain", first, "durable"), 0)["cached"]

        original = get("/bindings", analysis_set_id=aid)
        binding = next(row for row in original if row["id"] == binding_ids[0])
        rebuild = {
            **first,
            "binding_id": binding["id"],
            **{key: binding[key] for key in ("point_revision_id", "binding_version")},
        }
        assert measure("rebuild-one", lambda: post("/reassociate", rebuild, "one"), 1)["can_confirm"]
        job = measure(
            "rebuild-enqueue",
            lambda: post(
                "/reassociate/batch-preview",
                {"analysis_set_id": aid, "items": bodies, "concurrency": 1},
                "rebuild",
                version,
            ),
            0,
        )
        assert stats["bindings"] == 1 and not stats["binding"]
        measure("rebuild-worker", lambda: service.process_job(job["job_id"]), 4)
        result = measure("rebuild-list", lambda: get("/reassociate/batch-preview/" + job["job_id"]), 0)
        assert result["processed"] == 4 and all(item["can_confirm"] for item in result["items"])
        assert get("/bindings", analysis_set_id=aid) == original
        payload = {"job_id": job["job_id"], "preview_ids": [item["preview_id"] for item in result["items"]]}
        assert (
            measure("rebuild-confirm", lambda: post("/reassociate/batch-confirm", payload, "confirm"), 0)["count"] == 4
        )
        assert stats["binding"] == 4
        # Rebuilding four targets must not look up each of the 240 chapters'
        # entity identities separately in every write-side package check.
        assert stats["entity_lookups"] < 240
        # Committing new point revisions invalidates the previous saved lectures.
        assert not measure("lecture-changed-binding", lambda: post("/explain", first, "new"), 1)["cached"]
    finally:
        event.remove(service.engine, "before_cursor_execute", count_sql)
