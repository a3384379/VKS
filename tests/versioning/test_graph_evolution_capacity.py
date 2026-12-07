"""Repeat the proposal's 5,000-chapter extraction comparison on isolated SQLite."""

import os
from time import perf_counter

import pytest
from sqlalchemy import select
from vks_api import graph_evolution_runs
from vks_api.graph_evolution_models import GraphEvolutionChapter
from vks_api.materials import MaterialService
from vks_api.versioning.service import VersionService

from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.versioning import test_graph_evolution as fixtures
from tests.versioning.test_fixed_library_export import accepted, data

materials = fixtures.materials
pilot = fixtures.pilot
evolution = fixtures.evolution


@pytest.mark.skipif(os.getenv("VKS_TEST_GRAPH_CAPACITY") != "1", reason="Opt-in 5,000-chapter capacity test")
def test_five_modified_chapters_match_a_full_rule_scan(evolution, monkeypatch):
    case = evolution
    service, owner, pid, aid = (case[key] for key in ("service", "owner", "pid", "aid"))
    manager, versions = MaterialService(service), VersionService(service)
    changed = set(range(0, 5000, 1000))

    def save(variant, package_id=None):
        packed = []
        for start in range(0, 5000, 100):
            headings = []
            for index in range(start, start + 100):
                condition = "且存在跨班次记录" if variant == "edited" and index in changed else ""
                headings.append(f"## 回写核对条款 {index:04}\n\n退款时{condition}必须核对第 {index:04} 笔原实收单。")
            packed.append((f"fixture-{start:04}.md", "\n\n".join(headings) + "\n"))
        package = test_materials.stage(
            service, owner, manager, pid, aid, "documents", zip_docs(packed),
            filename="graph-capacity.zip", package_id=package_id,
        )
        test_materials.activate(service, owner, manager, pid, aid, [package])
        saved = versions.save_workspace(owner, pid, {"name": variant, "analysis_set_id": aid}, "capacity-" + variant)
        return package["package_id"], saved["release_id"]

    calls = []
    original_rules = graph_evolution_runs.rule_claims

    def record(text, heading):
        calls.append(heading)
        return original_rules(text, heading)

    monkeypatch.setattr(graph_evolution_runs, "rule_claims", record)
    endpoint = "/graph-evolution/runs"

    def scan(label, release, queued=None):
        calls.clear()
        stamp = perf_counter()
        form = {"analysis_set_id": aid, "target_release_id": release, "engine": "rules", "chapters_per_job": 1000}
        task = accepted(case["post"](endpoint, form, "scan-" + label))
        if queued is not None:
            assert task["coverage"]["queued"] == queued, task
        loc = case["base"] + f"/runs/{task['id']}"
        for batch in range(8):
            service.process_job(task["job_id"])
            task = data(case["web"].get(loc))
            coverage = task["coverage"]
            assert not (coverage["failed"] or coverage["limited"] or coverage["outcome_unknown"]), task
            if not coverage["queued"]:
                break
            task = accepted(case["post"](endpoint + f"/{task['id']}/resume", {}, f"continue-{label}-{batch}"))
        assert task["state"] == "ready", task
        with service.Session() as session:
            facts = {(entry.section_id, entry.section_revision_id): tuple(sorted(entry.fact_keys))
                     for entry in session.scalars(select(GraphEvolutionChapter).where(GraphEvolutionChapter.run_id == task["id"]))}
        print(f"{label}: {coverage['total']} chapters, {len(calls)} extractions, {perf_counter() - stamp:.2f} s", flush=True)
        return coverage, facts

    package, initial = save("initial")
    _, before = scan("cold", initial)
    old_fixture = {key for key in calls if key.startswith("回写核对条款 ")}
    assert len(old_fixture) == 5000
    _, edited = save("edited", package)
    incremental, after = scan("incremental", edited, queued=5)
    assert incremental["analyzed"] == 5
    assert set(calls) == {f"回写核对条款 {index:04}" for index in changed}
    assert before != after
    unchanged, repeated = scan("unchanged", edited, queued=0)
    assert unchanged["analyzed"] == 0 and not calls
    assert repeated == after

    # A new cache namespace forces a full scan through the same extractor.
    monkeypatch.setattr(graph_evolution_runs, "RULES_VERSION", "capacity-clean-cache")
    full, recalculated = scan("full", edited)
    assert full["analyzed"] == full["total"]
    assert recalculated == after
