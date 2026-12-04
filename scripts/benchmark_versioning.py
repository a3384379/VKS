"""Measure isolated 5.0 version operations through the loopback API."""

import argparse
import hashlib
import io
import json
import os
import platform
import random
import re
import socket
import statistics
import sys
import tempfile
import time
import wave
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import httpx
import uvicorn
from sqlalchemy import func, insert, select

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "services" / "api"), str(ROOT)]


@contextmanager
def loopback(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            limit = time.monotonic() + 45
            while not server.started and thread.is_alive() and time.monotonic() < limit:
                time.sleep(0.02)
            if not server.started:
                raise RuntimeError("Loopback API failed to start")
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def bundle(documents, chapters):
    archive = io.BytesIO()
    with ZipFile(archive, "w", ZIP_DEFLATED) as output:
        for i in range(documents):
            content = "\n\n".join(
                f"## 操作步骤 {j + 1}\n\n资料 {i + 1} 的固定规则与例外条件。" for j in range(chapters)
            )
            output.writestr(f"规则/文档-{i + 1:03}.md", f"# 流程手册 {i + 1:03}\n\n{content}\n")
    return archive.getvalue()


def upload_fixture(service, actor, pid, raw, filename):
    upload = service.create_upload(
        actor,
        pid,
        {
            "filename": filename,
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "media_type": "application/zip",
        },
    )
    service.put_upload(actor, pid, upload["upload_session_id"], raw)
    return upload["artifact_id"]


def prototype_bundle(sequence, resource_mib):
    """Create a complete two-page prototype with unique local WAV resources."""
    archive = io.BytesIO()
    rng = random.Random(sequence)
    with ZipFile(archive, "w", ZIP_STORED) as output:
        audio_tags = []
        for i in range(0, resource_mib, 16):
            name = f"媒体/示例-{i // 16 + 1}.wav"
            count = min(16, resource_mib - i) * 1024 * 1024
            audio = io.BytesIO()
            with wave.open(audio, "wb") as writer:
                writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                writer.writeframes(rng.randbytes(count))
            output.writestr(name, audio.getvalue())
            audio_tags.append(f'<audio controls preload="none" src="{name}"></audio>')
        output.writestr(
            "index.html",
            f'<title>验收原型 {sequence + 1}</title><h1>资料预览</h1><a href="详情.html">阅读详情</a>'
            + "".join(audio_tags),
        )
        output.writestr(
            "详情.html", f'<title>详情</title><p>原型 {sequence + 1} 的说明</p><a href="index.html">返回</a>'
        )
    return archive.getvalue()


def stage_resource_prototypes(service, actor, pid, manager, analysis_id, interactive, resource_mib):
    from vks_api.materials import PrepareMaterial

    staged = []
    for sequence, offset in enumerate(range(0, resource_mib, 64)):
        raw = prototype_bundle(sequence, min(64, resource_mib - offset))
        artifact_id = upload_fixture(service, actor, pid, raw, f"验收原型-{sequence + 1:02}.zip")
        scope = interactive.catalog(actor, pid, analysis_id)
        staged.append(
            manager.prepare(
                actor,
                pid,
                PrepareMaterial(
                    analysis_set_id=analysis_id,
                    kind="prototype",
                    name=f"验收原型 {sequence + 1:02}",
                    artifact_ids=[artifact_id],
                ),
                scope["selection_version"],
                f"prepare-prototype-{sequence}",
            )
        )
        if (sequence + 1) % 8 == 0 or offset + 64 >= resource_mib:
            print(f"Staged {min(offset + 64, resource_mib)} MiB in {sequence + 1} prototype packages", file=sys.stderr)
    return staged


def edit_markdown(original, step):
    sections = re.split(r"(?m)(?=^## )", original)
    changed = min(10, len(sections) - 1)
    if not changed:
        raise ValueError("样本文档没有章节")
    phrase = "固定规则和例外条款。\n"
    fixed_bytes = len(original.encode("utf-8")) + changed * 32
    repeats = max(1, (100 * 1024 - fixed_bytes) // (changed * len(phrase.encode("utf-8"))))
    for index in range(1, changed + 1):
        sections[index] = sections[index].rstrip() + f"\n\n第 {step + 1:03} 次规则核对。\n\n" + phrase * repeats + "\n"
    return "".join(sections)


def counts(service):
    from vks_api.models import Analysis, Evidence, Relation, Release, Selection
    from vks_api.object_store import ObjectCatalog
    from vks_api.versioning.models import ProjectCommit

    with service.db() as s:
        counts = {
            model.__tablename__: s.scalar(select(func.count()).select_from(model))
            for model in (Analysis, Evidence, Relation, Release, Selection, ProjectCommit, ObjectCatalog)
        }
        counts["stored_bytes"] = s.scalar(select(func.coalesce(func.sum(ObjectCatalog.stored_size), 0)))
        return counts


def run(data, args):
    os.environ.update(VKS_DATA_DIR=str(data), VKS_DATABASE_URL=f"sqlite:///{data / 'vks.db'}", VKS_TASK_MODE="external")
    from vks_api.app import create_app
    from vks_api.interactive import InteractiveKnowledgeService
    from vks_api.materials import ActivateMaterials, MaterialService, PrepareMaterial
    from vks_api.storage_audit import summarize

    app = create_app(data, database_url=f"sqlite:///{data / 'vks.db'}", enable_worker=False)
    service = app.state.service
    service.catalogue_writes = getattr(args, "catalogued_fixture", False)
    _, actor = service.login(service.bootstrap_token)
    pid = service.create_project(actor, {"key": "v5-benchmark", "name": "版本性能样本"}, "project")["id"]
    manager = MaterialService(service)
    aid = manager.open(actor, pid)["analysis_set_id"]
    raw = bundle(args.documents, args.chapters)
    artifact_id = upload_fixture(service, actor, pid, raw, "样本资料.zip")
    interactive = InteractiveKnowledgeService(service)
    resource_mib = getattr(args, "resource_mib", 0)
    restore_scope = getattr(args, "restore_scope", "project")
    restore_repetitions = getattr(args, "restore_repetitions", 1)
    prototypes = stage_resource_prototypes(service, actor, pid, manager, aid, interactive, resource_mib)
    current = interactive.catalog(actor, pid, aid)
    prepared = manager.prepare(
        actor,
        pid,
        PrepareMaterial(
            analysis_set_id=aid,
            kind="documents",
            name="合成资料",
            artifact_ids=[artifact_id],
        ),
        current["selection_version"],
        "prepare",
    )
    current = interactive.catalog(actor, pid, aid)
    manager.activate(
        actor,
        pid,
        ActivateMaterials(analysis_set_id=aid, revision_ids=[row["revision_id"] for row in (prepared, *prototypes)]),
        current["selection_version"],
        "activate",
    )
    if args.relations:
        from vks_api.models import Artifact, Entity, Evidence, Relation, Revision, Selection, now, uid

        with service.db() as s:
            sections = list(
                s.scalars(
                    select(Selection.entity_revision_id)
                    .join(Entity, Entity.id == Selection.entity_id)
                    .where(Selection.analysis_set_id == aid, Entity.type == "section")
                    .order_by(Selection.entity_id)
                )
            )
            if len(sections) * (len(sections) - 1) < args.relations:
                raise ValueError("资料章节不足以生成指定数量的唯一关系")
            origin = s.get(Artifact, s.get(Revision, sections[0]).artifact_id)
            proof = Evidence(
                id=uid(),
                project_id=pid,
                analysis_set_id=aid,
                artifact_id=origin.id,
                stable_key="benchmark-evidence",
                evidence_kind="declared",
                content_sha256=origin.sha256,
            )
            s.add(proof)
            s.flush()
            pairs = (
                (sections[i], sections[(i + offset) % len(sections)])
                for offset in range(1, len(sections))
                for i in range(len(sections))
            )
            for start in range(0, args.relations, 500):
                rows = []
                for _ in range(min(500, args.relations - start)):
                    before_rid, after_rid = next(pairs)
                    rows.append(
                        {
                            "id": uid(),
                            "created_at": now(),
                            "project_id": pid,
                            "analysis_set_id": aid,
                            "from_revision_id": before_rid,
                            "to_revision_id": after_rid,
                            "relation_type": "depends_on",
                            "evidence_ids": [proof.id],
                            "manual_lock": True,
                        }
                    )
                s.execute(insert(Relation), rows)
    doc = interactive.catalog(actor, pid, aid)["documents"][0]
    token = service.create_token(
        actor,
        pid,
        {
            "name": "isolated benchmark",
            "scopes": ["knowledge:read", "knowledge:edit", "source:read", "trace:read"],
        },
    )["token"]
    measurements = defaultdict(list)
    response_bytes = defaultdict(int)
    try:
        with (
            loopback(app) as origin,
            httpx.Client(
                base_url=origin + f"/api/v5/projects/{pid}",
                timeout=120,
                trust_env=False,
                headers={"Authorization": f"Bearer {token}"},
            ) as http,
        ):

            def call(label, method, path, **options):
                t = time.perf_counter()
                response = http.request(method, path, **options)
                measurements[label].append((time.perf_counter() - t) * 1000)
                response_bytes[label] += len(response.content)
                if not response.is_success:
                    raise RuntimeError(f"Benchmark {label} failed HTTP {response.status_code}: {response.text[:400]}")
                return response.json()["data"]

            def name(label, key, generation, title):
                return call(
                    label,
                    "POST",
                    "versions",
                    json={"name": title},
                    headers={"Idempotency-Key": key, "If-Match": str(generation)},
                )

            baseline = call("initial_context", "GET", "versioning/context")
            base = name("initialize", "base", baseline["workspace_generation"], "基准版本")
            established = call("established_context", "GET", "versioning/context")
            base_generation = established["workspace_generation"]
            before = counts(service)
            for step in range(args.names):
                result = name("name", f"name-{step}", base_generation, f"命名保存点 {step + 1}")
                assert result["root_hash"] == base["root_hash"]
            named = counts(service)
            assert {k: v for k, v in named.items() if k != "knowledge_release"} == {
                k: v for k, v in before.items() if k != "knowledge_release"
            }
            rid = doc["revision_id"]
            row_version = 1
            generation = base_generation
            edited_commits = []
            original = call("initial_document_read", "GET", f"documents/{doc['id']}?commit_id={base['commit_id']}")[
                "markdown"
            ]
            for step in range(args.edits):
                markdown = edit_markdown(original, step)
                edited = call(
                    "save_document",
                    "PUT",
                    f"documents/{doc['id']}/draft",
                    json={
                        "analysis_set_id": aid,
                        "base_revision_id": rid,
                        "markdown": markdown,
                    },
                    headers={
                        "If-Match": str(generation),
                        "X-Document-Version": str(row_version),
                        "Idempotency-Key": f"edit-{step}",
                    },
                )
                rid, generation = edited["revision_id"], edited["commit"]["workspace_generation"]
                edited_commits.append(edited["commit"]["commit_id"])
                row_version += 1
            current = call("context", "GET", "versioning/context")
            for step in range(20):
                call("history_50", "GET", "history")
                call("read_historical_document", "GET", f"documents/{doc['id']}?commit_id={current['commit_id']}")
                call(
                    "compare",
                    "POST",
                    "comparisons",
                    json={
                        "from_commit": base["commit_id"],
                        "to_commit": current["commit_id"],
                    },
                )
            after = counts(service)
            assert after["project_commit"] - before["project_commit"] == args.edits
            seen = set()
            cursor = None
            while True:
                page = call("history_traversal", "GET", "history", params={"after": cursor} if cursor else None)
                for item in page["items"]:
                    key = (item["item_kind"], item.get("release_id") or item.get("commit_id"))
                    assert key not in seen
                    seen.add(key)
                cursor = page["next_cursor"]
                if not cursor:
                    break
            assert len(seen) == before["project_commit"] + before["knowledge_release"] + args.names + args.edits
            for operation in range(restore_repetitions):
                step = 0 if operation % 2 == 0 else len(edited_commits) - 1
                source_commit = edited_commits[step]
                restore = call(
                    "restore_plan",
                    "POST",
                    "restore-plans",
                    headers={"If-Match": str(generation)},
                    json={
                        "commit_id": source_commit,
                        "scope_kind": restore_scope,
                        **({"target_id": doc["id"]} if restore_scope == "document" else {}),
                    },
                )
                if restore["no_op"]:
                    assert source_commit == current["commit_id"]
                    continue
                start = time.perf_counter()
                recovered = call(
                    "restore_apply",
                    "POST",
                    f"restore-plans/{restore['plan_id']}/apply",
                    headers={"Idempotency-Key": f"benchmark-restore-{operation}"},
                    json={"fingerprint": restore["fingerprint"]},
                )
                if job_id := recovered.get("job_id"):
                    service.process_job(job_id)
                    job = call("restore_job_status", "GET", origin + f"/api/v1/jobs/{job_id}", params={"project_id": pid})
                    if job["state"] != "succeeded":
                        raise RuntimeError(f"Background benchmark restore failed: {job}")
                    recovered = job["result"]
                    measurements["restore_background_total"].append((time.perf_counter() - start) * 1000)
                original_readback = call(
                    "restore_readback", "GET", f"documents/{doc['id']}?commit_id={recovered['commit_id']}"
                )
                assert original_readback["markdown"] == edit_markdown(original, step)
                assert recovered["parent_id"] == current["commit_id"]
                current, generation = recovered, recovered["workspace_generation"]
            if prototypes:
                from vks_api.models import Artifact

                for step, commit in enumerate(edited_commits):
                    readback = call("verify_version_body", "GET", f"documents/{doc['id']}?commit_id={commit}")
                    assert readback["markdown"] == edit_markdown(original, step)
                samples = prototypes[:1] + prototypes[-1:] if len(prototypes) > 1 else prototypes
                for row in samples:
                    if service.catalogue_writes:
                        inventory = call(
                            "verify_prototype_inventory",
                            "GET",
                            f"prototypes/{row['artifact_id']}/files",
                            params={"commit_id": edited_commits[0]},
                        )
                        assert inventory["availability"] == "available" and inventory["entry"] == "index.html"
                        assert any(item["path"].endswith(".wav") for item in inventory["items"])
                    with service.db() as session:
                        expected = session.get(Artifact, row["artifact_id"]).sha256
                    with http.stream(
                        "GET",
                        f"prototypes/{row['artifact_id']}/content",
                        params={"commit_id": edited_commits[0]},
                    ) as response:
                        response.raise_for_status()
                        actual = hashlib.sha256()
                        for block in response.iter_bytes(128 * 1024):
                            actual.update(block)
                        assert actual.hexdigest() == expected
        audit = summarize(data)
        return {
            "platform": platform.platform(),
            "cpu": platform.machine(),
            "sample": {
                "documents": args.documents,
                "relations": args.relations,
                "headings_per_document": args.chapters,
                "named_operations": args.names,
                "edit_operations": args.edits,
                "edited_document_bytes": len(markdown.encode("utf-8")),
                "changed_headings": min(10, args.chapters),
                "fixture_archive_bytes": len(raw),
                "prototype_packages": len(prototypes),
                "catalogued_fixture": service.catalogue_writes,
                "restore_scope": restore_scope,
                "restore_repetitions": restore_repetitions,
                "generated_pcm_bytes": resource_mib * 1024 * 1024,
            },
            "before_naming": before,
            "after_naming": named,
            "after_edits": after,
            "history_entries_verified": len(seen),
            "storage": audit["categories"],
            "http": {
                name: {
                    "count": len(values),
                    "p50_ms": round(statistics.median(values), 2),
                    "p95_ms": round(sorted(values)[min(len(values) - 1, (len(values) * 95 + 99) // 100 - 1)], 2),
                    "response_bytes": response_bytes[name],
                    "failures": 0,
                }
                for name, values in measurements.items()
            },
        }
    finally:
        service.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--documents", type=int, default=20, choices=range(1, 201), metavar="1..200")
    parser.add_argument("--chapters", type=int, default=8, choices=range(1, 26), metavar="1..25")
    parser.add_argument("--names", type=int, default=100, choices=range(1, 1001), metavar="1..1000")
    parser.add_argument("--edits", type=int, default=20, choices=range(1, 201), metavar="1..200")
    parser.add_argument("--relations", type=int, default=0, choices=range(50001), metavar="0..50000")
    parser.add_argument(
        "--resource-mib",
        type=int,
        default=0,
        choices=range(4097),
        metavar="0..4096",
        help="total unique PCM payload MiB for prototypes, packaged in batches of at most 64 MiB",
    )
    parser.add_argument("--restore-scope", choices=("project", "document"), default="project")
    parser.add_argument("--restore-repetitions", type=int, default=1, choices=range(1, 21), metavar="1..20")
    parser.add_argument(
        "--catalogued-fixture",
        action="store_true",
        help="enable catalogue storage and automatic commits during fixture import",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="vks5-benchmark-") as directory:
        print(json.dumps(run(Path(directory).resolve(), args), ensure_ascii=False, indent=2))
